"""
阶段 2：灰度前迁移的 Python 侧测试（不依赖真实 LLM / Temporal / Redis）。

覆盖：
- llm_gateway：统一模型调用入口、审计记录（token/成本/降级/延迟）、成本表与估算、错误映射、JSON 解析；
- research：检索词（LLM 或规则）、权限受限 RAG 引用去重、摘要蒸馏（LLM 或规则兜底）、步骤幂等、节点审计；
- review：客观指标（字数/章节覆盖/引用有效性/代码块）、规则评分、LLM 复核合并硬性问题、降级兜底；
- 多租户隔离：租户/所有者冲突拒绝、空间成员关系（撤权/移出后审批与节点立即拒绝）、跨空间隔离、
  权限撤销后检索 principal 角色实时变化；
- 内部接口：research/review/llm/audit 的签名鉴权、错误映射状态码；
- 成本汇总：按任务聚合 LLM 调用与节点审计。
"""
from __future__ import annotations

import json

import pytest

from services.db.dialect import apply_ddl, get_dialect
from services.workflow_engine import compat
from services.workflow_engine import research as research_mod
from services.workflow_engine import review as review_mod
from services.workflow_engine.approval import ApprovalHandler
from services.workflow_engine.identity import SERVICE_TS, encode_body, sign_request
from services.workflow_engine.llm_gateway import (
    ERROR_CODES,
    LlmGateway,
    estimate_cost,
    map_error,
)
from services.workflow_engine.store import WORKFLOW_ENGINE_SCHEMA_SQL, WorkflowStore
from services.workspace_service import WorkspaceService

_TASK_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS task_queue (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    priority INTEGER NOT NULL DEFAULT 5,
    progress INTEGER NOT NULL DEFAULT 0,
    current_stage TEXT DEFAULT '',
    stage_detail TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP,
    lease_expires_at TIMESTAMP,
    user_id TEXT,
    kind TEXT DEFAULT 'blog',
    engine TEXT DEFAULT 'python',
    error TEXT,
    generation_config TEXT NOT NULL DEFAULT '{}'
);
"""


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """独立 SQLite 文件承载 workflow / workspace / task_queue 表，并让默认路径指向它。"""
    import services.db.connection as db_conn
    import services.workflow_engine.store as wf_store
    from services.db.connection import connection_scope

    db_file = tmp_path / "phase2.db"
    monkeypatch.setattr(db_conn, "default_sqlite_path", lambda: str(db_file))
    monkeypatch.setattr(wf_store, "default_workflow_db_path", lambda: str(db_file))
    monkeypatch.delenv("DB_BACKEND", raising=False)
    monkeypatch.delenv("MODEL_GATEWAY_URL", raising=False)
    monkeypatch.delenv("LLM_PRICE_TABLE_JSON", raising=False)
    with connection_scope() as conn:
        apply_ddl(conn, WORKFLOW_ENGINE_SCHEMA_SQL, get_dialect())
        apply_ddl(conn, _TASK_QUEUE_DDL, get_dialect())
    import services.workspace_service as ws_mod

    monkeypatch.setattr(ws_mod, "_workspace_service", None)
    monkeypatch.setattr(ws_mod, "get_workspace_service", lambda: WorkspaceService())
    yield db_file
    monkeypatch.setattr(ws_mod, "_workspace_service", None)


def _insert_task(task_id: str, status: str = "running", engine: str = "temporal", user_id: str = "u1") -> None:
    from services.db.connection import connection_scope

    with connection_scope() as conn:
        conn.execute(
            "INSERT INTO task_queue (id, name, status, engine, user_id, generation_config) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, f"博客: {task_id}", status, engine, user_id, json.dumps({"topic": "t"})),
        )


def _fake_pipeline(monkeypatch, results=None, seen_principals=None):
    import services.retrieval_pipeline_service as rp

    class _Pipeline:
        def retrieve(self, query, principal, top_k=6, options=None):
            if seen_principals is not None:
                seen_principals.append(dict(principal))
            return {"results": list(results or []), "no_answer": not results}

    monkeypatch.setattr(rp, "get_retrieval_pipeline_service", lambda: _Pipeline())


def _citations(n: int = 3):
    return [
        {"chunk_id": f"chunk_{i}", "document_id": f"d{i}", "title": f"文档{i}", "content": f"内容要点 {i}", "rrf_score": 0.9 - i * 0.1}
        for i in range(n)
    ]


# ══════════════════════════ llm_gateway ══════════════════════════


class TestLlmGateway:
    def test_estimate_cost_and_price_override(self, monkeypatch):
        cost = estimate_cost("gpt-4o", 1000, 1000)
        assert cost == pytest.approx(0.0025 + 0.01)
        monkeypatch.setenv("LLM_PRICE_TABLE_JSON", json.dumps({"gpt-4o": {"input": 0.01, "output": 0.02}}))
        assert estimate_cost("gpt-4o", 1000, 1000) == pytest.approx(0.03)
        # 未知模型用 default 单价
        assert estimate_cost("unknown-model", 1000, 0) == pytest.approx(0.001)

    def test_map_error_contract(self):
        err = map_error("tenant_denied", "mismatch")
        assert err["ok"] is False
        assert err["error"]["code"] == "tenant_denied"
        assert err["error"]["retryable"] is False and err["error"]["http_status"] == 403
        assert map_error("llm_timeout")["error"]["retryable"] is True
        assert map_error("weird_code")["error"]["code"] == "internal_error"
        assert set(ERROR_CODES) >= {"tenant_denied", "llm_timeout", "llm_rate_limited", "degraded_fallback"}

    def test_call_uses_python_llm_and_records_audit(self, monkeypatch):
        import services.llm_service as llm_mod

        class _FakeLlm:
            text_model = "gpt-4o"

            def chat(self, messages, temperature=0.7, response_format=None, **kwargs):
                assert response_format == {"type": "json_object"}
                return '{"a": 1}'

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _FakeLlm())
        gateway = LlmGateway(store=WorkflowStore())
        out = gateway.call("t1", purpose="outline", messages=[{"role": "user", "content": "hi"}], json_mode=True, tenant_id="tn")
        assert out["ok"] is True and out["json"] == {"a": 1} and out["degraded"] is False
        assert out["backend"] == "python_llm" and out["model"] == "gpt-4o"
        assert out["usage"]["total_tokens"] > 0 and out["cost_usd"] > 0
        calls = WorkflowStore().list_llm_calls("t1")
        assert len(calls) == 1
        assert calls[0]["purpose"] == "outline" and calls[0]["status"] == "ok" and calls[0]["degraded"] == 0
        assert calls[0]["tenant_id"] == "tn" and calls[0]["total_tokens"] == out["usage"]["total_tokens"]

    def test_call_degrades_when_no_backend(self, monkeypatch):
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        out = LlmGateway(store=WorkflowStore()).call("t2", purpose="review", messages=[{"role": "user", "content": "x"}], json_mode=True)
        assert out["ok"] is False and out["degraded"] is True and out["content"] is None
        assert out["error"]["code"] == "llm_unavailable" and out["cost_usd"] == 0
        call = WorkflowStore().list_llm_calls("t2")[0]
        assert call["status"] == "degraded" and call["degraded"] == 1 and call["cost_usd"] == 0

    def test_call_uses_http_gateway_when_python_llm_missing(self, monkeypatch):
        import httpx
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.local/v1")

        def handler(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "http://gateway.local/v1/chat/completions"
            sent = json.loads(request.content)
            assert sent["model"] == "gpt-4o-mini" and sent["response_format"] == {"type": "json_object"}
            return httpx.Response(200, json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "```json\n{\"score\": 90}\n```"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            })

        class _FakeResp:
            def __init__(self, inner):
                self._inner = inner

            def raise_for_status(self):
                pass

            def json(self):
                return self._inner.json()

        def fake_post(url, json=None, headers=None, timeout=None):
            req = httpx.Request("POST", url, json=json, headers=headers or {})
            return _FakeResp(httpx.MockTransport(handler).handle_request(req))

        monkeypatch.setattr(httpx, "post", fake_post)
        out = LlmGateway(store=WorkflowStore()).call(
            "t3", purpose="review", messages=[{"role": "user", "content": "x"}], json_mode=True, model="gpt-4o-mini",
        )
        assert out["ok"] is True and out["json"] == {"score": 90}
        assert out["backend"] == "http_gateway" and out["usage"]["total_tokens"] == 150
        assert out["cost_usd"] == pytest.approx(estimate_cost("gpt-4o-mini", 100, 50))

    def test_gateway_errors_are_classified(self, monkeypatch):
        import httpx
        import services.llm_service as llm_mod

        def _raise(messages, **kwargs):
            raise TimeoutError("request timed out")

        class _SlowLlm:
            text_model = "gpt-4o"

            chat = staticmethod(_raise)

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _SlowLlm())
        monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.local/v1")
        real_post = httpx.post
        monkeypatch.setattr(httpx, "post", lambda url, **kw: (_ for _ in ()).throw(httpx.ConnectError("refused")))
        out = LlmGateway(store=WorkflowStore()).call("t4", purpose="outline", messages=[{"role": "user", "content": "x"}])
        assert out["ok"] is False and out["error"]["code"] == "llm_timeout"
        assert WorkflowStore().list_llm_calls("t4")[0]["status"] == "degraded"


# ══════════════════════════ research ══════════════════════════


class TestResearchNode:
    def test_research_rule_queries_and_rag_citations(self, monkeypatch):
        seen = []
        _fake_pipeline(monkeypatch, _citations(5), seen)
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        store = WorkflowStore()
        store.create_or_get_map("r1", workflow_id="blog-r1", engine="temporal", tenant_id="tn", owner_id="u1")

        out = research_mod.research("r1", "分布式事务", article_type="tutorial", target_audience="advanced", tenant_id="tn", user_id="u1", top_k=4)
        res = out["research"]
        assert res["queries_source"] == "rule"
        assert "分布式事务 架构 性能 优化" in res["queries"]
        assert res["digest_source"] == "rule"
        # 每个检索词 top_k=4 → 5 条引用中每次取前 4 条，去重后共 4 条
        assert len(res["sources"]) == 4 and len(res["citations"]) == 4
        assert res["summary"] and res["key_points"] and res["gaps"] == []
        assert res["degraded"] is False
        # principal 从映射恢复（tenant + owner），并实时解析角色
        assert all(p["tenant_id"] == "tn" and p["user_id"] == "u1" for p in seen[:2])
        # 步骤幂等：重复调用返回同一份结果（不再调用检索）
        calls_before = len(seen)
        again = research_mod.research("r1", "分布式事务", article_type="tutorial", target_audience="advanced", tenant_id="tn", user_id="u1")
        assert again == out and len(seen) == calls_before
        # 节点审计已记录
        audit = [a for a in store.list_node_audit("r1") if a["node"] == "research"]
        assert audit and audit[0]["tool"] == "rag_retrieve" and audit[0]["payload"]["sources"] == len(res["sources"])
        # 规则模式：模型调用降级记录（无可用模型）
        calls = store.list_llm_calls("r1")
        assert calls and all(c["status"] == "degraded" and c["degraded"] == 1 for c in calls)

    def test_research_llm_queries_and_digest(self, monkeypatch):
        _fake_pipeline(monkeypatch, _citations(3))
        import services.llm_service as llm_mod

        class _FakeLlm:
            text_model = "gpt-4o"

            def chat(self, messages, temperature=0.7, response_format=None, **kwargs):
                content = messages[0]["content"]
                if "检索词" in content:
                    return json.dumps({"queries": ["q-llm", "q-llm-2"]})
                return json.dumps({"summary": "模型摘要", "key_points": ["要点A", "要点B"], "gaps": ["缺口X"]})

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _FakeLlm())
        WorkflowStore().create_or_get_map("r2", workflow_id="blog-r2", engine="temporal", owner_id="u1")
        out = research_mod.research("r2", "主题", tenant_id="", user_id="u1")
        res = out["research"]
        assert res["queries"] == ["q-llm", "q-llm-2"] and res["queries_source"] == "llm"
        assert res["digest_source"] == "llm"
        assert res["summary"] == "模型摘要" and res["key_points"] == ["要点A", "要点B"] and res["gaps"] == ["缺口X"]
        calls = WorkflowStore().list_llm_calls("r2")
        assert sorted(c["purpose"] for c in calls) == ["research_digest", "research_queries"]
        assert all(c["cost_usd"] > 0 for c in calls)
        assert res["sources"] == ["chunk_0", "chunk_1", "chunk_2"]

    def test_research_degrades_when_retrieval_unavailable(self, monkeypatch):
        import services.retrieval_pipeline_service as rp
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        monkeypatch.setattr(rp, "get_retrieval_pipeline_service", lambda: (_ for _ in ()).throw(RuntimeError("rag down")))
        WorkflowStore().create_or_get_map("r3", workflow_id="blog-r3", engine="temporal", owner_id="u1")
        out = research_mod.research("r3", "主题", user_id="u1")
        res = out["research"]
        assert res["degraded"] is True and res["sources"] == [] and res["citations"] == []
        assert "未检索到可用引用" in res["summary"]
        assert res["gaps"]  # 无引用时给出资料缺口
        audit = [a for a in WorkflowStore().list_node_audit("r3") if a["node"] == "research"]
        assert audit and audit[0]["degraded"] == 1

    def test_research_rejects_cross_tenant_and_cross_user(self, monkeypatch):
        _fake_pipeline(monkeypatch, _citations(1))
        store = WorkflowStore()
        store.create_or_get_map("r4", workflow_id="blog-r4", engine="temporal", tenant_id="tn", owner_id="u1")
        denied_tenant = research_mod.research("r4", "主题", tenant_id="other", user_id="u1")
        assert denied_tenant["ok"] is False and denied_tenant["error"]["code"] == "tenant_denied"
        denied_user = research_mod.research("r4", "主题", tenant_id="tn", user_id="u2")
        assert denied_user["ok"] is False and denied_user["error"]["code"] == "permission_denied"
        # 被拒绝的步骤不落步骤结果（后续重试仍可正常执行）
        assert compat.get_step_result("r4", "research") is None


# ══════════════════════════ review ══════════════════════════


class TestReviewNode:
    OUTLINE = {"title": "T", "sections": [
        {"id": "s1", "title": "主题：背景与问题"},
        {"id": "s2", "title": "主题：实现与示例"},
    ]}

    def test_metrics_and_rule_review(self):
        md = "## 背景与问题\n\n正文引用了 [chunk_0] 与 [bogus_ref]。\n\n## 实现与示例\n\n```python\nprint(1)\n```\n\n更多内容。"
        metrics = review_mod.compute_metrics(md, self.OUTLINE, [{"chunk_id": "chunk_0"}], 100)
        assert metrics["sections_covered"] == 2 and metrics["section_coverage"] == 1.0
        assert metrics["valid_citations"] == 1 and metrics["invalid_citations"] == ["bogus_ref"]
        assert metrics["code_blocks"] == 1 and metrics["paragraphs"] >= 3
        assert 0 < metrics["completion_ratio"] < 1
        rule = review_mod.rule_review(metrics)
        assert rule["source"] == "rule" and rule["score"] > 0

    def test_rule_review_flags_missing_structure_and_length(self):
        metrics = review_mod.compute_metrics("## 无关\n\n短", self.OUTLINE, [], 500)
        rule = review_mod.rule_review(metrics)
        assert rule["approved"] is False
        types = {(i["type"], i["severity"]) for i in rule["issues"]}
        assert ("structure", "high") in types and ("length", "high") in types
        assert ("citation", "low") in types

    def test_review_falls_back_to_rule_when_llm_unavailable(self, monkeypatch):
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        WorkflowStore().create_or_get_map("v1", workflow_id="blog-v1", engine="temporal", owner_id="u1")
        md = "## 背景与问题\n\n内容 [chunk_0]\n\n## 实现与示例\n\n内容内容内容内容内容内容"
        out = review_mod.review("v1", md, outline=self.OUTLINE, citations=[{"chunk_id": "chunk_0"}], target_word_count=20, user_id="u1")
        result = out["review"]
        assert result["source"] == "rule" and result["degraded"] is True
        assert result["approved"] is True and result["score"] >= 80
        calls = WorkflowStore().list_llm_calls("v1")
        assert len(calls) == 1 and calls[0]["status"] == "degraded" and calls[0]["purpose"] == "review"
        audit = [a for a in WorkflowStore().list_node_audit("v1") if a["node"] == "review"]
        assert audit and audit[0]["degraded"] == 1 and audit[0]["payload"]["source"] == "rule"

    def test_review_uses_llm_and_enforces_hard_rule_issues(self, monkeypatch):
        import services.llm_service as llm_mod

        class _FakeLlm:
            text_model = "gpt-4o"

            def chat(self, messages, temperature=0.7, response_format=None, **kwargs):
                return json.dumps({"score": 95, "approved": True, "issues": [], "summary": "很好"})

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _FakeLlm())
        WorkflowStore().create_or_get_map("v2", workflow_id="blog-v2", engine="temporal", owner_id="u1")
        out = review_mod.review("v2", "## 无关\n\n短", outline=self.OUTLINE, citations=[], target_word_count=500, user_id="u1")
        result = out["review"]
        assert result["source"] == "llm" and result["summary"] == "很好"
        # 客观硬性问题（章节缺失/字数严重不足）不能被模型高分掩盖
        assert result["approved"] is False and result["score"] <= 70
        assert any(i["type"] == "structure" and i["severity"] == "high" for i in result["issues"])
        # 步骤幂等：再次调用复用结果，不重复调用模型
        calls_before = len(WorkflowStore().list_llm_calls("v2"))
        again = review_mod.review("v2", "## 无关\n\n短", outline=self.OUTLINE, citations=[], target_word_count=500, user_id="u1")
        assert again == out and len(WorkflowStore().list_llm_calls("v2")) == calls_before

    def test_review_llm_good_doc_approved(self, monkeypatch):
        import services.llm_service as llm_mod

        class _FakeLlm:
            text_model = "gpt-4o"

            def chat(self, messages, temperature=0.7, response_format=None, **kwargs):
                return json.dumps({"score": 88, "approved": True, "issues": [{"severity": "low", "type": "style", "message": "可优化"}], "summary": "通过"})

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _FakeLlm())
        WorkflowStore().create_or_get_map("v3", workflow_id="blog-v3", engine="temporal", owner_id="u1")
        md = "## 背景与问题\n\n内容 [chunk_0]\n\n## 实现与示例\n\n" + "内容" * 60
        out = review_mod.review("v3", md, outline=self.OUTLINE, citations=[{"chunk_id": "chunk_0"}], target_word_count=60, user_id="u1")
        result = out["review"]
        assert result["approved"] is True and result["score"] == 88 and len(result["issues"]) == 1
        assert result["metrics"]["valid_citations"] == 1
        assert result["llm"]["ok"] is True and result["llm"]["cost_usd"] > 0


# ══════════════════════════ 多租户 / 空间隔离 ══════════════════════════


class TestTenantAndWorkspaceIsolation:
    def test_cross_tenant_task_denied_for_all_nodes(self, monkeypatch):
        _fake_pipeline(monkeypatch, _citations(1))
        store = WorkflowStore()
        store.create_or_get_map("i1", workflow_id="blog-i1", engine="temporal", tenant_id="tnA", owner_id="uA")
        assert compat.plan_outline("i1", "主题", tenant_id="tnB", user_id="uA")["error"]["code"] == "tenant_denied"
        assert compat.write_section("i1", "s1", "标题", tenant_id="tnB", user_id="uA")["error"]["code"] == "tenant_denied"
        assert compat.assemble("i1", {"topic": "t"}, tenant_id="tnB")["error"]["code"] == "tenant_denied"
        assert compat.rag_retrieve("i1", "tnB", "uA", "q")["error"]["code"] == "tenant_denied"
        # 被拒绝的调用不写步骤结果、不泄漏数据
        assert compat.get_step_result("i1", "outline") is None
        assert compat.get_step_result("i1", "assemble") is None

    def test_workspace_membership_and_revocation(self, monkeypatch):
        _fake_pipeline(monkeypatch, _citations(1))
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        ws = WorkspaceService()
        space = ws.create_workspace("tnA", "研发一部", created_by="uA")
        ws.upsert_member("tnA", space["id"], "uA", "creator")
        ws.upsert_member("tnA", space["id"], "approver1", "approver")
        other_space = ws.create_workspace("tnA", "市场部", created_by="uM")
        ws.upsert_member("tnA", other_space["id"], "uM", "creator")

        store = WorkflowStore()
        store.create_or_get_map(
            "i2", workflow_id="blog-i2", engine="temporal", tenant_id="tnA", workspace_id=space["id"], owner_id="uA",
        )
        store.update_map("i2", status="interrupted", pending_approval_round=1)
        _insert_task("i2", status="interrupted", user_id="uA")

        # 所有者可访问节点；同租户其他空间的成员被拒绝（跨空间隔离）
        assert compat.check_task_access("i2", caller_tenant_id="tnA", caller_user_id="uA", permission="generate:write")[0] is True
        ok, code, _ = compat.check_task_access("i2", caller_tenant_id="tnA", caller_user_id="uM", permission="task:approve")
        assert ok is False and code == "workspace_denied"  # 非本空间成员

        # 审批人：同空间 approver 角色可审批但不可写
        assert compat.check_task_access("i2", caller_tenant_id="tnA", caller_user_id="approver1", permission="task:approve")[0] is True
        # 撤权（移出空间）→ 立即拒绝
        assert ws.remove_member("tnA", space["id"], "approver1") is True
        ok, code, _ = compat.check_task_access("i2", caller_tenant_id="tnA", caller_user_id="approver1", permission="task:approve")
        assert ok is False and code == "workspace_denied"

        # 审批处理：审批期间权限撤销后提交审批被拒绝（403），不投递 Signal
        store.update_map("i2", pending_approval_round=1)
        client = _RecordingClient()
        handler = ApprovalHandler(store=store, client=client)
        status, body = handler.submit_approval("i2", "accept", actor="approver1", tenant_id="tnA", request_id="req-1")
        assert status == 403 and body["code"] == "workspace_denied"
        assert client.signals == []

    def test_owner_removed_from_workspace_is_denied(self, monkeypatch):
        ws = WorkspaceService()
        space = ws.create_workspace("tnA", "研发二部", created_by="uA")
        ws.upsert_member("tnA", space["id"], "uA", "creator")
        WorkflowStore().create_or_get_map(
            "i3", workflow_id="blog-i3", engine="temporal", tenant_id="tnA", workspace_id=space["id"], owner_id="uA",
        )
        assert compat.check_task_access("i3", caller_tenant_id="tnA", caller_user_id="uA", permission="kb:read")[0] is True
        ws.remove_member("tnA", space["id"], "uA")  # 离职/调岗
        ok, code, _ = compat.check_task_access("i3", caller_tenant_id="tnA", caller_user_id="uA", permission="kb:read")
        assert ok is False and code == "workspace_denied"
        # admin 不受空间成员限制
        assert compat.check_task_access("i3", caller_tenant_id="tnA", caller_user_id="admin", permission="kb:read", is_admin=True)[0] is True
        # 取消同样被拒绝
        status, body = ApprovalHandler(store=WorkflowStore(), client=_RecordingClient()).cancel("i3", actor="uA", tenant_id="tnA")
        assert status == 403 and body["code"] == "workspace_denied"

    def test_retrieval_principal_uses_live_roles_after_revocation(self, monkeypatch):
        seen = []
        _fake_pipeline(monkeypatch, _citations(1), seen)
        ws = WorkspaceService()
        space = ws.create_workspace("tnA", "研发三部", created_by="uA")
        ws.upsert_member("tnA", space["id"], "uA", "creator")
        ws.upsert_member("tnA", space["id"], "uB", "approver")
        WorkflowStore().create_or_get_map(
            "i4", workflow_id="blog-i4", engine="temporal", tenant_id="tnA", workspace_id=space["id"], owner_id="uA",
        )
        compat.rag_retrieve("i4", "tnA", "uA", "q1")
        roles_before = seen[-1]["role_ids"]
        assert "workspace:creator" in roles_before and f"ws:{space['id']}" in roles_before
        ws.upsert_member("tnA", space["id"], "uA", "member")  # 降级授权
        compat.rag_retrieve("i4", "tnA", "uA", "q2")
        roles_after = seen[-1]["role_ids"]
        assert "workspace:member" in roles_after and "workspace:creator" not in roles_after


class _RecordingClient:
    def __init__(self):
        self.signals = []
        self.cancels = []

    def signal_approval(self, workflow_id, payload):
        self.signals.append((workflow_id, payload))
        return {"delivered": True}

    def cancel_workflow(self, workflow_id, payload):
        self.cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}

    def describe_workflow(self, workflow_id):
        return {"workflow_id": workflow_id, "status": "running"}


# ══════════════════════════ 内部接口（阶段 2）══════════════════════════


class TestPhase2InternalApi:
    @pytest.fixture
    def client(self):
        from flask import Flask
        from routes.internal_workflow_routes import internal_workflow_bp

        app = Flask(__name__)
        app.register_blueprint(internal_workflow_bp)
        return app.test_client()

    @staticmethod
    def _signed(method, path, payload):
        body = encode_body(payload)
        headers = sign_request(method, path, body, service=SERVICE_TS)
        headers["Content-Type"] = "application/json"
        return body, headers

    def test_unauthorized_rejected(self, client):
        assert client.post("/internal/workflow/compat/research", json={"task_id": "t1"}).status_code == 401
        assert client.post("/internal/workflow/compat/review", json={"task_id": "t1"}).status_code == 401
        assert client.post("/internal/workflow/compat/llm", json={"task_id": "t1"}).status_code == 401
        assert client.get("/internal/workflow/audit/t1").status_code == 401

    def test_research_and_review_endpoints(self, client, monkeypatch):
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        _fake_pipeline(monkeypatch, [])
        WorkflowStore().create_or_get_map("t5", workflow_id="blog-t5", engine="temporal", tenant_id="tn", owner_id="u1")
        body, headers = self._signed("POST", "/internal/workflow/compat/research", {"task_id": "t5", "topic": "主题", "tenant_id": "tn", "user_id": "u1"})
        resp = client.post("/internal/workflow/compat/research", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["research"]["queries_source"] == "rule"
        body, headers = self._signed("POST", "/internal/workflow/compat/review", {"task_id": "t5", "markdown": "## 标题\n\n内容", "tenant_id": "tn", "user_id": "u1"})
        resp = client.post("/internal/workflow/compat/review", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["review"]["source"] == "rule"
        # 跨租户调用 → 403（错误映射）
        body, headers = self._signed("POST", "/internal/workflow/compat/research", {"task_id": "t5", "topic": "主题", "tenant_id": "evil", "user_id": "u1"})
        resp = client.post("/internal/workflow/compat/research", data=body, headers=headers)
        assert resp.status_code == 403 and resp.json["error"]["code"] == "tenant_denied"

    def test_llm_endpoint_and_audit_summary(self, client, monkeypatch):
        import services.llm_service as llm_mod

        class _FakeLlm:
            text_model = "gpt-4o"

            def chat(self, messages, temperature=0.7, response_format=None, **kwargs):
                return "hello"

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: _FakeLlm())
        WorkflowStore().create_or_get_map("t6", workflow_id="blog-t6", engine="temporal", tenant_id="tn", owner_id="u1")
        body, headers = self._signed("POST", "/internal/workflow/compat/llm", {
            "task_id": "t6", "purpose": "section", "messages": [{"role": "user", "content": "hi"}], "tenant_id": "tn", "user_id": "u1", "json_mode": False,
        })
        resp = client.post("/internal/workflow/compat/llm", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["ok"] is True and resp.json["content"] == "hello"
        body, headers = self._signed("POST", "/internal/workflow/audit/node", {"task_id": "t6", "node": "outline", "payload": {"sections": 4}})
        resp = client.post("/internal/workflow/audit/node", data=body, headers=headers)
        assert resp.status_code == 202 and resp.json["success"] is True
        path = "/internal/workflow/audit/t6"
        headers = sign_request("GET", path, b"", service=SERVICE_TS)
        resp = client.get(path, headers=headers)
        assert resp.status_code == 200
        data = resp.json
        assert data["cost"]["llm_calls"] == 1 and data["cost"]["total_tokens"] > 0 and data["cost"]["cost_usd"] > 0
        assert data["cost"]["node_events"] == 1 and data["cost"]["by_purpose"]["section"]["calls"] == 1
        assert [c["purpose"] for c in data["llm_calls"]] == ["section"]

    def test_llm_endpoint_rejects_cross_tenant(self, client):
        WorkflowStore().create_or_get_map("t7", workflow_id="blog-t7", engine="temporal", tenant_id="tn", owner_id="u1")
        body, headers = self._signed("POST", "/internal/workflow/compat/llm", {
            "task_id": "t7", "purpose": "x", "messages": [{"role": "user", "content": "hi"}], "tenant_id": "evil", "user_id": "u1",
        })
        resp = client.post("/internal/workflow/compat/llm", data=body, headers=headers)
        assert resp.status_code == 403 and resp.json["error"]["code"] == "tenant_denied"


# ══════════════════════════ 阶段 2 观测 / 监控 / 脚本 ══════════════════════════


class TestObservability:
    def test_metrics_snapshot_and_task_trace(self, monkeypatch):
        from services.workflow_engine.observability import metrics_snapshot, task_trace

        store = WorkflowStore()
        store.create_or_get_map("obs1", workflow_id="blog-obs1", engine="temporal", tenant_id="tn", owner_id="u1")
        store.update_map("obs1", status="interrupted", pending_approval_round=1)
        store.register_approval("obs1", 1, "req-1", "accept", "u1")
        store.ingest_event("obs1", "e1", "progress", 1, {"stage": "planner"})
        store.try_insert_settlement("obs2", "completed", "obs2")
        snapshot = metrics_snapshot(store)
        assert snapshot["task_map_by_status"]["interrupted"] >= 1
        assert snapshot["awaiting_approval"] >= 1
        assert snapshot["pending_events"] >= 1
        assert snapshot["undelivered_approvals"] >= 1
        assert snapshot["settlements_by_status"]["completed"] >= 1
        assert snapshot["unsettled_quota"] >= 1
        assert "terminal_sync_seconds_avg" in snapshot and "llm" in snapshot

        trace = task_trace("obs1", store)
        assert trace["map"]["workflow_id"] == "blog-obs1"
        assert len(trace["approvals"]) == 1 and trace["approvals"][0]["request_id"] == "req-1"
        assert len(trace["events"]) == 1 and trace["events"][0]["event_id"] == "e1"
        assert trace["cost"]["task_id"] == "obs1"

    def test_health_payload_includes_workflow_components(self, monkeypatch):
        import api as api_mod
        from services.db.connection import connection_scope
        from services.db.dialect import apply_ddl

        monkeypatch.delenv("WORKFLOW_ENGINE", raising=False)
        with connection_scope() as conn:
            apply_ddl(conn, "CREATE TABLE IF NOT EXISTS _probe (id INTEGER)", get_dialect())
        payload, status = api_mod.build_health_payload()
        assert status in (200, 503)
        comps = payload["components"]
        assert "workflow_engine" in comps
        assert comps["workflow_engine"]["enabled"] is False
        assert comps["workflow_ts"].get("skipped") is True

    def test_health_reports_degraded_when_ts_unreachable_and_enabled(self, monkeypatch):
        import api as api_mod

        monkeypatch.setenv("WORKFLOW_ENGINE", "temporal")
        monkeypatch.setenv("WORKFLOW_TS_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("HEALTH_STRICT", "false")
        payload, status = api_mod.build_health_payload()
        comps = payload["components"]
        assert comps["workflow_engine"]["enabled"] is True
        assert comps["workflow_ts"]["ok"] is False
        assert payload["status"] == "degraded"
        assert status == 200  # HEALTH_STRICT=false 时不返回 503

    def test_metrics_and_trace_routes_require_admin_or_owner(self, monkeypatch):
        from flask import Flask, jsonify
        from services.auth.context import current_user_context
        from services.workflow_engine.observability import metrics_snapshot, task_trace

        app = Flask(__name__)

        @app.route("/api/workflow/metrics")
        def _metrics():
            user = current_user_context()
            if not bool(getattr(user, "is_admin", False)):
                return jsonify({"success": False, "error": "仅管理员可访问"}), 403
            return jsonify({"success": True, "metrics": metrics_snapshot()})

        @app.route("/api/workflow/tasks/<task_id>/trace")
        def _trace(task_id):
            user = current_user_context()
            mapping = WorkflowStore().get_map(task_id) or {}
            owner = str(mapping.get("owner_id") or "")
            if not bool(getattr(user, "is_admin", False)) and owner and owner != user.user_id:
                return jsonify({"success": False}), 404
            return jsonify({"success": True, "trace": task_trace(task_id)})

        client = app.test_client()
        WorkflowStore().create_or_get_map("obs2", workflow_id="blog-obs2", engine="temporal", owner_id="u1")
        assert client.get("/api/workflow/metrics", headers={"X-User-Id": "u1"}).status_code == 403
        monkeypatch.setenv("USER_ADMIN_IDS", "admin1")
        assert client.get("/api/workflow/metrics", headers={"X-User-Id": "admin1"}).status_code == 200
        assert client.get("/api/workflow/tasks/obs2/trace", headers={"X-User-Id": "u2"}).status_code == 404
        assert client.get("/api/workflow/tasks/obs2/trace", headers={"X-User-Id": "u1"}).status_code == 200


class TestPhase2Scripts:
    def test_quality_eval_script_runs_and_reports(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("workflow_quality_eval", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "scripts" / "workflow_quality_eval.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        report = mod.evaluate(samples=[mod.SAMPLES[0]], thresholds={"review_score": 5})
        assert report["summary"]["samples"] == 1
        row = report["results"][0]
        assert row["id"] == "sample_full_material"
        assert "section_coverage" in row["diffs"]
        assert row["legacy"]["key_fact_hit_rate"] is not None
        assert report["summary"]["passed"] is True

    def test_mix_load_helpers(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location("workflow_mix_load", str(Path(__file__).resolve().parents[1] / "scripts" / "workflow_mix_load.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.parse_mix("generate=2,approval=1") == {"generate": 2, "approval": 1}
        assert mod._pct([1, 2, 3, 4, 5], 0.95) == 5.0
        assert mod._pct([], 0.5) == 0.0

    def test_backup_restore_drill_roundtrip(self, tmp_path):
        import sqlite3
        import importlib.util
        from pathlib import Path

        backend_dir = tmp_path / "backend"
        data_dir = backend_dir / "data"
        artifacts = backend_dir / "outputs"
        data_dir.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        (artifacts / "a.md").write_text("artifact", encoding="utf-8")
        conn = sqlite3.connect(str(data_dir / "task_queue.db"))
        conn.executescript("""
            CREATE TABLE task_queue (id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE workflow_task_map (task_id TEXT PRIMARY KEY, workflow_id TEXT, engine TEXT, tenant_id TEXT, workspace_id TEXT, owner_id TEXT, status TEXT, pending_approval_round INTEGER);
            CREATE TABLE workflow_terminal_settlements (task_id TEXT PRIMARY KEY, status TEXT, result_ref TEXT, quota_settled INTEGER, detail TEXT, settled_at TEXT);
            CREATE TABLE workflow_pending_events (id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE workflow_approval_requests (id TEXT PRIMARY KEY, delivered INTEGER);
            INSERT INTO task_queue VALUES ('t1','completed'), ('t2','interrupted');
            INSERT INTO workflow_task_map VALUES ('t1','blog-t1','temporal','tn','ws1','u1','completed',0), ('t2','blog-t2','temporal','tn','ws1','u1','interrupted',1);
            INSERT INTO workflow_terminal_settlements VALUES ('t1','completed','t1',1,'','2026-01-01T00:00:00');
            INSERT INTO workflow_approval_requests VALUES ('a1',0);
        """)
        conn.commit()
        conn.close()
        conn = sqlite3.connect(str(data_dir / "banana_blog.db"))
        conn.execute("CREATE TABLE h (id INTEGER)")
        conn.commit()
        conn.close()

        spec = importlib.util.spec_from_file_location("workflow_backup_restore_drill", str(Path(__file__).resolve().parents[1] / "scripts" / "workflow_backup_restore_drill.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        work = tmp_path / "work"
        meta = mod.backup(str(backend_dir), str(artifacts), str(work))
        assert meta["dbs"]["task_queue.db"]["size"] > 0
        assert meta["artifact_files"] == 1
        restored = mod.restore(str(work))
        assert restored["restored"]["task_queue.db"]["sha256"] == meta["dbs"]["task_queue.db"]["sha256"]
        report = mod.verify(str(work))
        checks = report["checks"]
        assert report["passed"] is True
        assert checks["task_map_identity_fields_consistent"] is True
        assert checks["pending_approval_tasks"] == 1 and checks["pending_approval_workflows"] == ["blog-t2"]
        assert checks["terminal_reconcile_ok"] is True
        assert checks["undelivered_approvals"] == 1
        assert checks["artifacts_checked"] == 1 and checks["artifacts_ok"] is True
