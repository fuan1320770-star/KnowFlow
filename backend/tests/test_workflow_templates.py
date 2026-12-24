"""按模板执行的工作流：提示词 / 步骤 / 质量检查 / 修订回退 / python 引擎图结构。"""
from __future__ import annotations

import pytest


@pytest.fixture
def store(monkeypatch):
    from services import enterprise_workflow as ew

    monkeypatch.setattr(ew, "workflow_store", ew.EnterpriseWorkflowStore())
    monkeypatch.setattr("services.enterprise_runtime._notify_review", lambda run: None)
    return ew.workflow_store


class _FakeLLM:
    def __init__(self):
        self.prompts: list[str] = []
        self.caller: list[str] = []
        self.reply: str | None = None

    def chat(self, messages, caller: str = "", **kwargs):
        self.prompts.append(messages[0]["content"])
        self.caller.append(caller)
        return self.reply


def test_template_list_exposes_display_metadata_and_plans(store):
    from services import enterprise_workflow as ew

    summaries = ew.list_template_summaries()
    assert [item["id"] for item in summaries] == ["knowledge_qa", "solution_proposal", "document_review"]
    by_id = {item["id"]: item for item in summaries}
    assert by_id["knowledge_qa"]["display_name"] == "知识问答"
    assert by_id["solution_proposal"]["generation_step"] == "draft" and "quality_check" in by_id["solution_proposal"]["steps"]
    assert by_id["document_review"]["generation_step"] == "analyze" and "quality_check" in by_id["document_review"]["steps"]
    assert by_id["knowledge_qa"]["steps"] == ["intake", "retrieve", "answer", "human_review"]
    # 对外摘要不包含完整提示词正文
    assert all("prompt" not in item for item in summaries)
    # 模板定义本身带提示词与必需章节
    for template in ew.TEMPLATES:
        assert template["prompt"].strip() and template["required_sections"]
    assert "## 结论" in ew.get_template("knowledge_qa")["prompt"]
    assert "## 方案设计" in ew.get_template("solution_proposal")["prompt"]
    assert "## 关键发现" in ew.get_template("document_review")["prompt"]


def test_each_template_uses_its_own_prompt_in_draft_for_run(store, monkeypatch):
    import services.llm_service as llm_mod
    from services import enterprise_runtime as rt

    fake = _FakeLLM()
    fake.reply = "## 结论\n答案 [d1:c1]"
    monkeypatch.setattr(llm_mod, "get_llm_service", lambda: fake)
    evidence = [{"document_id": "d1", "chunk_id": "c1", "title": "报销规范", "content": "差旅报销需在 7 日内提交"}]
    markers = {"knowledge_qa": "负责回答员工或客户", "solution_proposal": "## 方案设计", "document_review": "文档审查员"}
    for template_id, marker in markers.items():
        fake.prompts.clear()
        run = store.create_run(template_id, "t", {"topic": "差旅报销", "department": "finance"}, "u1", engine="temporal")
        out = rt.draft_for_run(run["id"], tenant_id="default", topic="差旅报销", round_no=0, citations=evidence)
        assert out["source"] == "llm" and out["template_id"] == template_id and out["generation_step"] == {"knowledge_qa": "answer", "solution_proposal": "draft", "document_review": "analyze"}[template_id] and marker in fake.prompts[0]
        prompt = fake.prompts[0]
        assert "差旅报销" in prompt and "差旅报销需在 7 日内提交" in prompt and "[document_id:chunk_id]" in prompt
        assert fake.caller[0] == "enterprise_workflow"


def test_draft_without_llm_builds_template_required_sections(store, monkeypatch):
    import services.llm_service as llm_mod
    from services import enterprise_runtime as rt

    monkeypatch.setattr(llm_mod, "get_llm_service", lambda: None)
    evidence = [{"document_id": "d1", "chunk_id": "c1", "title": "T", "content": "内容"}]
    run = store.create_run("document_review", "t", {"topic": "审查合同"}, "u1", engine="temporal")
    out = rt.draft_for_run(run["id"], tenant_id="default", topic="审查合同", round_no=0, citations=evidence)
    assert out["source"] == "fallback" and out["degraded"] is True
    for section in ("## 审查范围", "## 关键发现", "## 风险", "## 修改建议"):
        assert section in out["draft"]
    assert "[d1:c1]" in out["draft"]


def test_quality_check_applies_only_to_templates_with_quality_step(store):
    from services import enterprise_runtime as rt

    evidence = [{"document_id": "d1", "chunk_id": "c1", "title": "T", "content": "内容"}]
    # 知识问答模板没有 quality_check 步骤 → skipped，不写 quality_check
    qa = store.create_run("knowledge_qa", "qa", {"topic": "报销"}, "u1", engine="temporal")
    skipped = rt.quality_check_for_run(qa["id"], tenant_id="default", draft="## 结论\n可以报销 [d1:c1]", citations=evidence)
    assert skipped["skipped"] is True and skipped["status"] == "skipped"
    assert "quality_check" not in (store.get_run(qa["id"], {"id": "system", "roles": ["admin"]})["input"] or {})
    # 方案模板 → 缺章节与引用被标记 needs_revision，并在步骤中完成 quality_check
    proposal = store.create_run("solution_proposal", "p", {"topic": "CRM"}, "u1", engine="temporal")
    result = rt.quality_check_for_run(proposal["id"], tenant_id="default", draft="只有一句没有结构的草稿", citations=evidence)
    assert result["status"] == "needs_revision" and result["issue_count"] == 3
    assert {check["name"] for check in result["checks"]} == {"required_sections", "citations", "length"}
    run = store.get_run(proposal["id"], {"id": "system", "roles": ["admin"]})
    assert run["input"]["quality_check"]["status"] == "needs_revision" and run["current_step"] == "quality_check"
    step_status = {step["name"]: step["status"] for step in run["steps"]}
    assert step_status["retrieve"] == "completed" and step_status["quality_check"] == "completed" and step_status["human_review"] == "pending"
    # 完整草稿通过检查
    from services import enterprise_workflow as ew

    good = "## 背景与需求\n客户需要 CRM [d1:c1]\n## 方案设计\n方案内容 [d1:c1]\n## 实施计划\n两周上线 [d1:c1]\n## 风险与应对\n迁移风险 [d1:c1]\n## 参考依据\n资料 [d1:c1]"
    passed = rt.evaluate_quality(ew.get_template("solution_proposal"), good, evidence)
    assert passed["status"] == "passed" and passed["issues"] == []


def test_revise_returns_to_template_generation_step_and_next_draft_sees_feedback_and_quality_issues(store, monkeypatch):
    import services.llm_service as llm_mod
    from services import enterprise_runtime as rt
    from services import enterprise_workflow as ew

    fake = _FakeLLM()
    fake.reply = "## 结论\n初稿 [d1:c1]"
    monkeypatch.setattr(llm_mod, "get_llm_service", lambda: fake)
    evidence = [{"document_id": "d1", "chunk_id": "c1", "title": "T", "content": "内容"}]
    run = store.create_run("document_review", "r", {"topic": "审查合同"}, "u1", engine="temporal")
    rt.draft_for_run(run["id"], tenant_id="default", topic="审查合同", round_no=0, citations=evidence)
    rt.quality_check_for_run(run["id"], tenant_id="default", draft=fake.reply, citations=evidence, round_no=1)
    rt.record_awaiting(run["id"], tenant_id="default", round_no=1, revision_round=0, draft=fake.reply, citations=evidence)
    pending = store.get_run(run["id"], {"id": "system", "roles": ["admin"]})
    assert pending["status"] == "pending_review" and pending["input"]["quality_check"]["status"] == "needs_revision"
    # 返工（python 内存状态机）→ 回到 analyze 步骤而非硬编码 draft
    revised = store.approve(run["id"], "revise", "请补充审查范围", "mgr")
    assert revised["status"] == "running" and revised["current_step"] == "analyze"
    assert "quality_check" not in revised["input"] and revised["input"]["quality_issues"]
    step_status = {step["name"]: step["status"] for step in revised["steps"]}
    assert step_status["analyze"] == "running" and step_status["quality_check"] == "pending" and step_status["human_review"] == "pending"
    # internal apply_decision 路径同样回到模板生成步骤
    rt.record_awaiting(run["id"], tenant_id="default", round_no=2, revision_round=1, draft="二稿", citations=evidence)
    out = rt.apply_decision(run["id"], tenant_id="default", round_no=2, action="revise", comment="再改", request_id="rv-2")
    assert out["status"] == "revising" and out["run"]["current_step"] == "analyze"
    # 下一轮草稿提示词带上审核意见与上一轮质量检查问题，且新草稿清除旧质量检查记录
    fake.prompts.clear()
    fake.reply = "## 审查范围\n新稿 [d1:c1]"
    rt.draft_for_run(run["id"], tenant_id="default", topic="审查合同", round_no=2, feedback="再改", citations=evidence)
    prompt = fake.prompts[0]
    assert "审核修改意见" in prompt and "再改" in prompt and "上一轮质量检查发现的问题" in prompt
    latest = store.get_run(run["id"], {"id": "system", "roles": ["admin"]})
    assert "quality_check" not in latest["input"] and "quality_issues" not in latest["input"] and latest["input"]["draft"].startswith("## 审查范围")
    assert ew.get_template("document_review")["steps"] == ["intake", "retrieve", "analyze", "quality_check", "human_review"]


def test_python_engine_builds_graph_from_template_steps(store, monkeypatch):
    import services.llm_service as llm_mod
    from services import enterprise_workflow_executor as ex

    fake = _FakeLLM()
    fake.reply = "## 结论\n可以报销 [d1:c1]"
    monkeypatch.setattr(llm_mod, "get_llm_service", lambda: fake)
    monkeypatch.setattr(ex, "_load_authorized_knowledge", lambda state: [{"document_id": "d1", "chunk_id": "c1", "title": "T", "content": "内容"}])

    def graph_nodes(template_id):
        compiled = ex.build_workflow(template_id)
        graph = compiled.get_graph()
        return [node.id for node in graph.nodes.values() if node.id not in ("__start__", "__end__")]

    assert graph_nodes("knowledge_qa") == ["intake", "retrieve", "answer", "human_review"]
    assert graph_nodes("solution_proposal") == ["intake", "retrieve", "draft", "quality_check", "human_review"]
    assert graph_nodes("document_review") == ["intake", "retrieve", "analyze", "quality_check", "human_review"]
    assert graph_nodes("unknown") == ["intake", "retrieve", "draft", "human_review"]

    # 执行知识问答：提示词是问答模板，无 quality_check
    qa = store.create_run("knowledge_qa", "qa", {"topic": "差旅报销"}, "u1", engine="python")
    result = ex.execute_workflow(qa["id"])
    assert result["status"] == "pending_review" and "结论" in result["input"]["draft"] and "quality_check" not in result["input"]
    assert "负责回答员工或客户" in fake.prompts[0]
    assert {s["name"]: s["status"] for s in result["steps"]}["answer"] == "completed"

    # 执行方案提案：提示词是方案模板，质量检查结果写入 input
    fake.prompts.clear()
    fake.reply = "## 背景与需求\nx [d1:c1]\n## 方案设计\ny [d1:c1]\n## 实施计划\nz [d1:c1]\n## 风险与应对\nw [d1:c1]\n## 参考依据\nv [d1:c1] extra text"
    proposal = store.create_run("solution_proposal", "p", {"topic": "CRM 方案"}, "u1", engine="python")
    result = ex.execute_workflow(proposal["id"])
    assert "## 方案设计" in fake.prompts[0]
    assert result["input"]["quality_check"]["status"] == "passed"
    assert result["input"]["generation_step"] == "draft"


def test_internal_quality_check_endpoint(store):
    from routes.internal_workflow_routes import internal_workflow_bp
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(internal_workflow_bp)
    client = app.test_client()
    assert client.post("/internal/workflow/enterprise/quality-check", json={"run_id": "x"}).status_code == 401

    from services.workflow_engine.identity import SERVICE_TS, encode_body, sign_request

    run = store.create_run("solution_proposal", "p", {"topic": "方案"}, "u1", tenant_id="tn1", engine="temporal")
    body = encode_body({"run_id": run["id"], "tenant_id": "tn1", "draft": "## 背景与需求\n内容", "citations": [], "round": 1})
    headers = sign_request("POST", "/internal/workflow/enterprise/quality-check", body, service=SERVICE_TS)
    headers["Content-Type"] = "application/json"
    resp = client.post("/internal/workflow/enterprise/quality-check", data=body, headers=headers)
    assert resp.status_code == 200 and resp.json["status"] == "needs_revision"
    assert any(check["name"] == "required_sections" and check["passed"] is False for check in resp.json["checks"])
    # 跨租户拒绝
    body = encode_body({"run_id": run["id"], "tenant_id": "evil", "draft": "x"})
    headers = sign_request("POST", "/internal/workflow/enterprise/quality-check", body, service=SERVICE_TS)
    headers["Content-Type"] = "application/json"
    assert client.post("/internal/workflow/enterprise/quality-check", data=body, headers=headers).status_code == 403


def test_sql_store_revise_uses_template_generation_step(tmp_path):
    from services.enterprise_workflow import SqlWorkflowStore

    store = SqlWorkflowStore(db_path=str(tmp_path / "wf.db"))
    run = store.create_run("knowledge_qa", "qa", {"topic": "t"}, "u1", engine="python")
    store.update_execution(run["id"], status="pending_review", current_step="human_review", progress=80)
    revised = store.approve(run["id"], "revise", "再答一次", "mgr")
    assert revised["current_step"] == "answer" and revised["status"] == "running"
    assert {s["name"]: s["status"] for s in revised["steps"]}["answer"] == "running"
