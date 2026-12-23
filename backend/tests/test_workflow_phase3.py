"""
阶段 3 测试（灰度与正式开放 + 团队工作空间/飞书 SSO/运营入口），不依赖真实网络/Temporal。

覆盖：
- rollout：白名单租户/空间/用户 + 百分比稳定分桶、暂停回退、显式引擎优先、灰度决策持久化；
- ops：运营查询（过滤/分页/关键词）、失败诊断（各原因分类）、取消（旧引擎写终态）、受控重试（仅终态、需 admin、新 task_id、审计）、
  告警阈值评估、回滚核验；
- auth/SSO：state 签名与过期、飞书 OAuth 发起/回调（httpx MockTransport）、OIDC 回调（授权码换 id_token + claims 校验）、
  登录后置（令牌含 tenant/workspace claims、个人空间、角色）；
- 飞书组织同步：部门树→工作空间、成员角色、增量移除（离场/移出部门）、通讯录事件（离职/调岗/部门删除）、登录时部门匹配；
- workspace API：空间列表/创建/成员管理/审批待办/任务列表/用量/跨空间与跨租户隔离；
- 新任务携带 workspace_id（路由解析：成员可用、非成员 404、跨租户 403）。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List

import httpx
import pytest

from services.db.dialect import apply_ddl, get_dialect
from services.workflow_engine import compat
from services.workflow_engine.rollout import RolloutConfig, bucket_for_task, decide_rollout, describe_rollout
from services.workflow_engine.store import WORKFLOW_ENGINE_SCHEMA_SQL, WorkflowStore
from services.workspace_service import WorkspaceService

_TASK_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS task_queue (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, trigger_config TEXT NOT NULL DEFAULT '{}',
    generation_config TEXT NOT NULL DEFAULT '{}', publish_config TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued', priority INTEGER NOT NULL DEFAULT 5, queue_position INTEGER,
    progress INTEGER NOT NULL DEFAULT 0, current_stage TEXT DEFAULT '', stage_detail TEXT DEFAULT '',
    output_url TEXT, output_word_count INTEGER, output_image_count INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP, completed_at TIMESTAMP, tags TEXT DEFAULT '[]', user_id TEXT,
    kind TEXT DEFAULT 'blog', attempts INTEGER DEFAULT 0, worker_id TEXT, lease_expires_at TIMESTAMP,
    heartbeat_at TIMESTAMP, cancel_requested_at TIMESTAMP, idempotency_key TEXT, session_id TEXT,
    error TEXT, interrupt_worker TEXT, interrupt_expires_at TIMESTAMP, engine TEXT DEFAULT 'python',
    workspace_id TEXT
);
"""


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import services.db.connection as db_conn
    import services.workflow_engine.store as wf_store
    import services.workspace_service as ws_mod
    from services.db.connection import connection_scope

    db_file = tmp_path / "phase3.db"
    monkeypatch.setattr(db_conn, "default_sqlite_path", lambda: str(db_file))
    monkeypatch.setattr(wf_store, "default_workflow_db_path", lambda: str(db_file))
    monkeypatch.setattr(ws_mod, "_workspace_service", None)
    monkeypatch.setattr(ws_mod, "get_workspace_service", lambda: WorkspaceService())
    for name in ("WORKFLOW_ROLLOUT_ENABLED", "WORKFLOW_ROLLOUT_PAUSED", "WORKFLOW_ROLLOUT_TENANTS",
                 "WORKFLOW_ROLLOUT_WORKSPACES", "WORKFLOW_ROLLOUT_USERS", "WORKFLOW_ROLLOUT_PERCENT",
                 "WORKFLOW_ENGINE", "USER_ADMIN_IDS", "USER_TOKEN_SECRET", "USER_AUTH_REQUIRED",
                 "USER_OPS_ADMIN_ONLY", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_VERIFICATION_TOKEN",
                 "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_TOKEN_ENDPOINT", "SSO_STATE_SECRET",
                 "DB_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USER_TOKEN_SECRET", "phase3-test-secret")
    with connection_scope() as conn:
        apply_ddl(conn, WORKFLOW_ENGINE_SCHEMA_SQL, get_dialect())
        apply_ddl(conn, _TASK_QUEUE_DDL, get_dialect())
    yield db_file


def _insert_task(task_id: str, status: str = "running", engine: str = "temporal", user_id: str = "u1",
                 name: str = "博客任务") -> None:
    from services.db.connection import connection_scope

    with connection_scope() as conn:
        conn.execute(
            "INSERT INTO task_queue (id, name, status, engine, user_id, generation_config) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, name, status, engine, user_id, json.dumps({"topic": "t"})),
        )


def _register(task_id="t1", *, engine="temporal", status="running", tenant="tn", workspace="", owner="u1",
              round_no=0, task_status="running") -> WorkflowStore:
    store = WorkflowStore()
    store.create_or_get_map(task_id, workflow_id=f"blog-{task_id}", engine=engine, tenant_id=tenant,
                            workspace_id=workspace, owner_id=owner)
    store.update_map(task_id, status=status, pending_approval_round=round_no)
    _insert_task(task_id, status=task_status, engine=engine, user_id=owner)
    return store


def _app_with(blueprint):
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    return app.test_client()


# ══════════════════════════ rollout ══════════════════════════


class TestRollout:
    def test_disabled_uses_global_default(self, monkeypatch):
        monkeypatch.delenv("WORKFLOW_ENGINE", raising=False)
        assert decide_rollout("t1")["engine"] == "python"
        monkeypatch.setenv("WORKFLOW_ENGINE", "temporal")
        d = decide_rollout("t1")
        assert d["engine"] == "temporal" and d["reason"] == "global_default"

    def test_explicit_engine_ignores_rollout(self, monkeypatch):
        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PAUSED", "true")
        assert decide_rollout("t1", explicit_engine="temporal")["engine"] == "temporal"
        assert decide_rollout("t1", explicit_engine="temporal")["reason"] == "explicit"
        assert decide_rollout("t1", explicit_engine="python")["engine"] == "python"

    def test_whitelists_and_percent(self, monkeypatch):
        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_TENANTS", "tn1")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_WORKSPACES", "ws1")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_USERS", "u1")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PERCENT", "100")
        ok = decide_rollout("t1", tenant_id="tn1", workspace_id="ws1", user_id="u1")
        assert ok["engine"] == "temporal" and ok["reason"] == "rollout_matched" and "percent" in ok["matched"]
        assert decide_rollout("t1", tenant_id="tn2", workspace_id="ws1", user_id="u1")["reason"] == "tenant_not_in_rollout"
        assert decide_rollout("t1", tenant_id="tn1", workspace_id="ws2", user_id="u1")["reason"] == "workspace_not_in_rollout"
        assert decide_rollout("t1", tenant_id="tn1", workspace_id="ws1", user_id="u2")["reason"] == "user_not_in_rollout"

    def test_percent_bucket_is_stable(self, monkeypatch):
        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PERCENT", "50")
        results = {tid: decide_rollout(tid)["engine"] for tid in [f"task_{i}" for i in range(40)]}
        # 同一 task 重复判定一致；大概率为部分命中
        for tid, eng in results.items():
            assert decide_rollout(tid)["engine"] == eng
            assert (bucket_for_task(tid) < 50) == (eng == "temporal")
        assert any(v == "temporal" for v in results.values())

    def test_pause_falls_back_to_python(self, monkeypatch):
        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PERCENT", "100")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PAUSED", "true")
        d = decide_rollout("t1", tenant_id="tn1", workspace_id="ws1", user_id="u1")
        assert d["engine"] == "python" and d["reason"] == "rollout_paused"

    def test_rollout_config_from_env_and_decision_persisted(self, monkeypatch):
        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_TENANTS", "tn1, tn2")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PERCENT", "150")
        cfg = RolloutConfig.from_env()
        assert cfg.tenants == ["tn1", "tn2"] and cfg.percent == 100
        assert describe_rollout(cfg)["enabled"] is True

        from services.workflow_engine.handoff import prepare_task

        monkeypatch.setenv("WORKFLOW_ROLLOUT_TENANTS", "tn1")
        prepared = prepare_task("t9", {"topic": "x", "tenant_id": "tn1"}, user=None)
        assert prepared["engine"] == "temporal" and prepared["rollout"]["reason"] == "rollout_matched"
        decisions = WorkflowStore().list_rollout_decisions()
        assert decisions and decisions[0]["task_id"] == "t9" and decisions[0]["engine"] == "temporal"
        # 不在白名单 → python，不记录 rollout 判定
        prepared2 = prepare_task("t10", {"topic": "x", "tenant_id": "tn9"}, user=None)
        assert prepared2["engine"] == "python"


# ══════════════════════════ ops ══════════════════════════


class TestOps:
    def test_list_tasks_filters_pagination_and_keyword(self):
        from services.workflow_engine.ops import list_tasks

        _register("a1", status="completed", task_status="completed", tenant="tnA", workspace="ws1", owner="u1")
        _register("a2", status="running", tenant="tnA", workspace="ws1", owner="u2")
        _register("b1", status="failed", task_status="failed", tenant="tnB", workspace="ws2", owner="u3")
        WorkflowStore().try_insert_settlement("a1", "completed", "a1")

        page = list_tasks(tenant_id="tnA", workspace_id="ws1")
        assert page["total"] == 2 and {i["task_id"] for i in page["items"]} == {"a1", "a2"}
        a1 = next(i for i in page["items"] if i["task_id"] == "a1")
        assert a1["engine"] == "temporal" and a1["settlement"]["status"] == "completed"
        assert list_tasks(tenant_id="tnA", engine="python")["total"] == 0
        status_filtered = list_tasks(tenant_id="tnA", status="running")
        assert [i["task_id"] for i in status_filtered["items"]] == ["a2"]
        assert list_tasks(keyword="博客任务", page_size=1)["total"] == 3
        assert list_tasks(keyword="博客任务", page=1, page_size=2)["items"][0]["task_id"] in {"a1", "a2", "b1"}
        assert list_tasks(page=2, page_size=2)["page"] == 2

    def test_diagnose_causes(self):
        from services.workflow_engine.ops import diagnose

        store = _register("d1", status="handoff_failed")
        res = diagnose("d1")
        assert res["causes"][0]["cause"] == "handoff_failed"

        store2 = _register("d2", status="failed", task_status="failed")
        store2.try_insert_settlement("d2", "failed", "", detail="llm boom")
        res2 = diagnose("d2")
        assert any(c["cause"] == "workflow_failed" for c in res2["causes"]) and "llm boom" in res2["last_error"]

        store3 = _register("d3", status="completed", task_status="completed")
        # 终态但未结算（对账将修复）
        store3.update_map("d3", status="completed")
        res3 = diagnose("d3")
        assert any(c["cause"] == "terminal_not_settled" for c in res3["causes"])

        _register("d4", status="running")
        store4 = WorkflowStore()
        store4.record_node_audit("d4", "write_section", status="denied", error="workspace_denied")
        store4.record_llm_call("d4", purpose="outline", status="degraded", degraded=True)
        res4 = diagnose("d4")
        causes = {c["cause"] for c in res4["causes"]}
        assert {"access_denied", "llm_degraded"} <= causes
        assert diagnose("missing")["causes"][0]["cause"] == "legacy_task"

    def test_ops_cancel_legacy_task_writes_terminal(self):
        from services.workflow_engine.ops import cancel_task

        _register("c1", engine="python", status="running", task_status="running")
        status, body = cancel_task("c1", is_admin=True)
        assert status == 200 and body["success"] is True and body["settled"] is True
        from services.db.connection import connection_scope

        with connection_scope() as conn:
            row = conn.execute("SELECT status FROM task_queue WHERE id='c1'").fetchone()
        assert row["status"] == "cancelled"
        assert WorkflowStore().get_settlement("c1")["status"] == "cancelled"
        # 再次取消：已终态拒绝
        status2, body2 = cancel_task("c1", is_admin=True)
        assert status2 == 400

    def test_schedule_retry_guards_and_audit(self, monkeypatch):
        from services.workflow_engine import ops

        store = _register("r1", status="failed", task_status="failed")
        store.save_params("r1", {"params": {"topic": {"value": "主题", "source": "explicit"}}}, "silent-input/v1")
        # 非管理员拒绝
        status, body = ops.schedule_retry("r1", is_admin=False)
        assert status == 403
        # 非终态拒绝
        _register("r2", status="running")
        status, _ = ops.schedule_retry("r2", is_admin=True)
        assert status == 409
        # 无映射 404
        assert ops.schedule_retry("missing", is_admin=True)[0] == 404
        # 跨租户拒绝
        assert ops.schedule_retry("r1", tenant_id="other", is_admin=True)[0] == 403

        captured = {}

        def fake_submit(task_id, kind, payload, **kwargs):
            captured.update({"task_id": task_id, "kind": kind, "payload": payload, "kwargs": kwargs})
            return task_id

        monkeypatch.setattr("services.task_dispatcher.is_redis_queue_mode", lambda: True)
        monkeypatch.setattr("services.task_dispatcher.submit_task", fake_submit)
        status, body = ops.schedule_retry("r1", is_admin=True, actor="admin1")
        assert status == 202 and body["engine"] == "temporal"
        assert body["task_id"].startswith("retry_") and body["source_task_id"] == "r1"
        assert captured["payload"]["topic"] == "主题" and captured["payload"]["workflow_engine"] == "temporal"
        assert captured["payload"]["retry_of"] == "r1"
        # 指定引擎重试
        status, body2 = ops.schedule_retry("r1", is_admin=True, engine="python")
        assert status == 202 and body2["engine"] == "python"
        with store._scope() as conn:
            rows = conn.execute("SELECT * FROM workflow_retry_audit WHERE source_task_id='r1'").fetchall()
        assert len(rows) == 2 and rows[0]["actor"] == "admin1"

    def test_alerts_thresholds(self, monkeypatch):
        from services.workflow_engine.ops import evaluate_alerts

        monkeypatch.setenv("ALERT_MIN_TASKS", "2")
        store = _register("e1", status="completed", task_status="completed", round_no=1)
        for i in range(3):
            store.try_insert_settlement(f"e1_{i}", "failed" if i == 0 else "completed", "x")
        store.ingest_event("e1", "ev1", "progress", 1, {})
        store.record_llm_call("e1", purpose="outline", status="degraded", degraded=True)
        store.record_llm_call("e1", purpose="review", status="ok")
        store.record_node_audit("e1", "rag_retrieve", status="denied", error="tenant_denied")
        snap = {"settlements_by_status": {"completed": 2, "failed": 1}, "unsettled_quota": 2, "pending_events": 100,
                "undelivered_approvals": 9, "terminal_sync_seconds_max": 900, "llm": {"calls": 10, "degraded": 5},
                "node_audit_by_status": {"denied": 20}}
        res = evaluate_alerts(snap)
        codes = {a["code"] for a in res["alerts"]}
        assert {"high_failure_ratio", "quota_not_settled", "event_backlog", "approval_undelivered",
                "terminal_sync_slow", "llm_degraded_ratio", "access_denied_spike"} <= codes
        assert res["healthy"] is False
        clean = evaluate_alerts({"settlements_by_status": {}, "unsettled_quota": 0, "pending_events": 0, "undelivered_approvals": 0,
                                 "terminal_sync_seconds_max": 0, "llm": {"calls": 0, "degraded": 0}, "node_audit_by_status": {}})
        assert clean["healthy"] is True and clean["alerts"] == []

    def test_verify_rollback(self, monkeypatch):
        from services.workflow_engine.ops import verify_rollback

        monkeypatch.setenv("WORKFLOW_ROLLOUT_ENABLED", "true")
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PERCENT", "100")
        _register("rb1", status="interrupted", round_no=1)
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PAUSED", "true")
        res = verify_rollback("probe")
        assert res["passed"] is True and res["checks"]["new_task_engine"] == "python"
        assert res["checks"]["in_flight_temporal_tasks"] == 1
        monkeypatch.setenv("WORKFLOW_ROLLOUT_PAUSED", "false")
        res2 = verify_rollback("probe")
        assert res2["passed"] is False and res2["checks"]["new_task_engine"] == "temporal"


# ══════════════════════════ SSO ══════════════════════════


class TestSso:
    def test_state_sign_verify_and_expiry(self, monkeypatch):
        from services.sso_service import create_state, verify_state

        state = create_state({"provider": "feishu", "redirect": "/"}, ttl_seconds=60)
        parsed = verify_state(state)
        assert parsed["provider"] == "feishu" and parsed["redirect"] == "/"
        assert verify_state(state + "x") is None
        assert verify_state("garbage") is None
        old = create_state({"provider": "oidc"}, ttl_seconds=-10)
        assert verify_state(old) is None

    def test_feishu_oauth_callback_issues_platform_token(self, monkeypatch):
        from services import sso_service
        from routes.auth_routes import auth_bp

        monkeypatch.setenv("FEISHU_APP_ID", "cli_app")
        monkeypatch.setenv("FEISHU_APP_SECRET", "cli_secret")
        monkeypatch.setenv("USER_ADMIN_IDS", "ou_admin")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/authen/v2/oauth/token"):
                body = json.loads(request.content)
                assert body["code"] == "auth-code" and body["client_id"] == "cli_app"
                return httpx.Response(200, json={"access_token": "u-token", "refresh_token": "r", "code": 0})
            if request.url.path.endswith("/authen/v1/user_info"):
                assert request.headers["Authorization"] == "Bearer u-token"
                return httpx.Response(200, json={"code": 0, "data": {
                    "user_id": "ou_1", "union_id": "on_1", "open_id": "ou_1", "tenant_key": "tk_1", "name": "张三",
                    "email": "z@example.com",
                }})
            return httpx.Response(404)

        real_post, real_get = httpx.post, httpx.get
        transport = httpx.MockTransport(handler)

        def fake_post(url, **kw):
            with httpx.Client(transport=transport) as c:
                return c.post(url, **{k: v for k, v in kw.items() if k != "transport"})

        def fake_get(url, **kw):
            with httpx.Client(transport=transport) as c:
                return c.get(url, **{k: v for k, v in kw.items() if k != "transport"})

        monkeypatch.setattr(httpx, "post", fake_post)
        monkeypatch.setattr(httpx, "get", fake_get)

        from services.sso_service import create_state

        client = _app_with(auth_bp)
        state = create_state({"provider": "feishu"})
        resp = client.get(f"/api/auth/feishu/callback?code=auth-code&state={state}", headers={"Accept": "application/json"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["user"]["user_id"] == "ou_1" and data["user"]["tenant_id"] == "feishu:tk_1"
        assert data["user"]["workspace_id"] == "personal_ou_1" and data["user"]["display_name"] == "张三"
        from services.auth.context import verify_token

        claims = verify_token(data["token"])
        assert claims["uid"] == "ou_1" and claims["tenant_id"] == "feishu:tk_1" and claims["workspace_id"] == "personal_ou_1"
        # 个人空间已创建且本人为 admin 成员
        ws = WorkspaceService()
        assert ws.is_member("feishu:tk_1", "personal_ou_1", "ou_1") is True
        # 非法 state 拒绝
        bad = client.get("/api/auth/feishu/callback?code=x&state=tampered.sig")
        assert bad.status_code == 400

    def test_oidc_callback_and_claims_validation(self, monkeypatch):
        from services.sso_service import oidc_code_to_user, validate_id_token_claims

        def _b64(obj):
            import base64

            return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

        id_token = f"{_b64({'alg': 'none'})}.{_b64({'sub': 'u-oidc', 'tid': 'tn-corp', 'name': '李四', 'exp': int(time.time()) + 600, 'aud': 'cid'})}.sig"
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"id_token": id_token, "access_token": "a"}))
        monkeypatch.setenv("OIDC_TOKEN_ENDPOINT", "https://idp.example/token")
        monkeypatch.setenv("OIDC_CLIENT_ID", "cid")
        monkeypatch.setenv("OIDC_ISSUER", "https://idp.example")
        info = oidc_code_to_user("code-1", "http://localhost/cb", transport=transport)
        assert info["user_id"] == "u-oidc" and info["tenant_id"] == "tn-corp" and info["display_name"] == "李四"

        ok, reason = validate_id_token_claims({"exp": int(time.time()) - 5, "sub": "x"})
        assert not ok and "过期" in reason
        assert validate_id_token_claims({"exp": int(time.time()) + 60, "aud": "cid", "iss": "https://idp.example"}, client_id="cid", issuer="https://idp.example")[0] is True
        assert validate_id_token_claims({"aud": "other"}, client_id="cid")[0] is False
        assert validate_id_token_claims({"iss": "https://evil"}, issuer="https://idp.example")[0] is False

    def test_auth_me_route(self, monkeypatch):
        from routes.auth_routes import auth_bp
        from services.auth.context import issue_token

        client = _app_with(auth_bp)
        token = issue_token("u1", roles=["user"], workspace_id="ws1", tenant_id="tn1")
        resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        user = resp.get_json()["user"]
        assert user["user_id"] == "u1" and user["tenant_id"] == "tn1" and user["workspace_id"] == "ws1"
        assert user["authenticated"] is True


# ══════════════════════════ 飞书组织同步 ══════════════════════════


class TestFeishuOrgSync:
    def test_sync_org_tree_maps_departments_to_workspaces_and_members(self):
        from services.feishu_org_sync import sync_org_tree

        depts = [
            {"open_department_id": "od_1", "name": "研发一部", "leader_user_id": "on_lead"},
            {"open_department_id": "od_2", "name": "市场部", "leader_user_id": ""},
        ]
        users = {
            "od_1": [{"union_id": "on_lead", "name": "负责人", "status": {"is_resigned": False}},
                     {"union_id": "on_dev", "name": "开发", "status": {"is_resigned": False}}],
            "od_2": [{"union_id": "on_mkt", "name": "市场", "status": {"is_resigned": False}}],
        }
        ws = WorkspaceService()
        stats = sync_org_tree("tk_1", workspace_service=ws,
                              list_departments_fn=lambda **kw: depts,
                              list_users_fn=lambda dept_id, **kw: users.get(dept_id, []))
        assert stats["departments"] == 2 and stats["workspaces_created"] == 2 and stats["members_added"] == 3
        spaces = {s["feishu_department_id"]: s for s in ws.list_all("feishu:tk_1")}
        assert spaces["od_1"]["id"] == "feishu_dept_od_1" and spaces["od_1"]["name"] == "研发一部"
        members = {m["user_id"]: m for m in ws.list_members("feishu:tk_1", "feishu_dept_od_1")}
        assert members["on_lead"]["role"] == "approver" and members["on_dev"]["role"] == "creator"
        assert members["on_dev"]["source"] == "feishu"
        assert ws.is_member("feishu:tk_1", "feishu_dept_od_2", "on_dev") is False  # 跨部门隔离

        # 增量：on_dev 调离 od_1 → 再次同步被移除；on_lead 离职 → 移除
        users["od_1"] = [{"union_id": "on_lead", "name": "负责人", "status": {"is_resigned": True}}]
        stats2 = sync_org_tree("tk_1", workspace_service=ws,
                               list_departments_fn=lambda **kw: depts,
                               list_users_fn=lambda dept_id, **kw: users.get(dept_id, []))
        assert stats2["workspaces_created"] == 0 and stats2["workspaces_existing"] == 2
        assert stats2["members_removed"] >= 2
        assert ws.list_members("feishu:tk_1", "feishu_dept_od_1") == []
        # 成员关系失效后，任务访问校验立即拒绝
        WorkflowStore().create_or_get_map("sync_t1", workflow_id="blog-sync_t1", engine="temporal",
                                          tenant_id="feishu:tk_1", workspace_id="feishu_dept_od_1", owner_id="on_dev")
        ok, code, _ = compat.check_task_access("sync_t1", caller_tenant_id="feishu:tk_1", caller_user_id="on_dev", permission="kb:read")
        assert ok is False and code == "workspace_denied"

    def test_contact_events_revoke_and_move(self):
        from services.feishu_org_sync import handle_contact_event

        ws = WorkspaceService()
        a = ws.create_workspace("feishu:tk_1", "研发", feishu_department_id="od_1", workspace_id="feishu_dept_od_1")
        b = ws.create_workspace("feishu:tk_1", "市场", feishu_department_id="od_2", workspace_id="feishu_dept_od_2")
        ws.upsert_member("feishu:tk_1", a["id"], "on_dev", "creator", source="feishu")
        # 调岗：用户 department_ids 变为 od_2 → 从 od_1 移出并加入 od_2
        res = handle_contact_event({"type": "contact.user.updated", "tenant_key": "tk_1",
                                    "event": {"user": {"union_id": "on_dev", "department_ids": ["od_2"]}}})
        assert res["affected"] >= 2 or res["affected"] == 1
        assert ws.is_member("feishu:tk_1", a["id"], "on_dev") is False
        assert ws.is_member("feishu:tk_1", b["id"], "on_dev") is True
        # 离职：所有空间移除
        res2 = handle_contact_event({"type": "contact.user.deleted", "tenant_key": "tk_1",
                                     "event": {"user": {"union_id": "on_dev"}}})
        assert res2["affected"] == 1
        assert ws.is_member("feishu:tk_1", b["id"], "on_dev") is False
        # 部门删除：成员移出
        ws.upsert_member("feishu:tk_1", a["id"], "on_x", "creator")
        res3 = handle_contact_event({"type": "contact.department.deleted", "tenant_key": "tk_1",
                                     "event": {"open_department_id": "od_1"}})
        assert res3["affected"] == 1 and ws.list_members("feishu:tk_1", a["id"]) == []

    def test_login_joins_department_workspace(self):
        from services.feishu_org_sync import sync_user_departments

        ws = WorkspaceService()
        space = ws.create_workspace("feishu:tk_1", "研发一部", feishu_department_id="od_1", workspace_id="feishu_dept_od_1")
        joined = sync_user_departments(
            "feishu:tk_1", {"user_id": "ou_1", "union_id": "on_1"},
            workspace_service=ws,
            list_users_fn=lambda dept_id, **kw: [{"union_id": "on_1", "status": {"is_resigned": False}}],
        )
        assert joined and joined[0]["workspace_id"] == space["id"]
        assert ws.is_member("feishu:tk_1", space["id"], "ou_1") is True


# ══════════════════════════ workspace API ══════════════════════════


def _auth_headers(user_id: str, **claims) -> Dict[str, str]:
    from services.auth.context import issue_token

    token = issue_token(user_id, roles=claims.pop("roles", ["user"]), **claims)
    return {"Authorization": f"Bearer {token}"}


class TestWorkspaceApi:
    def test_workspace_crud_members_isolation_and_approvals(self, monkeypatch):
        from routes.workspace_routes import workspace_bp

        monkeypatch.setenv("USER_ADMIN_IDS", "admin1")
        client = _app_with(workspace_bp)
        alice = _auth_headers("alice", tenant_id="tn1", workspace_id="")
        h_admin = _auth_headers("admin1", tenant_id="tn1")
        # alice 创建空间（成为 admin 成员）
        resp = client.post("/api/workspaces", json={"name": "研发一部", "description": "团队空间"}, headers=alice)
        assert resp.status_code == 201
        space = resp.get_json()["workspace"]
        ws_id = space["id"]
        # 列表包含该空间
        listed = client.get("/api/workspaces", headers=alice).get_json()
        assert any(w["id"] == ws_id and w["member_role"] == "admin" for w in listed["workspaces"])
        # 添加成员（approver/creator）
        assert client.post(f"/api/workspaces/{ws_id}/members", json={"user_id": "bob", "role": "approver"}, headers=alice).status_code == 200
        assert client.post(f"/api/workspaces/{ws_id}/members", json={"user_id": "carol", "role": "creator"}, headers=alice).status_code == 200
        # 非成员（dave）看不到空间
        dave = _auth_headers("dave", tenant_id="tn1")
        assert client.get(f"/api/workspaces/{ws_id}", headers=dave).status_code == 404
        assert client.get("/api/workspaces", headers=dave).get_json()["workspaces"] == []
        # carol（creator）不能管理成员
        carol = _auth_headers("carol", tenant_id="tn1")
        assert client.post(f"/api/workspaces/{ws_id}/members", json={"user_id": "x", "role": "member"}, headers=carol).status_code == 403
        # 跨租户（tn2）同 id 空间不可见
        evil = _auth_headers("eve", tenant_id="tn2")
        assert client.get(f"/api/workspaces/{ws_id}", headers=evil).status_code == 404
        # 空间任务与待审批
        _register("w1", status="interrupted", round_no=1, tenant="tn1", workspace=ws_id, owner="alice", task_status="interrupted")
        _register("w2", status="running", tenant="tn1", workspace=ws_id, owner="carol")
        bob = _auth_headers("bob", tenant_id="tn1")
        tasks = client.get(f"/api/workspaces/{ws_id}/tasks", headers=bob).get_json()
        assert tasks["total"] == 2
        approvals = client.get(f"/api/workspaces/{ws_id}/approvals", headers=bob).get_json()
        assert approvals["total"] == 1 and approvals["items"][0]["task_id"] == "w1" and approvals["can_approve"] is True
        # carol 无 task:approve
        assert client.get(f"/api/workspaces/{ws_id}/approvals", headers=carol).get_json()["can_approve"] is False
        # 用量视图
        WorkflowStore().record_llm_call("w2", purpose="outline", cost_usd=0.01, total_tokens=10, owner_id="carol")
        usage = client.get(f"/api/workspaces/{ws_id}/usage", headers=alice).get_json()["summary"]
        assert usage["tasks"] == 2 and usage["llm_calls"] == 1 and usage["cost_usd"] == pytest.approx(0.01)
        assert usage["by_owner"]["carol"]["calls"] == 1
        # 移出成员 → 立即失效
        assert client.delete(f"/api/workspaces/{ws_id}/members/bob", headers=alice).status_code == 200
        assert client.get(f"/api/workspaces/{ws_id}", headers=bob).status_code == 404
        assert client.get(f"/api/workspaces/{ws_id}/approvals", headers=bob).status_code == 404
        # 管理员可管理任意空间
        assert client.get(f"/api/workspaces/{ws_id}", headers=h_admin).status_code == 200

    def test_workspace_membership_controls_task_creation(self, monkeypatch):
        """新任务携带 workspace_id：非成员 404、跨租户 403、成员且 creator 放行。"""
        from services.auth.context import resolve_user
        from services.workspace_service import resolve_workspace_for_request, WorkspaceService

        ws = WorkspaceService()
        space = ws.create_workspace("tn1", "研发一部", created_by="alice")
        ws.upsert_member("tn1", space["id"], "alice", "creator")
        ws.upsert_member("tn1", space["id"], "approver1", "approver")
        alice = resolve_user(headers=_auth_headers("alice", tenant_id="tn1"))
        approver = resolve_user(headers=_auth_headers("approver1", tenant_id="tn1"))
        outsider = resolve_user(headers=_auth_headers("outsider", tenant_id="tn1"))
        other_tenant = resolve_user(headers=_auth_headers("alice", tenant_id="tn2"))

        assert resolve_workspace_for_request(alice, space["id"]) == (space["id"], None)
        # 审批者没有 task:create
        assert resolve_workspace_for_request(approver, space["id"]) == (None, "permission_denied")
        # 非成员
        assert resolve_workspace_for_request(outsider, space["id"]) == (None, "workspace_denied")
        # 跨租户
        assert resolve_workspace_for_request(other_tenant, space["id"]) == (None, "workspace_not_found")
        # 令牌里的当前空间：无需显式传参
        alice_ws = resolve_user(headers=_auth_headers("alice", tenant_id="tn1", workspace_id=space["id"]))
        assert resolve_workspace_for_request(alice_ws, "") == (space["id"], None)
        # 未指定且令牌无空间 → 空（历史个人任务）
        assert resolve_workspace_for_request(alice, "") == ("", None)


# ══════════════════════════ ops / workspace 路由鉴权 ══════════════════════════


class TestOpsRoutesAuth:
    def test_ops_routes_require_admin_when_identity_present(self, monkeypatch):
        from routes.ops_routes import ops_bp

        monkeypatch.setenv("USER_ADMIN_IDS", "admin1")
        client = _app_with(ops_bp)
        _register("o1", status="completed", task_status="completed")
        assert client.get("/api/ops/tasks", headers=_auth_headers("u1")).status_code == 403
        resp = client.get("/api/ops/tasks", headers=_auth_headers("admin1"))
        assert resp.status_code == 200 and resp.get_json()["total"] == 1
        diag = client.get("/api/ops/tasks/o1/diagnose", headers=_auth_headers("admin1")).get_json()
        assert diag["success"] is True and diag["causes"]
        alerts = client.get("/api/ops/alerts", headers=_auth_headers("admin1")).get_json()
        assert alerts["success"] is True and "healthy" in alerts
        rollout = client.get("/api/ops/rollout", headers=_auth_headers("admin1")).get_json()
        assert rollout["success"] is True and rollout["rollout"]["enabled"] is False
        rb = client.get("/api/ops/rollback/verify", headers=_auth_headers("admin1")).get_json()
        assert rb["success"] is True and "passed" in rb
        # 本地无身份请求放行（兼容现有运维口径）
        assert client.get("/api/ops/tasks").status_code == 200

    def test_workspace_feishu_sync_requires_admin(self, monkeypatch):
        from routes.workspace_routes import workspace_bp

        monkeypatch.setenv("USER_ADMIN_IDS", "admin1")
        client = _app_with(workspace_bp)
        assert client.post("/api/workspaces/feishu/sync", json={"tenant_key": "tk"}, headers=_auth_headers("u1")).status_code == 403
        # 管理员但缺 tenant_key → 400
        assert client.post("/api/workspaces/feishu/sync", json={}, headers=_auth_headers("admin1")).status_code == 400
        # challenge 回调
        resp = client.post("/api/workspaces/feishu/events", json={"challenge": "abc"})
        assert resp.get_json() == {"challenge": "abc"}


# ══════════════════════════ 工作空间成员访问任务 + 时间线 ══════════════════════════


class TestWorkspaceTaskAccess:
    def _client(self, monkeypatch):
        import routes.task_routes as task_routes
        from routes.task_routes import task_bp
        from services.task_service import TaskManager

        tm = TaskManager()
        tm.tasks.clear()
        tm.queues.clear()
        monkeypatch.setattr(task_routes, "get_task_manager", lambda: tm)
        # 状态接口（本地模式）先查内存 TaskManager；把映射任务放入内存，模拟真实运行中的任务
        tm.create_task(task_id="t_ws", user_id="alice")
        tm.create_task(task_id="t_ws2", user_id="alice")
        return _app_with(task_bp), tm

    def _space(self):
        ws = WorkspaceService()
        space = ws.create_workspace("tn1", "研发一部", created_by="alice")
        ws.upsert_member("tn1", space["id"], "alice", "creator")
        ws.upsert_member("tn1", space["id"], "approver1", "approver")
        return space["id"]

    def test_approver_reads_task_and_timeline_outsider_404(self, monkeypatch):
        ws_id = self._space()
        store = _register("t_ws", status="interrupted", round_no=1, tenant="tn1", workspace=ws_id,
                          owner="alice", task_status="interrupted")
        # 历史事件里带大纲（awaiting_approval）
        store.ingest_event("t_ws", "t_ws:awaiting:1", "awaiting_approval", 3,
                           {"round": 1, "outline": {"title": "大纲标题", "sections": [{"id": "s1", "title": "第一节"}]}})
        client, _tm = self._client(monkeypatch)
        approver = _auth_headers("approver1", tenant_id="tn1")
        outsider = _auth_headers("outsider", tenant_id="tn1")
        other_tenant = _auth_headers("approver1", tenant_id="tn2")

        # 审批人可读同空间任务状态与时间线
        status_resp = client.get("/api/tasks/t_ws", headers=approver)
        assert status_resp.status_code == 200
        task = status_resp.get_json()["task"]
        assert task["workspace_id"] == ws_id and task["engine"] == "temporal"
        assert "task:approve" in task["permissions"] and task["pending_approval_round"] == 1
        tl = client.get("/api/tasks/t_ws/timeline", headers=approver).get_json()
        assert tl["success"] is True and tl["task_id"] == "t_ws"
        assert tl["awaiting_approval"] is True and tl["pending_approval_round"] == 1
        assert tl["outline"]["title"] == "大纲标题" and [e["event_id"] for e in tl["events"]] == ["t_ws:awaiting:1"]
        assert "task:approve" in tl["permissions"]

        # 非成员 / 跨租户 → 404（不暴露任务存在性）
        assert client.get("/api/tasks/t_ws", headers=outsider).status_code == 404
        assert client.get("/api/tasks/t_ws/timeline", headers=outsider).status_code == 404
        assert client.get("/api/tasks/t_ws/timeline", headers=other_tenant).status_code == 404
        # 成员但没有取消权限（approver 无 task:cancel）→ 取消 404
        assert client.post("/api/tasks/t_ws/cancel", headers=approver).status_code == 404

        # 移出空间后立即失效
        WorkspaceService().remove_member("tn1", ws_id, "approver1")
        assert client.get("/api/tasks/t_ws/timeline", headers=approver).status_code == 404

    def test_creator_member_permissions_and_sse_query_token(self, monkeypatch):
        ws_id = self._space()
        _register("t_ws2", status="running", tenant="tn1", workspace=ws_id, owner="alice")
        WorkspaceService().upsert_member("tn1", ws_id, "carol", "creator")
        client, _tm = self._client(monkeypatch)
        carol = _auth_headers("carol", tenant_id="tn1")
        tl = client.get("/api/tasks/t_ws2/timeline", headers=carol).get_json()
        assert "task:cancel" in tl["permissions"] and "task:approve" not in tl["permissions"]

        # EventSource 无法带 Authorization 头：?token= 作为 SSE 订阅凭证
        from services.auth.context import issue_token

        token = issue_token("approver1", roles=["user"], tenant_id="tn1")
        monkeypatch.setattr("routes.task_routes._sse_enabled", lambda: True)
        called = {}

        def fake_stream(task_id):
            called["task_id"] = task_id
            return "stream-ok"

        monkeypatch.setattr("routes.task_routes._stream_from_redis", fake_stream)
        monkeypatch.setattr("routes.task_routes._redis_mode", lambda: True)
        resp = client.get(f"/api/tasks/t_ws2/stream?token={token}")
        assert resp.status_code == 200 and called.get("task_id") == "t_ws2"
        # 无 token / 伪造 token → 401（鉴权失败时不泄漏事件）
        assert client.get("/api/tasks/t_ws2/stream?token=bad.token").status_code in (401, 404)

    def test_task_access_permissions_helper_and_owner_fallback(self):
        from services.auth.context import resolve_user
        from services.task_access import decide_access, task_permissions

        ws_id = self._space()
        _register("t_unbound", tenant="tn1", workspace="", owner="alice")
        alice = resolve_user(headers=_auth_headers("alice", tenant_id="tn1"))
        bob = resolve_user(headers=_auth_headers("bob", tenant_id="tn1"))
        # 未绑定空间：回落到所有者校验（decision=fallback）
        assert decide_access(alice, "t_unbound", "task:read")[0] == "fallback"
        assert "task:approve" in task_permissions(alice, "t_unbound")
        assert task_permissions(bob, "t_unbound") == ["task:read"]
        # 无映射（旧引擎）→ fallback，权限给基础集合
        assert decide_access(bob, "no_map", "task:read")[0] == "fallback"
        assert task_permissions(bob, "no_map") == ["task:read", "task:approve", "task:cancel"]

    def test_timeline_syncs_awaiting_round_from_projected_event(self):
        """事件投影 awaiting_approval/outline_confirmed 时同步映射待审批轮次（无需等待对账）。"""
        from services.workflow_engine.events import EventProjector

        class _Stream:
            def __init__(self):
                self.events = []

            def publish(self, task_id, event, data, event_id=None):
                self.events.append({"task_id": task_id, "event": event, "data": data, "id": event_id})

        store = WorkflowStore()
        store.create_or_get_map("t_ev", workflow_id="blog-t_ev", engine="temporal", tenant_id="tn1", workspace_id="ws_x", owner_id="alice")
        projector = EventProjector(store=store, stream=_Stream())
        projector.receive("t_ev", {"event_id": "e1", "type": "awaiting_approval", "seq": 2, "data": {"round": 1, "outline": {"title": "T"}}})
        m = store.get_map("t_ev")
        assert m["status"] == "interrupted" and int(m["pending_approval_round"]) == 1
        projector.receive("t_ev", {"event_id": "e2", "type": "outline_confirmed", "seq": 3, "data": {"round": 1}})
        m = store.get_map("t_ev")
        assert m["status"] == "running" and int(m["pending_approval_round"]) == 0 and int(m["approval_round"]) == 1
