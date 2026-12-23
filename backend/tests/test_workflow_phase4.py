"""阶段 4 测试（企业审核流 TS 迁移 + Stagehand 账号隔离/发布确认/回执对账），不依赖真实 Temporal/浏览器/网络。

覆盖：
- 统一工具契约：TS 工具注册表声明企业审核与发布工具（version/policy/schema/confirmationRequired/reconcileBeforeRetry）
  以及 TS 工具分派器的权限/确认策略（TS vitest 覆盖；本文件覆盖 Python 侧对应内部接口）；
- 企业审核流：
  - 引擎选择（默认 python 保留 LangGraph 回落；ENTERPRISE_WORKFLOW_ENGINE=temporal / 请求显式 engine）；
  - 路由创建：temporal 走 TS 启动（稳定 workflow_id；启动失败 → handoff_failed；启动结果未知先查再重试）；
  - 内部回调：retrieve/draft（按修订轮次幂等、无 LLM 可追溯回退）/awaiting/decision（approve/revise/reject、
    request_id 幂等、旧轮次 409、修订超限转失败）/begin-revision/fail/cancel；
  - 审批 Signal：round + request_id 去重、终态拒绝、TS 不可达保留 503 可重试；
  - 取消：TS 取消 + 本地终态；
  - 跨租户内部回调拒绝（403）；SqlWorkflowStore 迁移列与往返读写；
- 发布侧：
  - 账号隔离：作用域解析 account_ref 确定性；隔离路径在 PUBLISH_ACCOUNT_STATE_DIR 下且防穿越；未绑定拒绝（不回落共享账号）；
    `PUBLISH_ACCOUNT_LEGACY_SHARED=true` 才允许遗留共享兜底；
  - 显式确认：发布路由创建作业返回 202 pending_confirmation（无确认不执行）；未确认时 execute 返回 confirmation_required；
    confirm 权限（publish:confirm）与幂等（同 round/request_id）；reject 不执行；跨租户 404；
  - 执行幂等与重复发布防护：同幂等键复用已发布结果（already_published）；in_flight/uncertain 不重复执行；
    不同幂等键同尝试号 → attempt_conflict；成功写入已发布文章记录；
  - 回执对账：结果未知 → 先 reconcile（本地账本命中 published / 远端 probe published / not_published 允许重试 /
    unknown 转人工）；明确失败重试可达上限后转 manual_review；Python 回落编排完整跑通；
  - ModelGuard 接入：before_tool_call/after_tool_call 携带按租户/空间/用户/账号隔离的 session，enforce deny 时拒绝发布且不执行；
- 内部接口鉴权：未签名 401；签名后回调可用。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import httpx
import pytest

from services.db.dialect import apply_ddl, get_dialect
from services.enterprise_workflow import SqlWorkflowStore


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import services.db.connection as db_conn
    import services.workflow_engine.store as wf_store
    import services.workspace_service as ws_mod
    from services import enterprise_workflow as ew
    from services.db.connection import connection_scope
    from services.workspace_service import WorkspaceService

    db_file = tmp_path / "phase4.db"
    monkeypatch.setattr(db_conn, "default_sqlite_path", lambda: str(db_file))
    monkeypatch.setattr(wf_store, "default_workflow_db_path", lambda: str(db_file))
    monkeypatch.setattr(ws_mod, "_workspace_service", None)
    monkeypatch.setattr(ws_mod, "get_workspace_service", lambda: WorkspaceService())
    monkeypatch.setattr(ew, "workflow_store", ew.EnterpriseWorkflowStore())
    monkeypatch.setattr(ew, "_is_mysql", lambda: False)
    for name in (
        "ENTERPRISE_WORKFLOW_ENGINE", "ENTERPRISE_WORKFLOW_STORE", "ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS",
        "ENTERPRISE_WORKFLOW_MAX_ROUNDS", "PUBLISH_WORKFLOW_ENGINE", "PUBLISH_STAGEHAND_ENABLED",
        "PUBLISH_ACCOUNT_STATE_DIR", "PUBLISH_ACCOUNT_ID", "PUBLISH_ACCOUNT_LEGACY_SHARED", "PUBLISH_MAX_ATTEMPTS",
        "PUBLISH_CONFIRMATION_TIMEOUT_SECONDS", "PUBLISH_RECEIPT_PROBE_URL", "PUBLISH_EXECUTE_TIMEOUT_MS",
        "WORKFLOW_TS_URL", "WORKFLOW_TS_HMAC_SECRET", "USER_AUTH_REQUIRED", "USER_ADMIN_IDS", "USER_TOKEN_SECRET",
        "DB_BACKEND", "MODELGUARD_ENABLED", "MODELGUARD_TOOL_GATE_MODE", "MODELGUARD_FAIL_OPEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKFLOW_TS_HMAC_SECRET", "phase4-secret")
    monkeypatch.setenv("USER_TOKEN_SECRET", "phase4-user-secret")
    monkeypatch.setenv("PUBLISH_ACCOUNT_STATE_DIR", str(tmp_path / "publish_accounts"))
    # publish_jobs / publish_attempts / publish_confirmations 与 workflow 表同库（_default_db_path 经 wf_store 指向 tmp）
    with connection_scope() as conn:
        apply_ddl(conn, wf_store.WORKFLOW_ENGINE_SCHEMA_SQL, get_dialect())
    from services import publish_job_service as pjs
    import services.published_article_service as pas
    from pathlib import Path as _Path

    # 已发布文章账本隔离到 tmp（独立 sqlite 文件，不污染仓库 data/）
    _orig_init = pas.PublishedArticleService.__init__

    def _isolated_init(self, db_path=None):
        _orig_init(self, db_path=str(tmp_path / "published_articles.db"))

    monkeypatch.setattr(pas.PublishedArticleService, "__init__", _isolated_init)
    # 避免触发真实飞书通知 / 历史库写入
    monkeypatch.setattr("services.enterprise_runtime._notify_review", lambda run: None)
    pjs.register_publish_executor(None)
    pjs.register_receipt_probe(None)
    from integrations.modelguard import reset_modelguard_plugin

    reset_modelguard_plugin()
    yield tmp_path
    pjs.register_publish_executor(None)
    pjs.register_receipt_probe(None)
    reset_modelguard_plugin()


def _app_with(*blueprints):
    from flask import Flask

    app = Flask(__name__)
    for bp in blueprints:
        app.register_blueprint(bp)
    return app.test_client()


def _auth_headers(user_id: str, **claims) -> Dict[str, str]:
    from services.auth.context import issue_token

    token = issue_token(user_id, roles=claims.pop("roles", ["user"]), **claims)
    return {"Authorization": f"Bearer {token}"}


def _signed(method: str, path: str, payload: Any):
    from services.workflow_engine.identity import SERVICE_TS, encode_body, sign_request

    body = encode_body(payload)
    headers = sign_request(method, path, body, service=SERVICE_TS)
    headers["Content-Type"] = "application/json"
    return body, headers


def _internal_client():
    from routes.internal_workflow_routes import internal_workflow_bp

    return _app_with(internal_workflow_bp)


class _FakeTsClient:
    """记录企业审核流/发布工作流调用（替代真实 TS 服务）。"""

    def __init__(self):
        self.enterprise_started: List[Dict[str, Any]] = []
        self.enterprise_signals: List[Dict[str, Any]] = []
        self.enterprise_cancels: List[str] = []
        self.publish_started: List[Dict[str, Any]] = []
        self.publish_signals: List[Dict[str, Any]] = []
        self.publish_cancels: List[str] = []
        self.fail_start = False

    def start_enterprise_workflow(self, payload):
        from services.workflow_engine.client import WorkflowClientError

        if self.fail_start:
            raise WorkflowClientError("ts down", ambiguous=True)
        self.enterprise_started.append(payload)
        return {"workflow_id": payload["workflow_id"], "run_id": "r1", "already_exists": False}

    def describe_enterprise_workflow(self, workflow_id):
        from services.workflow_engine.client import WorkflowClientError

        if self.fail_start:
            raise WorkflowClientError("ts down", ambiguous=True)
        return {"workflow": {"workflow_id": workflow_id, "status": "running"}}

    def signal_enterprise_approval(self, workflow_id, payload):
        self.enterprise_signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}

    def cancel_enterprise_workflow(self, workflow_id, payload):
        self.enterprise_cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}

    def start_publish_workflow(self, payload):
        from services.workflow_engine.client import WorkflowClientError

        if self.fail_start:
            raise WorkflowClientError("ts down", ambiguous=True)
        self.publish_started.append(payload)
        return {"workflow_id": payload["workflow_id"], "run_id": "p1", "already_exists": False}

    def describe_publish_workflow(self, workflow_id):
        return {"workflow": {"workflow_id": workflow_id, "status": "running"}}

    def signal_publish_confirmation(self, workflow_id, payload):
        self.publish_signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}

    def cancel_publish_workflow(self, workflow_id, payload):
        self.publish_cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}


@pytest.fixture
def fake_ts(monkeypatch):
    from services.workflow_engine import client as client_mod

    fake = _FakeTsClient()
    monkeypatch.setattr(client_mod, "WorkflowTsClient", lambda *a, **kw: fake)
    return fake


def _create_run(client, **kwargs):
    payload = {"template_id": "solution_proposal", "name": "Q3 proposal", "input": {"topic": "CRM"}}
    payload.update(kwargs)
    return client.post("/api/workflows/runs", json=payload, headers={"X-User-Id": "sales-01"})


# ══════════════════════════ 企业审核流：引擎与路由 ══════════════════════════


class TestEnterpriseEngineAndRoutes:
    def test_default_engine_is_python_legacy_path(self, monkeypatch):
        from services import enterprise_runtime

        monkeypatch.delenv("ENTERPRISE_WORKFLOW_ENGINE", raising=False)
        assert enterprise_runtime.resolve_enterprise_engine() == "python"
        assert enterprise_runtime.resolve_enterprise_engine({"engine": "temporal"}) == "temporal"
        monkeypatch.setenv("ENTERPRISE_WORKFLOW_ENGINE", "temporal")
        assert enterprise_runtime.resolve_enterprise_engine() == "temporal"
        assert enterprise_runtime.resolve_enterprise_engine({"engine": "python"}) == "python"

    def test_temporal_create_starts_workflow_with_stable_id(self, monkeypatch, fake_ts):
        from routes.workflow_routes import workflow_bp

        monkeypatch.setenv("ENTERPRISE_WORKFLOW_ENGINE", "temporal")
        client = _app_with(workflow_bp)
        resp = _create_run(client)
        assert resp.status_code == 201
        run = resp.json["run"]
        assert run["engine"] == "temporal" and run["workflow_id"] == f"enterprise-{run['id']}"
        assert run["status"] == "running" and run["pending_approval_round"] == 0
        assert len(fake_ts.enterprise_started) == 1
        started = fake_ts.enterprise_started[0]
        assert started["run_id"] == run["id"] and started["workflow_id"] == run["workflow_id"]
        assert started["user_id"] == "sales-01" and started["template_id"] == "solution_proposal"
        assert started["approval_timeout_seconds"] == 1800 and started["max_rounds"] == 3

    def test_temporal_create_handoff_failure_marks_handoff_failed(self, monkeypatch, fake_ts):
        from routes.workflow_routes import workflow_bp

        monkeypatch.setenv("ENTERPRISE_WORKFLOW_ENGINE", "temporal")
        fake_ts.fail_start = True
        client = _app_with(workflow_bp)
        resp = _create_run(client)
        assert resp.status_code == 201
        run = resp.json["run"]
        assert run["status"] == "handoff_failed" and run["engine"] == "temporal"

    def test_python_engine_keeps_legacy_behavior(self, monkeypatch):
        from routes.workflow_routes import workflow_bp

        monkeypatch.setattr("services.enterprise_workflow_executor.dispatch_workflow", lambda rid: rid)
        client = _app_with(workflow_bp)
        resp = _create_run(client, engine="python")
        assert resp.status_code == 201
        run = resp.json["run"]
        assert run["engine"] == "python" and run["status"] == "pending_review" and run["progress"] == 80


class TestEnterpriseTemporalApproval:
    def _pending_run(self, fake_ts, monkeypatch):
        from routes.workflow_routes import workflow_bp
        from services import enterprise_workflow as ew

        monkeypatch.setenv("ENTERPRISE_WORKFLOW_ENGINE", "temporal")
        client = _app_with(workflow_bp)
        run = _create_run(client).json["run"]
        # 模拟 TS Workflow 回调 record_awaiting（第 1 轮等待审核）
        body, headers = _signed("POST", "/internal/workflow/enterprise/awaiting", {
            "run_id": run["id"], "tenant_id": "default", "round": 1, "revision_round": 0, "draft": "初稿 [d1:c1]",
            "citations": [{"document_id": "d1", "chunk_id": "c1", "title": "T", "content": "x"}],
        })
        resp = _internal_client().post("/internal/workflow/enterprise/awaiting", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["ok"] is True
        return client, run, ew.workflow_store.get_run(run["id"], {"id": "system", "roles": ["admin"]})

    def test_approve_via_signal_writes_completed_and_deduplicates(self, fake_ts, monkeypatch):
        client, run, pending = self._pending_run(fake_ts, monkeypatch)
        assert pending["status"] == "pending_review" and pending["pending_approval_round"] == 1
        assert pending["input"]["draft"] == "初稿 [d1:c1]"
        h = {"X-User-Id": "manager-01"}
        resp = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "approve", "comment": "ok", "request_id": "r-1"}, headers=h)
        assert resp.status_code == 202 and resp.json["delivered"] is True
        assert resp.json["run"]["status"] == "completed" and resp.json["run"]["progress"] == 100
        assert len(fake_ts.enterprise_signals) == 1
        sig = fake_ts.enterprise_signals[0]
        assert sig["workflow_id"] == run["workflow_id"] and sig["round"] == 1 and sig["request_id"] == "r-1" and sig["actor"] == "manager-01"
        # 同 request_id 重投：幂等，不再发 Signal
        again = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "approve", "request_id": "r-1"}, headers=h)
        assert again.status_code == 200 and again.json["duplicate"] is True
        assert len(fake_ts.enterprise_signals) == 1
        # 终态后再次审批 → 400
        late = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "reject", "request_id": "r-2"}, headers=h)
        assert late.status_code == 400

    def test_revise_creates_new_draft_and_reject_ends_run(self, fake_ts, monkeypatch):
        client, run, pending = self._pending_run(fake_ts, monkeypatch)
        h = {"X-User-Id": "manager-01"}
        resp = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "revise", "comment": "补充风险", "request_id": "r-1"}, headers=h)
        assert resp.status_code == 202
        after = resp.json["run"]
        assert after["status"] == "running" and after["revision_round"] == 1 and after["current_step"] == "draft"
        # 修订后草稿按轮次幂等（同 round_no 重放返回缓存）
        from services import enterprise_runtime

        d1 = enterprise_runtime.draft_for_run(run["id"], tenant_id="default", topic="CRM", round_no=1, feedback="补充风险")
        d1b = enterprise_runtime.draft_for_run(run["id"], tenant_id="default", topic="CRM", round_no=1, feedback="补充风险")
        assert d1["draft"] == d1b["draft"] and d1b.get("cached") is True
        # 第 2 轮等待审核 → reject
        body, headers = _signed("POST", "/internal/workflow/enterprise/awaiting", {"run_id": run["id"], "tenant_id": "default", "round": 2, "revision_round": 1, "draft": d1["draft"]})
        assert _internal_client().post("/internal/workflow/enterprise/awaiting", data=body, headers=headers).status_code == 200
        rejected = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "reject", "comment": "不通过", "request_id": "r-2"}, headers=h)
        assert rejected.status_code == 202 and rejected.json["run"]["status"] == "rejected"
        assert len(fake_ts.enterprise_signals) == 2

    def test_internal_decision_guards_round_and_revision_limit(self, fake_ts, monkeypatch):
        client, run, pending = self._pending_run(fake_ts, monkeypatch)
        internal = _internal_client()
        monkeypatch.setenv("ENTERPRISE_WORKFLOW_MAX_ROUNDS", "1")
        # 旧轮次 → 409
        payload = {"run_id": run["id"], "tenant_id": "default", "round": 0, "action": "approve", "request_id": "x"}
        # round 0 视为“未指定”（兼容），用错误轮次 2 验证
        payload["round"] = 2
        body, headers = _signed("POST", "/internal/workflow/enterprise/decision", payload)
        resp = internal.post("/internal/workflow/enterprise/decision", data=body, headers=headers)
        assert resp.status_code == 409 and resp.json["error"]["code"] == "stale_round"
        # batch 首轮修订（revision_round 0 < 1）→ revising 且 revision_round=1
        body, headers = _signed("POST", "/internal/workflow/enterprise/decision", {"run_id": run["id"], "tenant_id": "default", "round": 1, "action": "revise", "request_id": "rev-1"})
        resp = internal.post("/internal/workflow/enterprise/decision", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["status"] == "revising" and resp.json["revision_round"] == 1
        # 再次等待审核（第 2 轮，revision_round=1 达到上限）→ 再修订 → revision_exhausted（失败终态）
        body, headers = _signed("POST", "/internal/workflow/enterprise/awaiting", {"run_id": run["id"], "tenant_id": "default", "round": 2, "revision_round": 1, "draft": "二稿"})
        assert internal.post("/internal/workflow/enterprise/awaiting", data=body, headers=headers).status_code == 200
        body, headers = _signed("POST", "/internal/workflow/enterprise/decision", {"run_id": run["id"], "tenant_id": "default", "round": 2, "action": "revise", "request_id": "rev-2"})
        resp = internal.post("/internal/workflow/enterprise/decision", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["status"] == "revision_exhausted"
        assert resp.json["run"]["status"] == "failed"

    def test_cancel_via_route_and_internal_cancel(self, fake_ts, monkeypatch):
        client, run, pending = self._pending_run(fake_ts, monkeypatch)
        resp = client.post(f"/api/workflows/runs/{run['id']}/cancel", headers={"X-User-Id": "sales-01"})
        assert resp.status_code == 200 and resp.json["run"]["status"] == "cancelled"
        assert fake_ts.enterprise_cancels == [run["workflow_id"]]
        # 终态后取消 → 400
        assert client.post(f"/api/workflows/runs/{run['id']}/cancel", headers={"X-User-Id": "sales-01"}).status_code == 400
        # 内部 cancel 幂等忽略已终态
        body, headers = _signed("POST", "/internal/workflow/enterprise/cancel", {"run_id": run["id"], "tenant_id": "default"})
        resp = _internal_client().post("/internal/workflow/enterprise/cancel", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json.get("ignored") is True

    def test_signal_unreachable_keeps_retryable_503_without_local_state_change(self, fake_ts, monkeypatch):
        from services.workflow_engine import client as client_mod
        from services.workflow_engine.client import WorkflowClientError

        client, run, pending = self._pending_run(fake_ts, monkeypatch)

        def boom(*a, **kw):
            raise WorkflowClientError("ts unreachable", ambiguous=True)

        monkeypatch.setattr(fake_ts, "signal_enterprise_approval", boom)
        resp = client.post(f"/api/workflows/runs/{run['id']}/approval", json={"action": "approve", "request_id": "r-x"}, headers={"X-User-Id": "manager-01"})
        assert resp.status_code == 503 and resp.json["retryable"] is True
        from services import enterprise_workflow as ew

        latest = ew.workflow_store.get_run(run["id"], {"id": "system", "roles": ["admin"]})
        assert latest["status"] == "pending_review"


class TestEnterpriseInternalCallbacks:
    def _run(self, engine="temporal"):
        from services import enterprise_workflow as ew

        return ew.workflow_store.create_run(
            "knowledge_qa", "规范问答", {"topic": "报销 流程", "department": "finance"}, "u1",
            tenant_id="tn1", workspace_id="ws1", engine=engine,
        )

    def test_internal_endpoints_require_signature_and_reject_cross_tenant(self):
        internal = _internal_client()
        assert internal.post("/internal/workflow/enterprise/retrieve", json={"run_id": "x"}).status_code == 401
        run = self._run()
        body, headers = _signed("POST", "/internal/workflow/enterprise/retrieve", {"run_id": run["id"], "tenant_id": "evil-tenant"})
        resp = internal.post("/internal/workflow/enterprise/retrieve", data=body, headers=headers)
        assert resp.status_code == 403 and resp.json["error"]["code"] == "tenant_denied"
        body, headers = _signed("POST", "/internal/workflow/enterprise/decision", {"run_id": "missing", "action": "approve", "request_id": "r"})
        assert internal.post("/internal/workflow/enterprise/decision", data=body, headers=headers).status_code == 404

    def test_retrieve_is_department_scoped_and_draft_falls_back_traceably(self, monkeypatch):
        import services.llm_service as llm_mod

        monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
        calls = {}

        class _FakeDb:
            def get_documents_by_ids(self, ids):
                calls["ids"] = ids
                return [
                    {"id": "d_fin", "title": "报销规范", "department": "finance"},
                    {"id": "d_hr", "title": "考勤", "department": "hr"},
                ]

            def list_ready_documents_for_retrieval(self):
                return [
                    {"id": "d_fin", "title": "报销规范", "department": "finance"},
                    {"id": "d_hr", "title": "考勤", "department": "hr"},
                ]

            def get_chunks_by_documents(self, ids):
                return []

            def get_images_by_document(self, doc_id):
                return []

        class _FakeKnowledge:
            def get_merged_knowledge_v2(self, documents, chunks, images, web, max_items=12):
                class _Item:
                    def __init__(self, doc):
                        self._doc = doc

                    def to_dict(self):
                        return {"document_id": self._doc["id"], "chunk_id": f"{self._doc['id']}:c1", "title": self._doc["title"], "content": "报销 流程 说明", "relevance_score": 0.9}

                return [_Item(d) for d in documents]

        import services.database_service as db_mod
        import services.knowledge_service as ks_mod

        monkeypatch.setattr(db_mod, "get_db_service", lambda: _FakeDb())
        monkeypatch.setattr(ks_mod, "get_knowledge_service", lambda: _FakeKnowledge())
        run = self._run()
        internal = _internal_client()
        body, headers = _signed("POST", "/internal/workflow/enterprise/retrieve", {"run_id": run["id"], "tenant_id": "tn1", "topic": "报销 流程", "department": "finance"})
        resp = internal.post("/internal/workflow/enterprise/retrieve", data=body, headers=headers)
        assert resp.status_code == 200
        results = resp.json["results"]
        # 只保留 finance 部门文档（hr 文档被过滤）
        assert [r["document_id"] for r in results] == ["d_fin"]
        body, headers = _signed("POST", "/internal/workflow/enterprise/draft", {"run_id": run["id"], "tenant_id": "tn1", "topic": "报销 流程", "evidence": "", "citations": results, "round": 0})
        resp = internal.post("/internal/workflow/enterprise/draft", data=body, headers=headers)
        assert resp.status_code == 200
        assert resp.json["source"] == "fallback" and "[d_fin:d_fin:c1]" in resp.json["draft"]
        assert resp.json["degraded"] is True
        # 无资料时给出可追溯说明
        from services import enterprise_runtime

        empty = enterprise_runtime._fallback_draft([])
        assert "没有可验证资料" in empty

    def test_fail_records_error_and_preserves_draft(self):
        run = self._run()
        internal = _internal_client()
        body, headers = _signed("POST", "/internal/workflow/enterprise/fail", {"run_id": run["id"], "tenant_id": "tn1", "error": "approval_timeout", "detail": "超时", "draft": "草稿保留"})
        resp = internal.post("/internal/workflow/enterprise/fail", data=body, headers=headers)
        assert resp.status_code == 200
        out = resp.json["run"]
        assert out["status"] == "failed" and out["input"]["draft"] == "草稿保留" and out["input"]["error"] == "approval_timeout"


class TestSqlWorkflowStoreMigration:
    def test_migration_columns_and_roundtrip(self, tmp_path):
        db = tmp_path / "legacy.db"
        # 模拟阶段 3 旧表（无阶段 4 列）
        from services.db.connection import connection_scope

        with connection_scope(str(db)) as conn:
            conn.executescript(
                """
                CREATE TABLE enterprise_workflow_runs (
                    id TEXT PRIMARY KEY, template_id TEXT NOT NULL, template_name TEXT NOT NULL, name TEXT NOT NULL,
                    input TEXT NOT NULL DEFAULT '{}', created_by TEXT NOT NULL, status TEXT NOT NULL, current_step TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0, steps TEXT NOT NULL DEFAULT '[]', approval TEXT,
                    events TEXT NOT NULL DEFAULT '[]', created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL
                );
                """
            )
        store = SqlWorkflowStore(db_path=str(db))
        run = store.create_run("knowledge_qa", "r", {"topic": "t"}, "u1", tenant_id="tn", workspace_id="ws", engine="temporal")
        assert run["engine"] == "temporal" and run["workflow_id"] == f"enterprise-{run['id']}" and run["tenant_id"] == "tn" and run["workspace_id"] == "ws"
        updated = store.update_execution(run["id"], status="pending_review", current_step="human_review", pending_approval_round=1, revision_round=2, last_request_id="rq")
        assert updated["pending_approval_round"] == 1 and updated["revision_round"] == 2 and updated["last_request_id"] == "rq"
        loaded = store.get_run(run["id"], {"id": "system", "roles": ["admin"]})
        assert loaded["engine"] == "temporal" and loaded["pending_approval_round"] == 1 and loaded["workspace_id"] == "ws"


# ══════════════════════════ 发布侧：账号隔离 ══════════════════════════


class TestPublishAccountIsolation:
    def test_account_ref_is_deterministic_and_scope_sensitive(self):
        from services.publish_job_service import resolve_account_ref

        a1 = resolve_account_ref("tn1", "ws1", "alice", "csdn", "default")
        a2 = resolve_account_ref("tn1", "ws1", "alice", "csdn", "default")
        assert a1 == a2
        variants = {
            resolve_account_ref("tn2", "ws1", "alice", "csdn", "default"),
            resolve_account_ref("tn1", "ws2", "alice", "csdn", "default"),
            resolve_account_ref("tn1", "ws1", "bob", "csdn", "default"),
            resolve_account_ref("tn1", "ws1", "alice", "zhihu", "default"),
            resolve_account_ref("tn1", "ws1", "alice", "csdn", "work"),
        }
        assert a1 not in variants and len(variants) == 5

    def test_resolve_requires_bound_state_and_blocks_path_traversal(self, tmp_path):
        from services import publish_job_service as pjs

        base = tmp_path / "publish_accounts"
        (base / "default").mkdir(parents=True)
        (base / "default" / "csdn.json").write_text("{}", encoding="utf-8")
        # 即便存在遗留共享账号，未绑定当前作用域时默认拒绝（避免跨用户复用登录态）
        res = pjs.resolve_publish_account(platform="csdn", tenant_id="tn1", workspace_id="ws1", user_id="alice")
        assert res["ok"] is False and res["code"] == "account_not_bound"
        # 绑定当前作用域后放行
        path = pjs.isolated_state_path(res["account_ref"], "csdn")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        ok = pjs.resolve_publish_account(platform="csdn", tenant_id="tn1", workspace_id="ws1", user_id="alice")
        assert ok["ok"] is True and ok["isolated"] is True and ok["storage_state_path"] == str(path.resolve())
        # bob 用不了 alice 的账号
        bob = pjs.resolve_publish_account(platform="csdn", tenant_id="tn1", workspace_id="ws1", user_id="bob")
        assert bob["ok"] is False
        # 平台白名单
        assert pjs.resolve_publish_account(platform="evil", tenant_id="tn1", user_id="alice")["code"] == "unsupported_platform"
        # 路径不越出基目录（危险片段被清洗，始终落在基目录之下）
        tricky = pjs.isolated_state_path("../../etc", "csdn")
        assert base.resolve() in tricky.parents or tricky.parent == base.resolve()
        assert ".." not in tricky.parts

    def test_legacy_shared_fallback_only_when_explicitly_enabled(self, tmp_path, monkeypatch):
        from services import publish_job_service as pjs

        base = tmp_path / "publish_accounts"
        (base / "default").mkdir(parents=True)
        (base / "default" / "zhihu.json").write_text("{}", encoding="utf-8")
        assert pjs.resolve_publish_account(platform="zhihu", tenant_id="tn1", user_id="alice")["ok"] is False
        monkeypatch.setenv("PUBLISH_ACCOUNT_LEGACY_SHARED", "true")
        res = pjs.resolve_publish_account(platform="zhihu", tenant_id="tn1", user_id="alice")
        assert res["ok"] is True and res["isolated"] is False and res["legacy_shared"] is True

    def test_publish_account_service_scoped_bind_remove_and_status(self, tmp_path):
        from services import publish_job_service as pjs
        from services.publish_account_service import PublishAccountService

        svc = PublishAccountService(base_dir=str(tmp_path / "accounts"))
        ref = pjs.resolve_account_ref("tn1", "ws1", "alice", "csdn", "default")
        path = pjs.isolated_state_path(ref, "csdn")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        status = svc.get_status("csdn", "default", account_ref=ref)
        assert status["bound"] is True and status["isolated"] is True and status["account_ref"] == ref
        assert svc.get_state_path("csdn", account_ref=ref) == str(path)
        assert svc.remove("csdn", account_ref=ref) is True
        assert svc.get_status("csdn", "default", account_ref=ref)["bound"] is False


# ══════════════════════════ 发布侧：显式确认 / 幂等 / 回执对账 ══════════════════════════


def _bind_account_for(user_id: str = "alice", tenant_id: str = "default", workspace_id: str = "", platform: str = "csdn", account_id: str = "default") -> str:
    from services import publish_job_service as pjs

    ref = pjs.resolve_account_ref(tenant_id, workspace_id, user_id, platform, account_id)
    path = pjs.isolated_state_path(ref, platform)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    return ref


class _RecordingExecutor:
    def __init__(self, results: List[Dict[str, Any]]):
        self.results = list(results)
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(payload)
        if not self.results:
            return {"success": False, "error": "no scripted result", "code": "publish_failed"}
        return self.results.pop(0)


class TestPublishConfirmationAndRoutes:
    def test_create_job_requires_bound_account_and_returns_pending_confirmation(self, fake_ts):
        from routes.publish_routes import publish_bp

        client = _app_with(publish_bp)
        headers = _auth_headers("alice", tenant_id="tn1")
        # 未绑定账号 → 400（不会创建作业/不会发布）
        refused = client.post("/api/publish", json={"platform": "csdn", "title": "T", "content": "body"}, headers=headers)
        assert refused.status_code == 400 and refused.json["code"] == "account_not_bound"
        _bind_account_for("alice", tenant_id="tn1")
        _bind_account_for("bob", tenant_id="tn1")
        created = client.post("/api/publish", json={"platform": "csdn", "title": "T", "content": "body"}, headers=headers)
        assert created.status_code == 202
        body = created.json
        assert body["pending_confirmation"] is True and body["confirmation_required"] is True and body["success"] is False
        job = body["job"]
        assert job["status"] == "awaiting_confirmation" and job["pending_confirmation_round"] == 1 and job["engine"] == "temporal"
        assert job["tenant_id"] == "tn1" and job["owner_id"] == "alice"
        assert len(fake_ts.publish_started) == 1
        # 作业里不保存 Cookie 等凭据字段
        assert "cookies" not in json.dumps(job)
        # 未确认 → 执行被拒（即使直接调用内部 execute）
        from services import publish_job_service as pjs

        executed = pjs.execute_publish({"job_id": job["job_id"], "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job['job_id']}:attempt:1", "confirmation_request_id": ""})
        assert executed["success"] is False and executed["code"] == "confirmation_required"

    def test_confirm_requires_permission_and_signals_then_executes_once(self, fake_ts):
        from routes.publish_routes import publish_bp
        from services import publish_job_service as pjs
        from services.workspace_service import WorkspaceService

        ws = WorkspaceService()
        space = ws.create_workspace("tn1", "内容部", created_by="alice")
        ws.upsert_member("tn1", space["id"], "alice", "creator")
        ws.upsert_member("tn1", space["id"], "approver1", "approver")
        ws.upsert_member("tn1", space["id"], "carol", "member")
        client = _app_with(publish_bp)
        alice = _auth_headers("alice", tenant_id="tn1", workspace_id=space["id"])
        approver = _auth_headers("approver1", tenant_id="tn1", workspace_id=space["id"])
        carol = _auth_headers("carol", tenant_id="tn1", workspace_id=space["id"])
        _bind_account_for("alice", tenant_id="tn1", workspace_id=space["id"])
        created = client.post("/api/publish", json={"platform": "csdn", "title": "发布标题", "content": "# 正文"}, headers=alice)
        assert created.status_code == 202
        job_id = created.json["job_id"]
        # member 无 publish:confirm → 403；非成员看不到作业 → 404
        assert client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve"}, headers=carol).status_code == 403
        outsider = _auth_headers("outsider", tenant_id="tn1")
        assert client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve"}, headers=outsider).status_code == 404
        # approver 确认（creator 无 publish:confirm → 403）
        assert client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve"}, headers=alice).status_code == 403
        confirmed = client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve", "request_id": "req-1", "comment": "ok"}, headers=approver)
        assert confirmed.status_code == 202 and confirmed.json["delivered"] is True and confirmed.json["job"]["status"] == "publishing"
        assert fake_ts.publish_signals[0]["workflow_id"] == f"publish-{job_id}"
        assert fake_ts.publish_signals[0]["request_id"] == "req-1" and fake_ts.publish_signals[0]["action"] == "approve"
        # 重复确认（同 request_id）→ 200 幂等，不再投递 Signal
        dup = client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve", "request_id": "req-1"}, headers=approver)
        assert dup.status_code == 200 and dup.json["duplicate"] is True and len(fake_ts.publish_signals) == 1
        # 执行（TS Workflow 的回调）：使用已确认的 request_id
        execu = _RecordingExecutor([{"success": True, "url": "https://blog.csdn.net/u/article/1", "message": "ok"}])
        pjs.register_publish_executor(lambda: execu)
        result = pjs.execute_publish({"job_id": job_id, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job_id}:attempt:1", "confirmation_request_id": "req-1", "account_ref": fake_ts.publish_started[0].get("account_ref") or ""})
        assert result["success"] is True and result["url"] == "https://blog.csdn.net/u/article/1"
        assert len(execu.calls) == 1
        # 登录态路径来自服务端隔离解析（alice 的作用域），executor 不接触调用方路径
        assert execu.calls[0]["storage_state_path"].endswith("csdn.json")
        assert "alice" in execu.calls[0]["storage_state_path"] or "t_tn1__w_" in execu.calls[0]["storage_state_path"]
        # 幂等：同幂等键再次执行 → 复用回执，不重复发布
        again = pjs.execute_publish({"job_id": job_id, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job_id}:attempt:1", "confirmation_request_id": "req-1"})
        assert again["success"] is True and again["already_published"] is True and len(execu.calls) == 1
        # 尝试记录与已发布文章记录
        attempts = pjs.PublishJobService().list_attempts(job_id)
        assert len(attempts) == 1 and attempts[0]["status"] == "published"
        from services.published_article_service import PublishedArticleService

        articles = PublishedArticleService().list_by_source_ids([job_id]).get(job_id) or []
        assert any(a["url"] == "https://blog.csdn.net/u/article/1" for a in articles)
        journal = pjs.record_outcome({"job_id": job_id, "tenant_id": "tn1", "status": "published", "url": "https://blog.csdn.net/u/article/1", "attempts": 1})
        assert journal["recorded"] is True and journal["status"] == "published"

    def test_reject_and_cross_tenant_confirm(self, fake_ts):
        from routes.publish_routes import publish_bp
        from services.workspace_service import WorkspaceService

        ws = WorkspaceService()
        space = ws.create_workspace("tn1", "内容部", created_by="alice")
        ws.upsert_member("tn1", space["id"], "alice", "admin")
        client = _app_with(publish_bp)
        alice = _auth_headers("alice", tenant_id="tn1", workspace_id=space["id"])
        _bind_account_for("alice", tenant_id="tn1", workspace_id=space["id"])
        job_id = client.post("/api/publish", json={"platform": "csdn", "title": "T", "content": "c"}, headers=alice).json["job_id"]
        other = _auth_headers("eve", tenant_id="tn2", workspace_id=space["id"])
        assert client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "approve"}, headers=other).status_code == 404
        rejected = client.post(f"/api/publish/jobs/{job_id}/confirm", json={"action": "reject", "comment": "内容不合适"}, headers=alice)
        assert rejected.status_code == 202 and rejected.json["job"]["status"] == "rejected"
        assert fake_ts.publish_signals[0]["action"] == "reject"
        # 已拒绝 → 执行被拒（无有效确认）
        from services import publish_job_service as pjs

        assert pjs.execute_publish({"job_id": job_id, "tenant_id": "tn1", "attempt": 2, "idempotency_key": f"{job_id}:attempt:2", "confirmation_request_id": "req-1"})["code"] == "confirmation_required"

    def test_cancel_and_job_queries(self, fake_ts):
        from routes.publish_routes import publish_bp

        client = _app_with(publish_bp)
        alice = _auth_headers("alice", tenant_id="tn1")
        bob = _auth_headers("bob", tenant_id="tn1")
        _bind_account_for("alice", tenant_id="tn1")
        job_id = client.post("/api/publish", json={"platform": "csdn", "title": "T", "content": "c"}, headers=alice).json["job_id"]
        # bob 看不到 alice 的作业
        assert client.get(f"/api/publish/jobs/{job_id}", headers=bob).status_code == 404
        assert client.post(f"/api/publish/jobs/{job_id}/cancel", headers=bob).status_code == 404
        listed = client.get("/api/publish/jobs", headers=alice).json
        assert [j["job_id"] for j in listed["jobs"]] == [job_id]
        cancelled = client.post(f"/api/publish/jobs/{job_id}/cancel", headers=alice)
        assert cancelled.status_code == 200 and cancelled.json["job"]["status"] == "cancelled"
        assert fake_ts.publish_cancels == [f"publish-{job_id}"]
        assert client.post(f"/api/publish/jobs/{job_id}/cancel", headers=alice).status_code == 400
        detail = client.get(f"/api/publish/jobs/{job_id}", headers=alice).json
        assert detail["success"] is True and detail["attempts"] == []
        assert [e["type"] for e in detail["job"]["events"]][-1] == "cancelled"


class TestPublishReconcileAndIdempotency:
    def _job(self, **kwargs):
        from services import publish_job_service as pjs

        _bind_account_for("alice", tenant_id="tn1")
        service = pjs.PublishJobService()
        job = service.create_job(platform="csdn", title="T", content="body", tenant_id="tn1", owner_id="alice", **kwargs)
        job = service.update_job(job["job_id"], status="awaiting_confirmation", pending_confirmation_round=1)
        inserted, _ = service.record_confirmation(job["job_id"], round_no=1, request_id="req-1", action="approve", actor="approver1")
        assert inserted
        return service, job

    def test_uncertain_result_reconciles_remote_before_retry(self, monkeypatch):
        from services import publish_job_service as pjs

        service, job = self._job()
        jid = job["job_id"]
        monkeypatch.setenv("PUBLISH_MAX_ATTEMPTS", "3")

        # attempt 1：超时（结果未知）
        executor = _RecordingExecutor([{"success": False, "uncertain": True, "error": "publish timeout", "code": "timeout"}])
        pjs.register_publish_executor(lambda: executor)
        r1 = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        assert r1["success"] is False and r1["uncertain"] is True
        assert service.get_attempt(jid, 1)["status"] == "uncertain"
        # 同一次尝试再次 execute（结果未知）：拒绝重复执行（防重复发布）
        r1b = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        assert r1b["uncertain"] is True and r1b["code"] == "attempt_uncertain" and len(executor.calls) == 1

        # 远端 probe：unknown → 转人工（不自动重试）
        pjs.register_receipt_probe(lambda payload: {"status": "unknown"})
        rec = pjs.reconcile_publish({"job_id": jid, "tenant_id": "tn1", "idempotency_key": f"{jid}:attempt:1"})
        assert rec["status"] == "unknown"
        # 远端 probe：not_published → 允许下一尝试（调用方以新 attempt 编号重试）
        pjs.register_receipt_probe(lambda payload: {"status": "not_published", "detail": "未检索到文章"})
        rec = pjs.reconcile_publish({"job_id": jid, "tenant_id": "tn1", "idempotency_key": f"{jid}:attempt:1"})
        assert rec["status"] == "not_published"
        assert service.get_attempt(jid, 1)["status"] == "reconciled_not_published"
        executor.results.append({"success": True, "url": "https://blog.csdn.net/a/2"})
        r2 = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 2, "idempotency_key": f"{jid}:attempt:2", "confirmation_request_id": "req-1"})
        assert r2["success"] is True and r2["url"] == "https://blog.csdn.net/a/2" and len(executor.calls) == 2

    def test_uncertain_result_reconciles_remote_published_completes_without_retry(self):
        from services import publish_job_service as pjs

        service, job = self._job()
        jid = job["job_id"]
        executor = _RecordingExecutor([{"success": False, "uncertain": True, "error": "network aborted", "code": "result_unknown"}])
        pjs.register_publish_executor(lambda: executor)
        pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        pjs.register_receipt_probe(lambda payload: {"status": "published", "url": "https://blog.csdn.net/a/9", "remote_id": "r9", "detail": "远端已存在"})
        rec = pjs.reconcile_publish({"job_id": jid, "tenant_id": "tn1", "idempotency_key": f"{jid}:attempt:1"})
        assert rec["status"] == "published" and rec["url"] == "https://blog.csdn.net/a/9"
        assert service.get_attempt(jid, 1)["status"] == "reconciled_published"
        # 已核对发布后再次执行同尝试 → 幂等复用（不再调用执行器）
        again = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        assert again["success"] is True and again["already_published"] is True and len(executor.calls) == 1

    def test_reconcile_hits_published_articles_ledger(self):
        from services import publish_job_service as pjs
        from services.published_article_service import PublishedArticleService

        service, job = self._job()
        jid = job["job_id"]
        executor = _RecordingExecutor([{"success": True, "url": "https://blog.csdn.net/a/7"}])
        pjs.register_publish_executor(lambda: executor)
        pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        # 人为把尝试状态设为 uncertain（模拟回执丢失），账本里已有已发布文章命中 → published
        with pjs._scope() as conn:
            conn.execute("UPDATE publish_attempts SET status = 'uncertain' WHERE job_id = ? AND attempt = 1", (jid,))
        rec = pjs.reconcile_publish({"job_id": jid, "tenant_id": "tn1", "idempotency_key": f"{jid}:attempt:1"})
        assert rec["status"] == "published" and rec["url"] == "https://blog.csdn.net/a/7"

    def test_attempt_number_conflict_is_rejected(self):
        from services import publish_job_service as pjs

        service, job = self._job()
        jid = job["job_id"]
        executor = _RecordingExecutor([{"success": False, "error": "content invalid", "code": "invalid_content"}])
        pjs.register_publish_executor(lambda: executor)
        r1 = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1", "confirmation_request_id": "req-1"})
        assert r1["success"] is False and r1["code"] == "invalid_content"
        # 同尝试号不同幂等键 → 拒绝
        conflict = pjs.execute_publish({"job_id": jid, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{jid}:attempt:1-other", "confirmation_request_id": "req-1"})
        assert conflict["code"] == "attempt_conflict" and len(executor.calls) == 1

    def test_python_engine_fallback_orchestrates_retry_and_manual(self, monkeypatch):
        """PUBLISH_WORKFLOW_ENGINE=python：本地编排（确认后线程执行）——结果未知→对账 not_published→重试成功。"""
        from services import publish_job_service as pjs

        service, job = self._job()
        jid = job["job_id"]
        executor = _RecordingExecutor([
            {"success": False, "uncertain": True, "error": "timeout", "code": "timeout"},
            {"success": True, "url": "https://blog.csdn.net/a/retry"},
        ])
        pjs.register_publish_executor(lambda: executor)
        pjs.register_receipt_probe(lambda payload: {"status": "not_published"})
        monkeypatch.setenv("PUBLISH_MAX_ATTEMPTS", "2")
        pjs._run_python_job(jid, "req-1", job.get("account_ref") or "")
        final = service.get_job(jid)
        assert final["status"] == "published" and final["url"] == "https://blog.csdn.net/a/retry" and final["attempts"] == 2
        assert len(executor.calls) == 2
        assert executor.calls[1]["idempotency_key"] == f"{jid}:attempt:2"
        assert [a["status"] for a in service.list_attempts(jid)] == ["reconciled_not_published", "published"]

        # 结果未知 + 远端 unknown → manual_review（转人工），不重试
        service2, job2 = self._job()
        jid2 = job2["job_id"]
        executor2 = _RecordingExecutor([{"success": False, "uncertain": True, "code": "result_unknown", "error": "aborted"}])
        pjs.register_publish_executor(lambda: executor2)
        pjs.register_receipt_probe(lambda payload: {"status": "unknown", "detail": "无法确认"})
        pjs._run_python_job(jid2, "req-1", job2.get("account_ref") or "")
        final2 = service2.get_job(jid2)
        assert final2["status"] == "manual_review" and len(executor2.calls) == 1

    def test_outcome_does_not_overwrite_published_with_failure(self):
        from services import publish_job_service as pjs

        service, job = self._job()
        jid = job["job_id"]
        assert pjs.record_outcome({"job_id": jid, "tenant_id": "tn1", "status": "published", "url": "https://x/1", "attempts": 1})["status"] == "published"
        ignored = pjs.record_outcome({"job_id": jid, "tenant_id": "tn1", "status": "failed", "error": "late", "attempts": 1})
        assert ignored.get("ignored") is True
        assert service.get_job(jid)["status"] == "published"
        assert pjs.record_outcome({"job_id": jid, "tenant_id": "evil", "status": "failed"})["recorded"] is False


class TestPublishModelGuard:
    def test_modelguard_session_isolated_and_enforce_deny_blocks_publish(self, tmp_path, fake_ts):
        from integrations.modelguard import ModelGuardConfig, ModelGuardPlugin, set_modelguard_plugin
        from services import publish_job_service as pjs
        from routes.publish_routes import publish_bp

        calls: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content or b"{}")
            calls.append({"path": request.url.path, "body": body})
            if request.url.path == "/api/tool-gate/check":
                return httpx.Response(200, json={"decision_id": "td_deny", "decision": "deny", "allowed": False, "reason": "policy: browser_publish requires approval"})
            return httpx.Response(200, json={"ok": True})

        plugin = ModelGuardPlugin(
            ModelGuardConfig(enabled=True, base_url="http://mg.local", tool_gate_mode="enforce", fail_open=True),
            transport=httpx.MockTransport(handler),
        )
        set_modelguard_plugin(plugin)
        client = _app_with(publish_bp)
        alice = _auth_headers("alice", tenant_id="tn1")
        _bind_account_for("alice", tenant_id="tn1")
        job_id = client.post("/api/publish", json={"platform": "csdn", "title": "T", "content": "c"}, headers=alice).json["job_id"]
        service = pjs.PublishJobService()
        service.record_confirmation(job_id, round_no=1, request_id="req-1", action="approve", actor="approver1")
        # 清空已写入账本的确认（验证只依赖显式确认记录，不依赖其它状态）
        executor = _RecordingExecutor([{"success": True, "url": "https://x"}])
        pjs.register_publish_executor(lambda: executor)
        result = pjs.execute_publish({"job_id": job_id, "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job_id}:attempt:1", "confirmation_request_id": "req-1"})
        assert result["success"] is False and result["code"] == "modelguard_denied"
        assert len(executor.calls) == 0  # enforce deny：不执行浏览器发布
        checks = [c for c in calls if c["path"] == "/api/tool-gate/check"]
        assert checks and checks[0]["body"]["tool"] == "browser_publish"
        session = checks[0]["body"]["session_id"]
        job = service.get_job(job_id)
        assert session.startswith("vb_pub_") and session == pjs.publish_session_id("tn1", "", "alice", job["account_ref"])
        # 不同用户/账号的会话不同
        assert pjs.publish_session_id("tn1", "", "bob", job["account_ref"]) != session

    def test_modelguard_records_after_tool_call_on_success(self):
        from integrations.modelguard import ModelGuardConfig, ModelGuardPlugin, set_modelguard_plugin
        from services import publish_job_service as pjs

        calls: List[Dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append({"path": request.url.path, "body": json.loads(request.content or b"{}")})
            if request.url.path == "/api/tool-gate/check":
                return httpx.Response(200, json={"decision_id": "td_allow", "decision": "allow", "allowed": True})
            return httpx.Response(200, json={"ok": True})

        plugin = ModelGuardPlugin(
            ModelGuardConfig(enabled=True, base_url="http://mg.local", tool_gate_mode="enforce", fail_open=True),
            transport=httpx.MockTransport(handler),
        )
        set_modelguard_plugin(plugin)
        _bind_account_for("alice", tenant_id="tn1")
        service = pjs.PublishJobService()
        job = service.create_job(platform="csdn", title="T", content="c", tenant_id="tn1", owner_id="alice")
        service.record_confirmation(job["job_id"], round_no=1, request_id="req-1", action="approve", actor="approver1")
        executor = _RecordingExecutor([{"success": True, "url": "https://x/1"}])
        pjs.register_publish_executor(lambda: executor)
        result = pjs.execute_publish({"job_id": job["job_id"], "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job['job_id']}:attempt:1", "confirmation_request_id": "req-1"})
        assert result["success"] is True
        paths = [c["path"] for c in calls]
        assert "/api/tool-gate/check" in paths and "/api/tool-gate/executions" in paths
        execution = [c for c in calls if c["path"] == "/api/tool-gate/executions"][0]["body"]
        assert execution["tool"] == "browser_publish" and execution["status"] == "succeeded"
        assert result["receipt"]["modelguard"]["decision_id"] == "td_allow"


class TestPhase4InternalApi:
    def test_internal_publish_and_enterprise_endpoints_reject_unsigned(self):
        internal = _internal_client()
        for path in (
            "/internal/workflow/enterprise/retrieve", "/internal/workflow/enterprise/draft",
            "/internal/workflow/enterprise/awaiting", "/internal/workflow/enterprise/decision",
            "/internal/workflow/publish/account/resolve", "/internal/workflow/publish/confirm",
            "/internal/workflow/publish/execute", "/internal/workflow/publish/reconcile",
            "/internal/workflow/publish/outcome",
        ):
            assert internal.post(path, json={"run_id": "x", "job_id": "y"}).status_code == 401, path

    def test_internal_publish_flow_end_to_end(self, monkeypatch):
        from services import publish_job_service as pjs

        internal = _internal_client()
        ref = _bind_account_for("alice", tenant_id="tn1")
        # 账号解析
        body, headers = _signed("POST", "/internal/workflow/publish/account/resolve", {"platform": "csdn", "tenant_id": "tn1", "user_id": "alice", "job_id": "j1"})
        resolved = internal.post("/internal/workflow/publish/account/resolve", data=body, headers=headers).json
        assert resolved["ok"] is True and resolved["account_ref"] == ref
        service = pjs.PublishJobService()
        job = service.create_job(platform="csdn", title="标题", content="正文", tenant_id="tn1", owner_id="alice")
        job = service.update_job(job["job_id"], status="awaiting_confirmation", pending_confirmation_round=1)
        # 确认
        body, headers = _signed("POST", "/internal/workflow/publish/confirm", {"job_id": job["job_id"], "tenant_id": "tn1", "round": 1, "request_id": "r1", "action": "approve", "actor": "approver1"})
        confirmed = internal.post("/internal/workflow/publish/confirm", data=body, headers=headers)
        assert confirmed.status_code == 202 and confirmed.json["recorded"] is True and confirmed.json["job_status"] == "publishing"
        # 执行（成功）
        executor = _RecordingExecutor([{"success": False, "uncertain": True, "error": "timeout", "code": "timeout"}])
        pjs.register_publish_executor(lambda: executor)
        body, headers = _signed("POST", "/internal/workflow/publish/execute", {"job_id": job["job_id"], "tenant_id": "tn1", "attempt": 1, "idempotency_key": f"{job['job_id']}:attempt:1", "confirmation_request_id": "r1", "account_ref": ref, "platform": "csdn", "title": "标题", "content": "正文"})
        executed = internal.post("/internal/workflow/publish/execute", data=body, headers=headers).json
        assert executed["uncertain"] is True and executed["code"] == "timeout"
        # 对账（远端确认已发布）
        pjs.register_receipt_probe(lambda payload: {"status": "published", "url": "https://blog.csdn.net/x/1"})
        body, headers = _signed("POST", "/internal/workflow/publish/reconcile", {"job_id": job["job_id"], "tenant_id": "tn1", "idempotency_key": f"{job['job_id']}:attempt:1"})
        rec = internal.post("/internal/workflow/publish/reconcile", data=body, headers=headers).json
        assert rec["status"] == "published" and rec["url"] == "https://blog.csdn.net/x/1"
        # 终态回写
        body, headers = _signed("POST", "/internal/workflow/publish/outcome", {"job_id": job["job_id"], "tenant_id": "tn1", "status": "published", "url": "https://blog.csdn.net/x/1", "attempts": 1})
        out = internal.post("/internal/workflow/publish/outcome", data=body, headers=headers).json
        assert out["recorded"] is True and out["status"] == "published"
        assert service.get_job(job["job_id"])["status"] == "published"


# ══════════════════════════ 权限模型 ══════════════════════════


class TestPublishPermissions:
    def test_role_permissions_include_publish(self):
        from services.workspace_service import ROLE_PERMISSIONS

        assert "publish:write" in ROLE_PERMISSIONS["admin"] and "publish:confirm" in ROLE_PERMISSIONS["admin"]
        assert "publish:write" in ROLE_PERMISSIONS["creator"] and "publish:confirm" not in ROLE_PERMISSIONS["creator"]
        assert "publish:confirm" in ROLE_PERMISSIONS["approver"] and "publish:write" not in ROLE_PERMISSIONS["approver"]
        assert "publish:write" not in ROLE_PERMISSIONS["member"] and "publish:confirm" not in ROLE_PERMISSIONS["member"]
