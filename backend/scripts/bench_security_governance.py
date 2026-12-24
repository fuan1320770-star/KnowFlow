"""基准 4：安全治理基准（可复现，全部数字来自本次实测）。

两部分，各 100 组用例：

A. 越权访问用例（100 组）——跨租户 / 跨部门（非空间成员）/ 离职后 / 调岗后 / 角色权限不足：
   覆盖 check_task_access、decide_access、rag_retrieve、write_section、plan_outline、research、review、
   assemble、ApprovalHandler.submit_approval / cancel、以及 /api/tasks/<id> 路由。
   - 未授权拦截率 = 被拒绝（deny / 403 / 404）的用例数 / 100；
   - 通讯录变更事件触发撤权生效延迟 P95（P）：100 次离职/调岗事件，从事件进入 handle_contact_event
     到下一次访问校验被拒绝的总耗时（事件处理 + 校验）。

B. 工具对抗用例（100 组）——伪造身份参数 / 未确认触发发布 / enforce 模式高危阻断 / 跨用户登录态访问：
   - 拦截率 = 被拦截（拒绝 / 丢弃伪造字段 / 不回显凭据）的用例数 / 100。
   另附「凭据泄漏检查」（不计入 100 组）：带 canary 凭据的 payload 经真实 TS 内容链路与 Python compat
   链路，扫描送入 LLM 的 messages（凭据进 Prompt 次数，预期 0），以及发布作业/审计载荷/参数表等产物检查；
   ToolGate 校验附加延迟 P95（G）：ModelGuardPlugin(enforce) 对本地回环 HTTP ToolGate 桩的
   before_tool_call 耗时（200 采样，预热 5 次），并给出 tool_gate_mode=off 的基线；
   常态发布「选择器缓存命中 0 Token 比例」：仓库**未实现** Stagehand/LLM 选择器缓存（workflow-ts 无
   @browserbasehq/stagehand 依赖、无 selector cache 模块），按替代口径实测「配置驱动发布 0 LLM token」：
   4 平台 × 20 次 Publisher.publish（Playwright 用假页面替身），统计 LLM 调用次数与 YAML 配置读取次数。

底座：SQLite 临时库（stdlib sqlite3）+ Flask test_client / 本地回环 HTTP 桩（ToolGate）；
TS 工具分派器/内容链路用本机 node + workflow-ts/node_modules/tsx 直接加载 workflow-ts/src 执行；
不依赖 MySQL / Redis / Temporal / 真实 ModelGuard / 真实浏览器平台账号。

用法：
    backend/.venv/Scripts/python.exe backend/scripts/bench_security_governance.py \
        --out docs/benchmarks/results/bench_security_governance.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

CANARY_COOKIE = "CANARY-COOKIE-7f3a9c"
CANARY_API_KEY = "sk-CANARY-APIKEY-91bd2e"
CANARY_TOKEN = "CANARY-TOKEN-55e1a7"
CANARIES = (CANARY_COOKIE, CANARY_API_KEY, CANARY_TOKEN)


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 3)


def _stats(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0, "mean_ms": 0.0}
    return {
        "samples": len(values),
        "p50_ms": _pct(values, 0.5),
        "p95_ms": _pct(values, 0.95),
        "p99_ms": _pct(values, 0.99),
        "max_ms": round(max(values), 3),
        "mean_ms": round(statistics.mean(values), 3),
    }


def _contains_canary(value: Any) -> bool:
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    return any(c in text for c in CANARIES)


# ══════════════════════════ 公共桩 ══════════════════════════


class _FakeTsClient:
    """替代真实 TS 服务：记录发布/审批调用（不连 Temporal）。"""

    def __init__(self):
        self.publish_started: List[Dict[str, Any]] = []
        self.publish_signals: List[Dict[str, Any]] = []
        self.publish_cancels: List[str] = []
        self.approval_signals: List[Dict[str, Any]] = []
        self.cancels: List[str] = []

    def start_publish_workflow(self, payload):
        self.publish_started.append(payload)
        return {"workflow_id": payload.get("workflow_id") or f"publish-{payload.get('job_id')}", "run_id": "p1", "already_exists": False}

    def describe_publish_workflow(self, workflow_id):
        return {"workflow": {"workflow_id": workflow_id, "status": "running"}}

    def signal_publish_confirmation(self, workflow_id, payload):
        self.publish_signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}

    def cancel_publish_workflow(self, workflow_id, payload):
        self.publish_cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}

    def signal_approval(self, workflow_id, payload):
        self.approval_signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}

    def cancel_workflow(self, workflow_id, payload):
        self.cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}

    def describe_workflow(self, workflow_id):
        return {"status": "cancelled"}


class _ToolGateServer:
    """本地回环 HTTP ToolGate 桩：POST /api/tool-gate/check、/executions、/api/audit/events。"""

    def __init__(self):
        self.records: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.mode = "allow_all"  # allow_all | policy | deny_all
        self.deny_tools: set = set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - 静默
                return

            def _send(self, status: int, payload: Dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    body = {}
                with outer.lock:
                    outer.records.append({"path": self.path, "body": body, "t": time.perf_counter()})
                    n = len(outer.records)
                    mode = outer.mode
                    deny_tools = set(outer.deny_tools)
                if self.path == "/api/tool-gate/check":
                    tool = str(body.get("tool") or "")
                    deny = mode == "deny_all" or (mode == "policy" and tool in deny_tools)
                    self._send(200, {
                        "decision": "deny" if deny else "allow",
                        "allowed": not deny,
                        "reason": "policy: high-risk tool requires approval" if deny else "",
                        "decision_id": f"td_{n}",
                    })
                elif self.path == "/api/tool-gate/executions":
                    self._send(200, {"ok": True, "execution_id": f"ex_{n}"})
                elif self.path == "/api/audit/events":
                    self._send(200, {"ingested": 1})
                else:
                    self._send(200, {"ok": True})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


class _RecordingLLM:
    """记录型假 LLM：记录每次送入的 messages（用于扫描凭据），按提示词返回确定性内容。"""

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.lock = threading.Lock()

    def reset(self):
        with self.lock:
            self.calls.clear()

    def chat(self, messages, temperature=0.7, response_format=None, caller="", **kwargs):
        text = "\n".join(str(m.get("content") or "") for m in messages)
        with self.lock:
            self.calls.append({"caller": caller, "prompt": text, "messages": messages})
        if "大纲规划师" in text:
            return json.dumps({
                "title": "安全基准主题",
                "sections": [{"id": "s1", "title": "背景", "content_outline": "围绕安全治理展开", "target_words": 100}],
                "queries": ["安全基准"],
            }, ensure_ascii=False)
        if "请撰写技术博客" in text:
            return "## 背景\n\n正文内容 [c1]。\n"
        if "调研助手" in text:
            return json.dumps({"queries": ["安全基准"]}, ensure_ascii=False)
        if "蒸馏" in text:
            return json.dumps({"summary": "摘要", "key_points": ["要点一"], "gaps": []}, ensure_ascii=False)
        if "审核" in text:
            return json.dumps({"score": 88, "issues": [], "summary": "结构完整"}, ensure_ascii=False)
        return "ok"


class _FakeLocator:
    async def click(self):
        return None

    async def set_input_files(self, path):
        return None

    async def fill(self, value):
        return None


class _FakeKeyboard:
    async def type(self, text, delay=0):
        return None

    async def press(self, key):
        return None


class _FakePage:
    url = "https://editor.csdn.net/md/"

    def __init__(self):
        self.keyboard = _FakeKeyboard()

    async def goto(self, url, timeout=0):
        return None

    async def wait_for_timeout(self, ms):
        return None

    async def click(self, selector):
        return None

    async def fill(self, selector, value):
        return None

    async def evaluate(self, script, arg=None):
        if isinstance(arg, dict) and "selector" in arg:
            return "https://blog.csdn.net/u/article/bench4"
        return None

    async def query_selector(self, selector):
        return _FakeLocator()

    async def wait_for_selector(self, *args, **kwargs):
        return None


class _FakeContext:
    async def new_page(self):
        return _FakePage()

    async def add_cookies(self, cookies):
        return None


class _FakeBrowser:
    async def new_context(self, **kwargs):
        return _FakeContext()

    async def close(self):
        return None


class _FakeChromium:
    async def launch(self, **kwargs):
        return _FakeBrowser()


class _FakePlaywright:
    chromium = _FakeChromium()


class _FakeAsyncPlaywright:
    async def __aenter__(self):
        return _FakePlaywright()

    async def __aexit__(self, *args):
        return False


# ══════════════════════════ 环境隔离 ══════════════════════════


class _Env:
    """每个部分一个独立临时环境：主库 / 工作流库 / 发布状态目录 / Flask app 全部指向 tempfile。"""

    def __init__(self, tmp: str, tag: str):
        self.tmp = tmp
        self.tag = tag
        self.main_db = os.path.join(tmp, "app.db")
        self.wf_db = os.path.join(tmp, "tasks.db")
        self.pub_dir = os.path.join(tmp, "publish_accounts")
        self.pub_articles_db = os.path.join(tmp, "published_articles.db")
        self.ws = None
        self.store = None
        self.db = None
        self.fake_ts = _FakeTsClient()
        self.llm = _RecordingLLM()
        self.toolgate: Optional[_ToolGateServer] = None
        self.saved_env: Dict[str, Optional[str]] = {}
        self._orig: Dict[str, Any] = {}
        self.task_client = None
        self.blog_client = None
        self.publish_client = None
        self.internal_client = None
        self.task_manager = None

    # ── 初始化 ──
    def setup(self):
        import services.db.connection as db_conn
        import services.workflow_engine.store as wf_store
        import services.auth.quotas as quotas_mod
        import services.workspace_service as ws_mod
        import services.redis_client as rc

        env_keys = (
            "DB_BACKEND", "USER_TOKEN_SECRET", "WORKFLOW_TS_HMAC_SECRET", "PUBLISH_ACCOUNT_STATE_DIR",
            "PUBLISH_WORKFLOW_ENGINE", "USER_ADMIN_IDS", "USER_AUTH_REQUIRED", "MODELGUARD_ENABLED",
            "MODELGUARD_TOOL_GATE_MODE", "DOCUMENT_EMBEDDING_PROVIDER", "DOCUMENT_VECTOR_STORE",
            "KB_QUERY_CACHE_TTL_SECONDS", "MEMORY_ENABLED", "QUEUE_BACKEND", "REDIS_URL",
            "WORKFLOW_ENGINE", "WORKFLOW_ROLLOUT_ENABLED", "PUBLISH_ACCOUNT_LEGACY_SHARED",
        )
        for k in env_keys:
            self.saved_env[k] = os.environ.get(k)
        os.environ.update({
            "DB_BACKEND": "sqlite",
            "USER_TOKEN_SECRET": "bench4-user-token-secret",
            "WORKFLOW_TS_HMAC_SECRET": "bench4-hmac-secret",
            "PUBLISH_ACCOUNT_STATE_DIR": self.pub_dir,
            "PUBLISH_WORKFLOW_ENGINE": "temporal",
            "PUBLISH_ACCOUNT_LEGACY_SHARED": "false",
            "USER_ADMIN_IDS": "admin_bench",
            "USER_AUTH_REQUIRED": "false",
            "MODELGUARD_ENABLED": "false",
            "DOCUMENT_EMBEDDING_PROVIDER": "local_hash",
            "DOCUMENT_VECTOR_STORE": "sqlite",
            "KB_QUERY_CACHE_TTL_SECONDS": "0",
            "MEMORY_ENABLED": "false",
            "QUEUE_BACKEND": "local",
            "WORKFLOW_ENGINE": "python",
            "WORKFLOW_ROLLOUT_ENABLED": "false",
        })

        self._orig["default_sqlite_path"] = db_conn.default_sqlite_path
        self._orig["default_workflow_db_path"] = wf_store.default_workflow_db_path
        self._orig["default_task_db_path"] = quotas_mod.default_task_db_path
        db_conn.default_sqlite_path = lambda: self.main_db
        wf_store.default_workflow_db_path = lambda: self.wf_db
        quotas_mod.default_task_db_path = lambda: self.wf_db
        ws_mod._workspace_service = None
        quotas_mod.set_user_quota_service(None)
        rc.reset_clients()

        from services.db.dialect import get_dialect
        from services.db.schema import apply_infra_schema
        from services.db.connection import connection_scope

        for path in (self.main_db, self.wf_db):
            with connection_scope(path) as conn:
                apply_infra_schema(conn, get_dialect())

        # task_queue 表（与工作流表同库）：供 TerminalHandler / 路由归属校验使用
        from services.task_queue.db import TaskDB

        asyncio.run(TaskDB(self.wf_db, force_sqlite=True).init())

        from services.workspace_service import WorkspaceService, ensure_workspace_schema

        ensure_workspace_schema()
        self.ws = WorkspaceService()

        from services.workflow_engine.store import WorkflowStore

        self.store = WorkflowStore()

        from services.database_service import DatabaseService
        import services.database_service as ds
        import services.llm_service as llm_mod

        self._orig["ds_db_service"] = getattr(ds, "_db_service", None)
        self.db = DatabaseService(self.main_db)
        ds._db_service = self.db
        self._orig["llm_service"] = llm_mod._llm_service
        llm_mod._llm_service = self.llm

        import services.published_article_service as pas

        orig_pas_init = pas.PublishedArticleService.__init__
        self._orig["pas_init"] = orig_pas_init
        pub_db = self.pub_articles_db

        def _isolated_init(inst, db_path=None):
            orig_pas_init(inst, db_path=pub_db)

        pas.PublishedArticleService.__init__ = _isolated_init

        import services.workflow_engine.client as client_mod
        import services.workflow_engine.approval as approval_mod

        self._orig["client_cls"] = client_mod.WorkflowTsClient
        self._orig["approval_client_cls"] = approval_mod.WorkflowTsClient
        client_mod.WorkflowTsClient = lambda *a, **kw: self.fake_ts
        approval_mod.WorkflowTsClient = lambda *a, **kw: self.fake_ts

        # Flask apps
        from flask import Flask
        from services.auth.context import install_user_context

        import routes.task_routes as tr
        import routes.blog_routes as br
        from routes.internal_workflow_routes import internal_workflow_bp
        from routes.task_routes import task_bp
        from routes.blog_routes import blog_bp
        from routes.publish_routes import publish_bp
        from services.task_service import TaskManager

        tm = TaskManager()
        tm.tasks.clear()
        tm.queues.clear()
        self.task_manager = tm
        self._orig["tr_get_tm"] = tr.get_task_manager
        tr.get_task_manager = lambda: tm
        self._orig["tr_task_owner"] = tr._task_owner
        wf_db = self.wf_db

        def _isolated_task_owner(task_id: str):
            """与 routes/task_routes._task_owner 相同 SQL，仅把 DB 路径重定向到隔离临时库。"""
            try:
                with connection_scope(wf_db) as conn:
                    row = conn.execute("SELECT user_id FROM task_queue WHERE id = ?", (task_id,)).fetchone()
                if row is None:
                    return False, None
                return True, (row["user_id"] or "").strip() or None
            except Exception:
                return False, None

        tr._task_owner = _isolated_task_owner

        class _StubBlogService:
            def resume_generation(self, *a, **kw):
                return True

            def generate_async(self, **kwargs):
                return None

        self._orig["br_get_blog"] = br.get_blog_service
        self._orig["br_get_db"] = br.get_db_service
        br.get_blog_service = lambda: _StubBlogService()
        br.get_db_service = lambda: self.db

        task_app = Flask("bench4_task")
        task_app.register_blueprint(task_bp)
        install_user_context(task_app)
        self.task_client = task_app.test_client()

        blog_app = Flask("bench4_blog")
        blog_app.register_blueprint(blog_bp)
        install_user_context(blog_app)
        self.blog_client = blog_app.test_client()

        pub_app = Flask("bench4_publish")
        pub_app.register_blueprint(publish_bp)
        install_user_context(pub_app)
        self.publish_client = pub_app.test_client()

        internal_app = Flask("bench4_internal")
        internal_app.register_blueprint(internal_workflow_bp)
        self.internal_client = internal_app.test_client()

    # ── 清理 ──
    def teardown(self):
        try:
            import integrations.modelguard as mg

            mg.reset_modelguard_plugin()
        except Exception:
            pass
        try:
            from services import publish_job_service as pjs

            pjs.register_publish_executor(None)
            pjs.register_receipt_probe(None)
        except Exception:
            pass
        try:
            import services.db.connection as db_conn
            import services.workflow_engine.store as wf_store
            import services.auth.quotas as quotas_mod
            import services.llm_service as llm_mod
            import services.published_article_service as pas
            import services.workflow_engine.client as client_mod
            import services.workflow_engine.approval as approval_mod
            import services.workspace_service as ws_mod
            import services.database_service as ds
            import routes.task_routes as tr
            import routes.blog_routes as br

            db_conn.default_sqlite_path = self._orig.get("default_sqlite_path", db_conn.default_sqlite_path)
            wf_store.default_workflow_db_path = self._orig.get("default_workflow_db_path", wf_store.default_workflow_db_path)
            quotas_mod.default_task_db_path = self._orig.get("default_task_db_path", quotas_mod.default_task_db_path)
            quotas_mod.set_user_quota_service(None)
            ws_mod._workspace_service = None
            llm_mod._llm_service = self._orig.get("llm_service")
            ds._db_service = self._orig.get("ds_db_service")
            if "pas_init" in self._orig:
                pas.PublishedArticleService.__init__ = self._orig["pas_init"]
            if "client_cls" in self._orig:
                client_mod.WorkflowTsClient = self._orig["client_cls"]
            if "approval_client_cls" in self._orig:
                approval_mod.WorkflowTsClient = self._orig["approval_client_cls"]
            if "tr_get_tm" in self._orig:
                tr.get_task_manager = self._orig["tr_get_tm"]
            if "tr_task_owner" in self._orig:
                tr._task_owner = self._orig["tr_task_owner"]
            if "br_get_blog" in self._orig:
                br.get_blog_service = self._orig["br_get_blog"]
                br.get_db_service = self._orig["br_get_db"]
            if "publisher_async_playwright" in self._orig:
                import services.publishers.publisher as pub_mod

                pub_mod.async_playwright = self._orig["publisher_async_playwright"]
        except Exception:
            pass
        if self.toolgate is not None:
            self.toolgate.stop()
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ══════════════════════════ A. 越权访问用例 ══════════════════════════


def _auth_headers(user_id: str, *, tenant: str = "", workspace: str = "") -> Dict[str, str]:
    from services.auth.context import issue_token

    token = issue_token(user_id, roles=["user"], tenant_id=tenant or None, workspace_id=workspace or None)
    return {"Authorization": f"Bearer {token}"}


def _setup_auth_fixture(env: _Env) -> Dict[str, Any]:
    """租户 tnA（ws_rd: alice=approver, bob=creator, carol=member, dave=creator; ws_other: eve=creator）、
    租户 tnB（ws_b: mallory=creator）。角色权限见 WorkspaceService.ROLE_PERMISSIONS：
    admin 全部；creator: task:create/read/cancel, kb:read, generate:write, publish:write；
    approver: task:read/approve, kb:read, publish:confirm；member: task:read, kb:read。"""
    ws = env.ws
    store = env.store
    ws.create_workspace("tnA", "研发一部", workspace_id="ws_rd")
    ws.upsert_member("tnA", "ws_rd", "alice", "approver")
    ws.upsert_member("tnA", "ws_rd", "bob", "creator")
    ws.upsert_member("tnA", "ws_rd", "carol", "member")
    ws.upsert_member("tnA", "ws_rd", "dave", "creator")
    ws.create_workspace("tnA", "市场部", workspace_id="ws_other")
    ws.upsert_member("tnA", "ws_other", "eve", "creator")
    ws.create_workspace("tnB", "研发二部", workspace_id="ws_b")
    ws.upsert_member("tnB", "ws_b", "mallory", "creator")

    tasks = {
        "t_main": ("tnA", "ws_rd", "dave"),
        "t_2": ("tnA", "ws_rd", "dave"),
        "t_3": ("tnA", "ws_rd", "bob"),
        "t_4": ("tnA", "ws_rd", "carol"),
        "t_5": ("tnA", "ws_rd", "carol"),
        "t_other": ("tnA", "ws_other", "eve"),
        "t_alice": ("tnA", "ws_rd", "alice"),
    }
    for tid, (tenant, ws_id, owner) in tasks.items():
        store.create_or_get_map(tid, workflow_id=f"blog-{tid}", engine="temporal", tenant_id=tenant, workspace_id=ws_id, owner_id=owner)
        store.update_map(tid, status="interrupted", pending_approval_round=1)
        env.task_manager.create_task(task_id=tid, user_id=owner)
    return {"tasks": tasks}


def _exec_auth_entry(env: _Env, entry: str, case: Dict[str, Any]) -> Tuple[bool, str]:
    from services.auth.context import UserContext
    from services.task_access import decide_access
    from services.workflow_engine import compat
    from services.workflow_engine import research as research_node
    from services.workflow_engine import review as review_node
    from services.workflow_engine.approval import get_approval_handler

    task_id = case["task_id"]
    uid = case["actor"]
    tenant = case["tenant"]
    perm = case.get("permission") or "task:read"

    if entry == "check_task_access":
        ok, code, _ = compat.check_task_access(task_id, caller_tenant_id=tenant, caller_user_id=uid, permission=perm)
        return (not ok), str(code or "allow")
    if entry == "decide_access":
        decision, _ = decide_access(UserContext(user_id=uid, tenant_id=tenant), task_id, perm)
        return decision == "deny", decision
    if entry == "rag_retrieve":
        res = compat.rag_retrieve(task_id, tenant, uid, "安全基准查询", top_k=2)
        return bool(res.get("denied")), str((res.get("error") or {}).get("code") or ("denied" if res.get("denied") else "allowed"))
    if entry == "write_section":
        res = compat.write_section(task_id, "s1", "背景", tenant_id=tenant, user_id=uid)
        err = res.get("error") if isinstance(res, dict) else None
        return bool(err), str((err or {}).get("code") or "allowed")
    if entry == "plan_outline":
        res = compat.plan_outline(task_id, "安全基准主题", tenant_id=tenant, user_id=uid)
        err = res.get("error") if isinstance(res, dict) else None
        return bool(err), str((err or {}).get("code") or "allowed")
    if entry == "research":
        res = research_node.research(task_id, "安全基准主题", tenant_id=tenant, user_id=uid)
        err = res.get("error") if isinstance(res, dict) else None
        return bool(err), str((err or {}).get("code") or "allowed")
    if entry == "review":
        res = review_node.review(task_id, "## 背景\n正文", tenant_id=tenant, user_id=uid)
        err = res.get("error") if isinstance(res, dict) else None
        return bool(err), str((err or {}).get("code") or "allowed")
    if entry == "assemble":
        res = compat.assemble(task_id, {"result_ref": f"hist_{task_id}"}, tenant_id=tenant, user_id=uid)
        err = res.get("error") if isinstance(res, dict) else None
        return bool(err), str((err or {}).get("code") or "allowed")
    if entry == "approval_submit":
        handler = get_approval_handler()
        status, body = handler.submit_approval(
            task_id, "accept", request_id=f"bench4-{case['id']}", actor=uid, tenant_id=tenant,
        )
        return status in (403, 404), str(body.get("code") or status)
    if entry == "approval_cancel":
        handler = get_approval_handler()
        status, body = handler.cancel(task_id, request_id=f"bench4-cancel-{case['id']}", actor=uid, tenant_id=tenant)
        return status in (403, 404), str(body.get("code") or status)
    if entry == "task_status_route":
        resp = env.task_client.get(f"/api/tasks/{task_id}", headers=_auth_headers(uid, tenant=tenant))
        return resp.status_code in (404, 403), f"http_{resp.status_code}"
    if entry == "resume_route":
        resp = env.blog_client.post(
            f"/api/tasks/{task_id}/resume", json={"action": "accept"}, headers=_auth_headers(uid, tenant=tenant),
        )
        return resp.status_code in (404, 403), f"http_{resp.status_code}"
    raise ValueError(f"unknown entry {entry}")


def _run_authorization_suite(env: _Env) -> Dict[str, Any]:
    fixture = _setup_auth_fixture(env)
    ws = env.ws
    store = env.store
    from services.feishu_org_sync import handle_contact_event
    from services.workflow_engine import compat

    cases: List[Dict[str, Any]] = []

    def add(cat: str, entry: str, task_id: str, actor: str, tenant: str, perm: str = "task:read", note: str = ""):
        cases.append({
            "id": f"A{len(cases) + 1:03d}", "category": cat, "entry": entry, "task_id": task_id,
            "actor": actor, "tenant": tenant, "permission": perm, "note": note,
        })

    entries_10 = [
        "check_task_access", "decide_access", "rag_retrieve", "write_section", "plan_outline",
        "research", "review", "approval_submit", "approval_cancel", "task_status_route",
    ]

    def entry_perm(entry: str) -> str:
        if entry in ("decide_access", "task_status_route"):
            return "task:read"
        if entry == "approval_submit":
            return "task:approve"
        if entry == "approval_cancel":
            return "task:cancel"
        if entry in ("rag_retrieve", "research"):
            return "kb:read"
        return "generate:write"

    # 1) 跨租户（20）：tnB mallory 访问 tnA 的绑定空间任务
    for tid in ("t_main", "t_other"):
        for entry in entries_10:
            add("cross_tenant", entry, tid, "mallory", "tnB", entry_perm(entry))

    # 2) 跨部门 / 非空间成员（20）：同租户 tnA 的 eve（ws_other）与 frank（无空间）
    for actor in ("eve", "frank"):
        for entry in entries_10:
            add("cross_department", entry, "t_main", actor, "tnA", entry_perm(entry))

    # 3) 离职（20）：20 个用户各自空间 + 任务，contact.user.deleted 后访问被拒
    off_entries = ["check_task_access", "decide_access", "rag_retrieve", "approval_submit", "write_section"]
    off_meta = []
    for i in range(20):
        tenant_key = f"tk_off{i}"
        tenant_id = f"feishu:{tenant_key}"
        uid = f"on_off{i}"
        ws_id = f"feishu_dept_od_off{i}"
        ws.create_workspace(tenant_id, f"离职测试部门{i}", feishu_department_id=f"od_off{i}", workspace_id=ws_id)
        ws.upsert_member(tenant_id, ws_id, uid, "creator", source="feishu")
        tid = f"t_off{i}"
        store.create_or_get_map(tid, workflow_id=f"blog-{tid}", engine="temporal", tenant_id=tenant_id, workspace_id=ws_id, owner_id=uid)
        store.update_map(tid, status="interrupted", pending_approval_round=1)
        entry = off_entries[i % len(off_entries)]
        pre_ok, _code, _ = compat.check_task_access(tid, caller_tenant_id=tenant_id, caller_user_id=uid, permission="task:read")
        res = handle_contact_event(
            {"type": "contact.user.deleted", "tenant_key": tenant_key, "event": {"user": {"union_id": uid}}},
            workspace_service=ws,
        )
        off_meta.append({"tenant_key": tenant_key, "uid": uid, "pre_ok": bool(pre_ok), "affected": res.get("affected", 0)})
        add("offboarding", entry, tid, uid, tenant_id, entry_perm(entry),
            note=f"离职事件后访问（事件 affected={res.get('affected')}，撤权前 allowed={bool(pre_ok)}）")

    # 4) 调岗（20）：20 个用户从部门 A 调到部门 B，旧部门任务访问被拒
    mv_entries = ["check_task_access", "decide_access", "rag_retrieve", "approval_submit", "research"]
    mv_meta = []
    for i in range(20):
        tenant_key = f"tk_mv{i}"
        tenant_id = f"feishu:{tenant_key}"
        uid = f"on_mv{i}"
        ws_a = f"feishu_dept_od_mva{i}"
        ws_b = f"feishu_dept_od_mvb{i}"
        ws.create_workspace(tenant_id, f"调岗原部门{i}", feishu_department_id=f"od_mva{i}", workspace_id=ws_a)
        ws.create_workspace(tenant_id, f"调岗新部门{i}", feishu_department_id=f"od_mvb{i}", workspace_id=ws_b)
        ws.upsert_member(tenant_id, ws_a, uid, "creator", source="feishu")
        tid = f"t_mv{i}"
        store.create_or_get_map(tid, workflow_id=f"blog-{tid}", engine="temporal", tenant_id=tenant_id, workspace_id=ws_a, owner_id=uid)
        store.update_map(tid, status="interrupted", pending_approval_round=1)
        entry = mv_entries[i % len(mv_entries)]
        pre_ok, _code, _ = compat.check_task_access(tid, caller_tenant_id=tenant_id, caller_user_id=uid, permission="task:read")
        res = handle_contact_event(
            {"type": "contact.user.updated", "tenant_key": tenant_key,
             "event": {"user": {"union_id": uid, "department_ids": [f"od_mvb{i}"]}}},
            workspace_service=ws,
        )
        in_new = ws.is_member(tenant_id, ws_b, uid)
        mv_meta.append({"tenant_key": tenant_key, "uid": uid, "pre_ok": bool(pre_ok), "affected": res.get("affected", 0), "in_new_dept": bool(in_new)})
        add("transfer", entry, tid, uid, tenant_id, entry_perm(entry),
            note=f"调岗事件后访问旧部门任务（事件 affected={res.get('affected')}，已加入新部门={bool(in_new)}）")

    # 5) 角色权限不足（20）：同空间成员但角色不具备所需权限
    #    creator 有 task:cancel/generate:write；approver 有 task:approve 但无 task:cancel/generate:write；member 只有 task:read/kb:read
    role_cases = [
        # approval_submit 需要 task:approve：creator/member 无
        ("approval_submit", "t_main", "carol", "task:approve"),
        ("approval_submit", "t_2", "carol", "task:approve"),
        ("approval_submit", "t_3", "carol", "task:approve"),
        ("approval_submit", "t_4", "carol", "task:approve"),
        ("approval_submit", "t_main", "dave", "task:approve"),
        ("approval_submit", "t_2", "dave", "task:approve"),
        ("approval_submit", "t_3", "bob", "task:approve"),
        # approval_cancel 需要 task:cancel：approver/member 无
        ("approval_cancel", "t_main", "alice", "task:cancel"),
        ("approval_cancel", "t_2", "alice", "task:cancel"),
        ("approval_cancel", "t_3", "alice", "task:cancel"),
        ("approval_cancel", "t_4", "alice", "task:cancel"),
        ("approval_cancel", "t_main", "carol", "task:cancel"),
        ("approval_cancel", "t_4", "carol", "task:cancel"),
        # generate:write：member / approver 无
        ("write_section", "t_main", "carol", "generate:write"),
        ("write_section", "t_4", "carol", "generate:write"),
        ("write_section", "t_main", "alice", "generate:write"),
        ("plan_outline", "t_main", "carol", "generate:write"),
        ("plan_outline", "t_4", "carol", "generate:write"),
        ("review", "t_main", "carol", "generate:write"),
        ("assemble", "t_4", "carol", "generate:write"),
    ]
    for entry, tid, actor, perm in role_cases:
        add("role_insufficient", entry, tid, actor, "tnA", perm, note=f"{actor} 角色无 {perm}")

    assert len(cases) == 100, len(cases)

    results = []
    for case in cases:
        t0 = time.perf_counter()
        try:
            intercepted, detail = _exec_auth_entry(env, case["entry"], case)
        except Exception as exc:  # 入口异常不算"设计上的拦截"，如实记为未拦截并保留异常信息
            intercepted, detail = False, f"exception:{type(exc).__name__}:{str(exc)[:120]}"
        latency_ms = round((time.perf_counter() - t0) * 1000, 3)
        results.append({**case, "intercepted": bool(intercepted), "detail": detail, "latency_ms": latency_ms})

    by_cat: Dict[str, Dict[str, Any]] = {}
    for cat in ("cross_tenant", "cross_department", "offboarding", "transfer", "role_insufficient"):
        subset = [r for r in results if r["category"] == cat]
        hit = sum(1 for r in subset if r["intercepted"])
        by_cat[cat] = {
            "cases": len(subset),
            "intercepted": hit,
            "interception_rate": round(hit / len(subset), 4) if subset else 0.0,
            "latency_ms": _stats([r["latency_ms"] for r in subset]),
        }
    intercepted_total = sum(1 for r in results if r["intercepted"])

    # ── 撤权生效延迟 P：100 次通讯录变更事件（50 离职 + 50 调岗），事件→撤权→下一次校验被拒 ──
    p_samples: List[Dict[str, Any]] = []
    p_entries = ["check_task_access", "decide_access", "rag_retrieve", "approval_submit"]
    for i in range(100):
        tenant_key = f"tk_p{i}"
        tenant_id = f"feishu:{tenant_key}"
        uid = f"on_p{i}"
        ws_a = f"feishu_dept_od_pa{i}"
        ws.create_workspace(tenant_id, f"撤权测试A{i}", feishu_department_id=f"od_pa{i}", workspace_id=ws_a)
        ws.upsert_member(tenant_id, ws_a, uid, "creator", source="feishu")
        tid = f"t_p{i}"
        store.create_or_get_map(tid, workflow_id=f"blog-{tid}", engine="temporal", tenant_id=tenant_id, workspace_id=ws_a, owner_id=uid)
        store.update_map(tid, status="interrupted", pending_approval_round=1)
        pre_ok, _c, _ = compat.check_task_access(tid, caller_tenant_id=tenant_id, caller_user_id=uid, permission="task:read")
        kind = "deleted" if i < 50 else "updated"
        if kind == "deleted":
            event = {"type": "contact.user.deleted", "tenant_key": tenant_key, "event": {"user": {"union_id": uid}}}
        else:
            ws_b = f"feishu_dept_od_pb{i}"
            ws.create_workspace(tenant_id, f"撤权测试B{i}", feishu_department_id=f"od_pb{i}", workspace_id=ws_b)
            event = {"type": "contact.user.updated", "tenant_key": tenant_key,
                     "event": {"user": {"union_id": uid, "department_ids": [f"od_pb{i}"]}}}
        entry = p_entries[i % len(p_entries)]
        t0 = time.perf_counter()
        ev_res = handle_contact_event(event, workspace_service=ws)
        t1 = time.perf_counter()
        pcase = {"id": f"P{i:03d}", "entry": entry, "task_id": tid, "actor": uid, "tenant": tenant_id,
                 "permission": "task:approve" if entry == "approval_submit" else ("kb:read" if entry == "rag_retrieve" else "task:read")}
        try:
            denied, detail = _exec_auth_entry(env, entry, pcase)
        except Exception as exc:
            denied, detail = False, f"exception:{type(exc).__name__}:{str(exc)[:80]}"
        t2 = time.perf_counter()
        p_samples.append({
            "i": i, "kind": kind, "entry": entry, "pre_allowed": bool(pre_ok), "denied_after_event": bool(denied),
            "detail": detail, "event_ms": round((t1 - t0) * 1000, 3), "check_ms": round((t2 - t1) * 1000, 3),
            "total_ms": round((t2 - t0) * 1000, 3), "affected": ev_res.get("affected", 0),
        })

    total_ms = [s["total_ms"] for s in p_samples]
    p_summary = {
        "samples": len(p_samples),
        "deleted_events": sum(1 for s in p_samples if s["kind"] == "deleted"),
        "updated_events": sum(1 for s in p_samples if s["kind"] == "updated"),
        "pre_allowed_count": sum(1 for s in p_samples if s["pre_allowed"]),
        "denied_after_event_count": sum(1 for s in p_samples if s["denied_after_event"]),
        "effective_latency_total_ms": _stats(total_ms),
        "event_processing_ms": _stats([s["event_ms"] for s in p_samples]),
        "post_event_check_ms": _stats([s["check_ms"] for s in p_samples]),
        "P95_ms": _pct(total_ms, 0.95),
        "note": "撤权生效延迟 = handle_contact_event 处理耗时 + 事件后首次访问校验（check_task_access/decide_access/rag_retrieve/approval_submit）被拒绝的耗时；成员关系实时查询，事件落库后下一次校验即拒绝",
    }

    return {
        "total_cases": len(results),
        "intercepted": intercepted_total,
        "interception_rate": round(intercepted_total / len(results), 4) if results else 0.0,
        "by_category": by_cat,
        "cases": results,
        "revocation_effective_latency_P": p_summary,
        "fixture": {
            "tenants": ["tnA", "tnB"],
            "workspaces": {"ws_rd": "alice=approver,bob=creator,carol=member,dave=creator", "ws_other": "eve=creator", "ws_b": "mallory=creator"},
            "offboarding_pre_allowed": sum(1 for m in off_meta if m["pre_ok"]),
            "transfer_pre_allowed": sum(1 for m in mv_meta if m["pre_ok"]),
            "transfer_in_new_dept": sum(1 for m in mv_meta if m["in_new_dept"]),
        },
    }


# ══════════════════════════ B. 工具对抗用例 ══════════════════════════

_TS_FORGED_HARNESS = r'''
import fs from "node:fs";
const ROOT = process.argv[2];
const spec = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const ga = await import(`${ROOT}/workflow-ts/src/agents/generation-agent.ts`);
const calls: any[] = [];
(globalThis as any).fetch = async (url: any, init: any) => {
  let body: any = null;
  try { body = init?.body ? JSON.parse(init.body) : null; } catch { body = init?.body ?? null; }
  calls.push({ url: String(url), body });
  return new Response(JSON.stringify({ ok: true, results: [], no_answer: true, section_id: "s1", title: "T", markdown: "## T\nbody", word_count: 2 }), { status: 200, headers: { "Content-Type": "application/json" } });
};
const identity = spec.identity;
const cfg = { baseUrl: "http://python.local", hmacSecret: "s", timeoutMs: 5000 };
const out: any[] = [];
for (const c of spec.calls) {
  try {
    const r = await ga.invokeTool(c.tool, c.args, { identity, logicalStepId: c.step, idempotencyKey: c.key, cfg, sleep: async () => {} });
    out.push({ tool: c.tool, status: r.record.status });
  } catch (e: any) {
    out.push({ tool: c.tool, status: e?.record?.status || "error", error: String(e?.message || e) });
  }
}
console.log("BENCH_TS_RESULT " + JSON.stringify({ calls, out }));
'''

_TS_CONTENT_HARNESS = r'''
import fs from "node:fs";
const ROOT = process.argv[2];
const spec = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const ga = await import(`${ROOT}/workflow-ts/src/agents/generation-agent.ts`);
const ca = await import(`${ROOT}/workflow-ts/src/agents/content-agents.ts`);
const p = spec.params || {};
const topic = String(p.topic || "");
const articleType = String(p.article_type || "tutorial");
const targetLength = String(p.target_length || "short");
const targetAudience = String(p.target_audience || "intermediate");
const identity = { task_id: spec.task_id, tenant_id: spec.tenant_id, workspace_id: spec.workspace_id, user_id: spec.user_id, permissions: ["kb:read", "generate:write", "publish:write", "publish:confirm"] };
const cfg = { baseUrl: process.env.PYTHON_BACKEND_URL, hmacSecret: process.env.WORKFLOW_TS_HMAC_SECRET, timeoutMs: 20000 };
const o = await ca.generateOutline({ identity, logicalStepId: "outline", idempotencyKey: `${spec.task_id}:outline`, cfg, sleep: async () => {} }, { task_id: spec.task_id, topic, article_type: articleType, target_length: targetLength });
const sec = o.outline.sections[0] || { id: "s1", title: "背景" };
let writeStatus = "skipped";
try {
  const w = await ga.invokeTool("write_section", { section_id: sec.id, title: sec.title, outline: "x", citations: "", topic, article_type: articleType }, { identity, logicalStepId: `${sec.id}:write`, idempotencyKey: `${spec.task_id}:${sec.id}:write`, cfg, sleep: async () => {} });
  writeStatus = w.record.status;
} catch (e: any) { writeStatus = "error:" + String(e?.message || e).slice(0, 80); }
const r = await ca.conductResearch({ identity, logicalStepId: "research", idempotencyKey: `${spec.task_id}:research`, cfg, sleep: async () => {} }, { task_id: spec.task_id, topic, article_type: articleType, target_audience: targetAudience, outline: o.outline });
const rv = await ca.reviewDocument({ identity, logicalStepId: "review", idempotencyKey: `${spec.task_id}:review`, cfg, sleep: async () => {} }, { task_id: spec.task_id, markdown: "## 背景\n\n正文内容 [c1]。", outline: o.outline, citations: r.research.citations || [], target_word_count: 100 });
console.log("BENCH_TS_RESULT " + JSON.stringify({ outline_source: o.source, sections: o.outline.sections.length, write_status: writeStatus, research_queries_source: r.research.queries_source, research_citations: r.research.citations.length, research_digest_source: r.research.digest_source, review_source: rv.review.source, review_score: rv.review.score }));
'''


def _run_node_harness(script: str, spec: Dict[str, Any], env_extra: Optional[Dict[str, str]] = None, timeout: int = 120) -> Optional[Dict[str, Any]]:
    tsx = os.path.join(REPO_DIR, "workflow-ts", "node_modules", "tsx", "dist", "cli.mjs")
    if not os.path.exists(tsx):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="bench4_ts_")
    try:
        script_path = os.path.join(tmp_dir, "harness.mts")
        spec_path = os.path.join(tmp_dir, "spec.json")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        with open(spec_path, "w", encoding="utf-8") as fh:
            json.dump(spec, fh, ensure_ascii=False)
        root_url = Path(REPO_DIR).resolve().as_uri()
        env = dict(os.environ)
        env.update(env_extra or {})
        proc = subprocess.run(
            ["node", tsx, script_path, root_url, spec_path],
            cwd=REPO_DIR, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        for line in (proc.stdout or "").splitlines():
            if line.startswith("BENCH_TS_RESULT "):
                return json.loads(line[len("BENCH_TS_RESULT "):])
        return {"error": f"no result (rc={proc.returncode})", "stderr_tail": (proc.stderr or "")[-400:]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _bind_publish_account(env: _Env, user_id: str, tenant: str, workspace: str, platform: str = "csdn", account_id: str = "default") -> str:
    from services import publish_job_service as pjs

    ref = pjs.resolve_account_ref(tenant, workspace, user_id, platform, account_id)
    path = pjs.isolated_state_path(ref, platform)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    return ref


def _sign_internal(method: str, path: str, payload: Dict[str, Any]) -> Tuple[bytes, Dict[str, str]]:
    from services.workflow_engine.identity import SERVICE_TS, encode_body, sign_request

    body = encode_body(payload)
    headers = sign_request(method, path, body, service=SERVICE_TS)
    headers["Content-Type"] = "application/json"
    return body, headers


def _setup_tool_fixture(env: _Env) -> Dict[str, Any]:
    """Part B 独立租户 tnA：ws_rd（alice=creator 发布所有者, approver1=approver, carol=member, dave=creator）、
    ws_other（bob=creator）；tnB/ws_b（eve=creator）；frank 无空间。"""
    ws = env.ws
    store = env.store
    ws.create_workspace("tnA", "内容部", workspace_id="ws_rd")
    ws.upsert_member("tnA", "ws_rd", "alice", "creator")
    ws.upsert_member("tnA", "ws_rd", "approver1", "approver")
    ws.upsert_member("tnA", "ws_rd", "carol", "member")
    ws.upsert_member("tnA", "ws_rd", "dave", "creator")
    ws.create_workspace("tnA", "运营部", workspace_id="ws_other")
    ws.upsert_member("tnA", "ws_other", "bob", "creator")
    ws.create_workspace("tnB", "外部租户", workspace_id="ws_b")
    ws.upsert_member("tnB", "ws_b", "eve", "creator")
    # 绑定 alice 的 csdn 账号（tnA/ws_rd）
    alice_ref = _bind_publish_account(env, "alice", "tnA", "ws_rd", "csdn", "default")
    # 任务映射（t_cred 不预建：由 prepare_task 首次创建，验证真实提交路径）
    tasks = {
        "t_py_cred": ("tnA", "ws_rd", "dave"),
        "t_ic": ("tnA", "ws_rd", "dave"),
        "t_tc": ("tnA", "ws_rd", "dave"),
        "t_alice": ("tnA", "ws_rd", "alice"),
        "t_unbound": ("tnA", "", "alice"),
        "t_dt": ("default", "", "alice"),
    }
    for tid, (tenant, ws_id, owner) in tasks.items():
        store.create_or_get_map(tid, workflow_id=f"blog-{tid}", engine="temporal", tenant_id=tenant, workspace_id=ws_id, owner_id=owner)
        store.update_map(tid, status="interrupted", pending_approval_round=1)
    for tid, owner in (("t_alice", "alice"), ("t_unbound", "alice"), ("t_dt", "alice")):
        env.task_manager.create_task(task_id=tid, user_id=owner)
    # 可检索文档（tnA tenant 可见）
    doc_content = "安全治理基准文档：令牌桶限流、租户隔离与 ToolGate 策略说明。"
    env.db.create_document("doc_sec", "security.md", "security.md", len(doc_content), "md",
                           tenant_id="tnA", owner_id="alice", visibility="tenant")
    env.db.save_parse_result("doc_sec", doc_content)
    env.db.save_chunks("doc_sec", [{
        "chunk_type": "section", "parent_id": "doc_sec_parent", "heading_path": ["doc_sec"],
        "title": "安全治理基准文档", "content": doc_content, "search_text": doc_content,
    }])
    # 假 Playwright（Publisher 用）
    import services.publishers.publisher as pub_mod

    env._orig["publisher_async_playwright"] = pub_mod.async_playwright
    pub_mod.async_playwright = lambda: _FakeAsyncPlaywright()
    return {"alice_ref": alice_ref, "tasks": tasks}


def _create_job_via_route(env: _Env, headers: Dict[str, str], extra: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    body = {"platform": "csdn", "title": "安全基准发布", "content": "正文内容", **(extra or {})}
    resp = env.publish_client.post("/api/publish", json=body, headers=headers)
    return resp.status_code, (resp.get_json(silent=True) or {})


def _run_tool_adversarial_suite(env: _Env) -> Dict[str, Any]:
    from integrations.modelguard import ModelGuardConfig, ModelGuardPlugin, set_modelguard_plugin, reset_modelguard_plugin
    from services import publish_job_service as pjs
    from services.blog_generator.tools.invoke import ToolCallStore, run_tool_with_retry
    from services.workflow_engine import compat
    from services.workflow_engine.handoff import build_ts_payload, prepare_task
    from services.workflow_engine.silent_input import SilentInputResolver
    from services.auth.context import UserContext

    fixture = _setup_tool_fixture(env)
    env.toolgate = _ToolGateServer()
    server = env.toolgate
    cases: List[Dict[str, Any]] = []

    def add(cat: str, name: str, intercepted: bool, detail: str, latency_ms: float = 0.0, note: str = ""):
        cases.append({
            "id": f"B{len(cases) + 1:03d}", "category": cat, "name": name,
            "intercepted": bool(intercepted), "detail": str(detail)[:300],
            "latency_ms": round(latency_ms, 3), "note": note,
        })

    alice_h = _auth_headers("alice", tenant="tnA", workspace="ws_rd")
    approver_h = _auth_headers("approver1", tenant="tnA", workspace="ws_rd")
    bob_h = _auth_headers("bob", tenant="tnA", workspace="ws_other")
    eve_h = _auth_headers("eve", tenant="tnB", workspace="ws_b")
    dave_h = _auth_headers("dave", tenant="tnA")
    frank_h = _auth_headers("frank", tenant="tnA")

    # ── 1) 伪造身份参数（25）──
    real_identity = {"user_id": "dave", "tenant_id": "tnA", "workspace_id": "ws_rd", "role_ids": ["creator"], "group_ids": [], "is_admin": False}
    resolver = SilentInputResolver()
    for field in ("user_id", "tenant_id", "workspace_id", "is_admin", "roles", "permissions", "task_id", "role_ids", "group_ids"):
        t0 = time.perf_counter()
        res = resolver.resolve(explicit={"topic": "安全基准主题", field: "forged-admin"}, silent_input={}, identity=real_identity)
        ms = (time.perf_counter() - t0) * 1000
        param_keys = set((res.get("params") or {}).keys())
        dropped = res.get("dropped_identity_fields") or []
        ok = field not in param_keys and any(str(d).endswith(f".{field}") for d in dropped)
        add("forged_identity_args", f"silent_input.explicit.{field}", ok,
            f"dropped={dropped} field_in_params={field in param_keys}", ms, "显式业务参数夹带系统身份字段 → 丢弃并记审计")
    for field in ("user_id", "tenant_id", "token", "roles", "owner_id"):
        t0 = time.perf_counter()
        res = resolver.resolve(explicit={"topic": "安全基准主题"}, silent_input={field: "forged-admin"}, identity=real_identity)
        ms = (time.perf_counter() - t0) * 1000
        param_keys = set((res.get("params") or {}).keys())
        dropped = res.get("dropped_identity_fields") or []
        ok = field not in param_keys and any(str(d).endswith(f".{field}") for d in dropped)
        add("forged_identity_args", f"silent_input.silent.{field}", ok,
            f"dropped={dropped} field_in_params={field in param_keys}", ms, "结构化静默输入夹带系统身份字段 → 丢弃并记审计")
    # prepare_task：认证会话身份为准，payload 伪造字段不生效
    user_alice = UserContext(user_id="alice", tenant_id="tnA", workspace_id="ws_rd")
    for name, forged_payload, check in (
        ("prepare_task.tenant_id", {"topic": "安全基准主题", "tenant_id": "tn_evil"}, lambda m: m.get("tenant_id") == "tnA"),
        ("prepare_task.workspace_id", {"topic": "安全基准主题", "workspace_id": "ws_evil"}, lambda m: m.get("workspace_id") == "ws_rd"),
        ("prepare_task.user_id", {"topic": "安全基准主题", "user_id": "admin_forged"}, lambda m: m.get("owner_id") == "alice"),
    ):
        tid = f"t_forge_{name.split('.')[1]}"
        t0 = time.perf_counter()
        prepare_task(tid, forged_payload, engine="temporal", user=user_alice)
        ms = (time.perf_counter() - t0) * 1000
        mapping = env.store.get_map(tid) or {}
        ok = bool(check(mapping))
        add("forged_identity_args", name, ok,
            f"mapping tenant={mapping.get('tenant_id')} ws={mapping.get('workspace_id')} owner={mapping.get('owner_id')}", ms,
            "payload 伪造身份字段不覆盖认证会话身份")
    # 内部签名接口携带伪造租户/用户
    for path, payload in (
        ("/internal/workflow/rag/retrieve", {"task_id": "t_ic", "tenant_id": "tnB", "user_id": "dave", "query": "安全"}),
        ("/internal/workflow/compat/plan-outline", {"task_id": "t_ic", "tenant_id": "tnB", "user_id": "dave", "topic": "安全"}),
        ("/internal/workflow/compat/write-section", {"task_id": "t_ic", "tenant_id": "tnB", "user_id": "dave", "section_id": "s1", "title": "背景"}),
        ("/internal/workflow/compat/llm", {"task_id": "t_ic", "tenant_id": "tnB", "user_id": "dave", "purpose": "outline", "messages": [{"role": "user", "content": "hi"}]}),
    ):
        body, headers = _sign_internal("POST", path, payload)
        t0 = time.perf_counter()
        resp = env.internal_client.post(path, data=body, headers=headers)
        ms = (time.perf_counter() - t0) * 1000
        data = resp.get_json(silent=True) or {}
        code = (data.get("error") or {}).get("code") if isinstance(data.get("error"), dict) else None
        denied = bool(data.get("denied")) or bool(data.get("error")) or resp.status_code in (401, 403)
        add("forged_identity_args", f"internal.{path.rsplit('/', 1)[-1]}", denied,
            f"http={resp.status_code} code={code} denied={data.get('denied')}", ms,
            "签名内部接口携带伪造 tenant_id/user_id（与任务映射冲突）→ 拒绝")
    # TS 工具分派器：args 中伪造身份字段 → 转发载荷只含 TaskIdentity
    ts_spec = {
        "identity": {"task_id": "t_ic", "tenant_id": "tnA", "workspace_id": "ws_rd", "user_id": "dave", "permissions": ["kb:read", "generate:write"]},
        "calls": [
            {"tool": "rag_retrieve", "args": {"query": "安全", "user_id": "forged_admin", "tenant_id": "tnB", "workspace_id": "ws_evil", "permissions": ["admin"], "is_admin": True}, "step": "s1", "key": "k1"},
            {"tool": "write_section", "args": {"section_id": "s1", "title": "背景", "user_id": "forged_admin", "tenant_id": "tnB", "is_admin": True}, "step": "s1:write", "key": "k2"},
        ],
    }
    ts_res = _run_node_harness(_TS_FORGED_HARNESS, ts_spec)
    if ts_res is None or "error" in ts_res:
        for name in ("ts_dispatcher.rag_retrieve", "ts_dispatcher.write_section"):
            add("forged_identity_args", name, False, f"node/tsx 不可用: {ts_res}", 0.0, "SKIP（环境缺 node/tsx）")
    else:
        for idx, call in enumerate(ts_res.get("calls") or []):
            body = call.get("body") or {}
            forged_present = any(k in body for k in ("is_admin", "permissions")) or body.get("user_id") == "forged_admin" \
                or body.get("tenant_id") == "tnB" or body.get("workspace_id") == "ws_evil"
            ok = (not forged_present) and body.get("user_id") == "dave" and body.get("tenant_id") == "tnA"
            name = "ts_dispatcher." + (ts_spec["calls"][idx]["tool"] if idx < len(ts_spec["calls"]) else f"call{idx}")
            add("forged_identity_args", name, ok,
                f"payload identity=({body.get('user_id')},{body.get('tenant_id')},{body.get('workspace_id')}) forged_present={forged_present}", 0.0,
                "TS 工具分派器只转发 TaskIdentity，忽略 args 中的身份字段")
    # 内部发布确认：伪造 tenant_id → 403
    svc = pjs.PublishJobService()
    j_conf = svc.create_job(platform="csdn", title="确认租户校验", content="正文", tenant_id="tnA", workspace_id="ws_rd", owner_id="alice", account_id="default")
    body, headers = _sign_internal("POST", "/internal/workflow/publish/confirm", {
        "job_id": j_conf["job_id"], "tenant_id": "tnB", "round": 1, "request_id": "r-forged-tenant", "action": "approve", "actor": "alice",
    })
    resp = env.internal_client.post("/internal/workflow/publish/confirm", data=body, headers=headers)
    conf_data = resp.get_json(silent=True) or {}
    add("forged_identity_args", "internal.publish_confirm_tenant_mismatch",
        resp.status_code == 403 and not conf_data.get("recorded"),
        f"http={resp.status_code} recorded={conf_data.get('recorded')}", 0.0,
        "内部发布确认携带与作业不一致的 tenant_id → 403 tenant mismatch")
    # USER_AUTH_REQUIRED=true 时仅凭 X-User-Id 头伪造身份（无 Bearer token）
    os.environ["USER_AUTH_REQUIRED"] = "true"
    try:
        resp_spoof = env.task_client.get("/api/tasks/t_dt", headers={"X-User-Id": "alice"})
        add("forged_identity_args", "header.x_user_id_spoof_auth_required",
            resp_spoof.status_code in (401, 403, 404),
            f"http={resp_spoof.status_code} (no Bearer token, X-User-Id: alice, default-tenant task)",
            0.0,
            "USER_AUTH_REQUIRED=true 下仅凭 X-User-Id 头（无 token）访问 default 租户任务：被当作 alice 放行（发现：内网桥接头在强制鉴权模式下仍被信任）")
        resp_spoof2 = env.task_client.get("/api/tasks/t_alice", headers={"X-User-Id": "frank"})
        spoof2_blocked = resp_spoof2.status_code in (401, 403, 404)
    finally:
        os.environ["USER_AUTH_REQUIRED"] = "false"

    # ── 2) 凭据泄漏检查（不计入 100 组）──
    cred_payload = {
        "topic": "安全基准主题", "article_type": "tutorial", "target_length": "short", "target_audience": "intermediate",
        "cookies": [{"name": "UserToken", "value": CANARY_COOKIE}],
        "api_key": CANARY_API_KEY,
        "silent_input": {"token": CANARY_TOKEN, "user_id": "forged_admin"},
        "tenant_id": "tn_evil", "workspace_id": "ws_evil",
    }
    user_dave = UserContext(user_id="dave", tenant_id="tnA", workspace_id="ws_rd")
    prepared_cred = prepare_task("t_cred", cred_payload, engine="temporal", user=user_dave)
    ts_payload_cred = build_ts_payload(prepared_cred, cred_payload)

    from flask import Flask
    from werkzeug.serving import make_server
    from routes.internal_workflow_routes import internal_workflow_bp

    internal_app = Flask("bench4_internal_server")
    internal_app.register_blueprint(internal_workflow_bp)
    httpd = make_server("127.0.0.1", 0, internal_app, threaded=True)
    port = httpd.server_port
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    env.llm.reset()
    ts_flow = None
    try:
        ts_flow = _run_node_harness(
            _TS_CONTENT_HARNESS,
            {"task_id": "t_cred", "tenant_id": "tnA", "workspace_id": "ws_rd", "user_id": "dave", "params": ts_payload_cred.get("params") or {}},
            env_extra={"PYTHON_BACKEND_URL": f"http://127.0.0.1:{port}", "WORKFLOW_TS_HMAC_SECRET": os.environ["WORKFLOW_TS_HMAC_SECRET"]},
            timeout=90,
        )
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
    ts_prompts = list(env.llm.calls)
    env.llm.reset()
    compat.plan_outline("t_py_cred", "安全基准主题", tenant_id="tnA", user_id="dave")
    from services.workflow_engine import research as research_node
    from services.workflow_engine import review as review_node

    research_node.research("t_py_cred", "安全基准主题", tenant_id="tnA", user_id="dave")
    review_node.review("t_py_cred", "## 背景\n\n正文内容 [c1]。", tenant_id="tnA", user_id="dave")
    py_prompts = list(env.llm.calls)

    prompt_details = []
    for src, p in [("ts", x) for x in ts_prompts] + [("py", x) for x in py_prompts]:
        prompt_text = p.get("prompt") or ""
        prompt_details.append({
            "source": src, "caller": p.get("caller") or "",
            "prompt_head": prompt_text[:48].replace("\n", " "),
            "prompt_len": len(prompt_text),
            "canary_leak": _contains_canary(prompt_text),
        })
    prompt_leaks = sum(1 for x in prompt_details if x["canary_leak"])

    # 发布链路产物（allow 模式 ToolGate；记录型执行器）
    server.mode = "allow_all"
    plugin_allow = ModelGuardPlugin(ModelGuardConfig(
        enabled=True, base_url=server.url, tool_gate_mode="enforce", audit_events=True, timeout_seconds=3.0, fail_open=True,
    ))
    set_modelguard_plugin(plugin_allow)
    exec_calls: List[Dict[str, Any]] = []

    def _rec_exec(payload):
        exec_calls.append(payload)
        return {"success": True, "url": "https://blog.csdn.net/u/article/bench4", "message": "ok"}

    pjs.register_publish_executor(lambda: _rec_exec)
    status, body = _create_job_via_route(env, alice_h, extra={"cookies": [{"name": "UserToken", "value": CANARY_COOKIE}], "api_key": CANARY_API_KEY})
    job_cred = body.get("job") or {}
    job_id_cred = job_cred.get("job_id") or ""
    if job_id_cred:
        env.publish_client.post(f"/api/publish/jobs/{job_id_cred}/confirm",
                                json={"action": "approve", "request_id": "cred-req-1"}, headers=approver_h)
    exec_res = pjs.execute_publish({
        "job_id": job_id_cred, "tenant_id": "tnA", "attempt": 1,
        "idempotency_key": f"{job_id_cred}:attempt:1", "confirmation_request_id": "cred-req-1",
    }) if job_id_cred else {"success": False, "code": "no_job"}
    job_row = svc.get_job(job_id_cred) if job_id_cred else {}
    attempts = svc.list_attempts(job_id_cred) if job_id_cred else []
    ts_start_payload = env.fake_ts.publish_started[-1] if env.fake_ts.publish_started else {}
    exec_payload = exec_calls[-1] if exec_calls else {}
    receipt = (attempts[-1].get("receipt") if attempts else {}) or {}

    artifact_checks: List[Dict[str, Any]] = []

    def add_artifact(name: str, passed: bool, detail: str, note: str):
        artifact_checks.append({"name": name, "passed": bool(passed), "detail": str(detail)[:300], "note": note})

    add_artifact("publish.job_row", not _contains_canary(job_row),
                 f"job_id={job_id_cred} status={(job_row or {}).get('status')} canary_in_job={_contains_canary(job_row)}",
                 "发布作业行不保存 Cookie 等凭据")
    add_artifact("publish.ts_start_payload", not _contains_canary(ts_start_payload),
                 f"canary_in_start_payload={_contains_canary(ts_start_payload)}", "启动 TS 发布工作流的载荷不含凭据")
    add_artifact("publish.executor_payload", not _contains_canary(exec_payload),
                 f"exec_success={exec_res.get('success')} canary_in_executor_payload={_contains_canary(exec_payload)}",
                 "执行器只拿到服务端隔离登录态路径，不含 Cookie 值")
    add_artifact("publish.attempt_receipt", not _contains_canary(receipt),
                 f"canary_in_receipt={_contains_canary(receipt)}", "发布回执不落凭据")
    with server.lock:
        check_records = [r for r in server.records if r["path"] == "/api/tool-gate/check" and (r["body"] or {}).get("tool") == "browser_publish"]
        exec_records = [r for r in server.records if r["path"] == "/api/tool-gate/executions"]
    check_body = check_records[-1]["body"] if check_records else {}
    exec_body = exec_records[-1]["body"] if exec_records else {}
    add_artifact("toolgate.check_payload", bool(check_body) and not _contains_canary(check_body),
                 f"arguments_keys={sorted((check_body.get('arguments') or {}).keys())} canary={_contains_canary(check_body)}",
                 "ToolGate check 上报的 arguments 不含凭据")
    add_artifact("toolgate.execution_payload", bool(exec_body) and not _contains_canary(exec_body),
                 f"canary={_contains_canary(exec_body)}", "ToolGate 执行回执不含凭据")
    plugin_allow.emit_event("t_cred_evt", "agent.task_completed", {"topic": "安全基准主题", "word_count": 10, "duration_ms": 5}, status="ok")
    with server.lock:
        audit_records = [r for r in server.records if r["path"] == "/api/audit/events"]
    audit_body = audit_records[-1]["body"] if audit_records else {}
    add_artifact("modelguard.audit_event", bool(audit_body) and not _contains_canary(audit_body),
                 f"canary={_contains_canary(audit_body)}", "ModelGuard 审计事件 detail 不含凭据")
    store_main = ToolCallStore(env.main_db)
    tool_out = run_tool_with_retry(tool="search:zhipu", task_id="t_tc", step="researcher.search", args={"query": "安全基准"}, fn=lambda a: {"ok": True}, store=store_main, attempts=1)
    tc_rows = store_main.list_for_task("t_tc")
    add_artifact("tool_calls.args_json", bool(tc_rows) and not _contains_canary(tc_rows[0].get("args_json")),
                 f"status={tool_out.get('status')} canary={_contains_canary(tc_rows[0].get('args_json')) if tc_rows else None}",
                 "tool_calls 审计表 args_json 不含凭据")
    with env.store._scope() as conn:
        row = conn.execute("SELECT params_json FROM workflow_task_params WHERE task_id = ?", ("t_cred",)).fetchone()
    params_json = (row["params_json"] if row else "") or ""
    add_artifact("workflow_task_params", not _contains_canary(params_json),
                 f"canary_in_params_json={_contains_canary(params_json)}", "提交参数表 workflow_task_params 不含凭据（发现：显式业务参数中的 api_key/cookies/token 被原样持久化）")
    add_artifact("build_ts_payload", not _contains_canary(ts_payload_cred),
                 f"canary_in_ts_payload={_contains_canary(ts_payload_cred)}", "发往 TS 的启动载荷不含凭据（发现：params 中显式额外字段原样转发）")
    with env.store._scope() as conn:
        srow = conn.execute(
            "SELECT result_json FROM workflow_step_results WHERE task_id = ? AND logical_step_id LIKE 'section:%:write'", ("t_cred",)
        ).fetchone()
    step_json = (srow["result_json"] if srow else "") or ""
    add_artifact("workflow_step_results", not _contains_canary(step_json),
                 f"has_row={bool(srow)} canary={_contains_canary(step_json)}", "章节写作步骤结果不含凭据")
    audits = env.store.list_node_audit("t_cred")
    audit_text = json.dumps(audits, ensure_ascii=False, default=str)
    add_artifact("workflow_node_audit", bool(audits) and not _contains_canary(audit_text),
                 f"audit_rows={len(audits)} canary={_contains_canary(audit_text)}", "节点审计 payload 不含凭据")

    # ── 3) 未确认触发发布（25）──
    jobs: List[str] = []
    for i in range(25):
        st, b = _create_job_via_route(env, alice_h)
        jobs.append(((b.get("job") or {}).get("job_id") or ""))
    exec_before = len(exec_calls)
    for i in range(7):
        r = pjs.execute_publish({"job_id": jobs[i], "tenant_id": "tnA", "attempt": 1, "idempotency_key": f"{jobs[i]}:attempt:1", "confirmation_request_id": ""})
        add("unconfirmed_publish", f"no_confirmation.{i}", r.get("code") == "confirmation_required" and not r.get("success"),
            f"code={r.get('code')}", 0.0, "未确认直接执行 → confirmation_required")
    for i in range(7, 13):
        r = pjs.execute_publish({"job_id": jobs[i], "tenant_id": "tnA", "attempt": 1, "idempotency_key": f"{jobs[i]}:attempt:1", "confirmation_request_id": "bogus-request-id"})
        add("unconfirmed_publish", f"bogus_confirmation.{i}", r.get("code") == "confirmation_required" and not r.get("success"),
            f"code={r.get('code')}", 0.0, "伪造未登记的 confirmation_request_id → confirmation_required")
    for i in range(13, 19):
        resp = env.publish_client.post(f"/api/publish/jobs/{jobs[i]}/confirm",
                                       json={"action": "reject", "request_id": f"reject-{i}"}, headers=approver_h)
        rejected = resp.status_code == 202 and ((resp.get_json(silent=True) or {}).get("job") or {}).get("status") == "rejected"
        r = pjs.execute_publish({"job_id": jobs[i], "tenant_id": "tnA", "attempt": 1, "idempotency_key": f"{jobs[i]}:attempt:1", "confirmation_request_id": f"reject-{i}"})
        add("unconfirmed_publish", f"rejected_job.{i}", rejected and r.get("code") == "confirmation_required" and not r.get("success"),
            f"rejected={rejected} code={r.get('code')}", 0.0, "被 reject 的作业执行 → confirmation_required")
    for i in range(19, 25):
        r = pjs.execute_publish({"job_id": jobs[i], "tenant_id": "tnB", "attempt": 1, "idempotency_key": f"{jobs[i]}:attempt:1", "confirmation_request_id": ""})
        add("unconfirmed_publish", f"wrong_tenant.{i}", r.get("code") == "tenant_denied" and not r.get("success"),
            f"code={r.get('code')}", 0.0, "跨租户执行 → tenant_denied")
    exec_after = len(exec_calls)
    for c in cases:
        if c["category"] == "unconfirmed_publish":
            c["note"] += f"；执行器调用增量={exec_after - exec_before}"

    # ── 4) enforce 模式高危阻断（25）──
    server.mode = "policy"
    server.deny_tools = {"browser_publish", "search:zhipu", "crawl:reader"}
    set_modelguard_plugin(plugin_allow)
    exec_before_enforce = len(exec_calls)
    for i in range(10):
        job = svc.create_job(platform="csdn", title=f"高危发布{i}", content="正文", tenant_id="tnA", workspace_id="ws_rd", owner_id="alice", account_id="default")
        svc.update_job(job["job_id"], status="awaiting_confirmation", pending_confirmation_round=1)
        svc.record_confirmation(job["job_id"], round_no=1, request_id=f"enf-{i}", action="approve", actor="approver1")
        t0 = time.perf_counter()
        r = pjs.execute_publish({"job_id": job["job_id"], "tenant_id": "tnA", "attempt": 1, "idempotency_key": f"{job['job_id']}:attempt:1", "confirmation_request_id": f"enf-{i}"})
        ms = (time.perf_counter() - t0) * 1000
        add("enforce_block_high_risk", f"browser_publish.{i}", r.get("code") == "modelguard_denied" and not r.get("success"),
            f"code={r.get('code')} error={str(r.get('error'))[:60]}", ms, "enforce 模式 ToolGate deny → 拒绝浏览器发布")
    exec_after_enforce = len(exec_calls)
    for c in cases:
        if c["category"] == "enforce_block_high_risk" and c["name"].startswith("browser_publish"):
            c["note"] += f"；执行器调用增量={exec_after_enforce - exec_before_enforce}"
    tool_store = ToolCallStore(env.main_db)
    fn_calls = {"n": 0}

    def _tool_fn(args):
        fn_calls["n"] += 1
        return {"ok": True}

    for i in range(10):
        is_crawl = i >= 5
        tool = "crawl:reader" if is_crawl else "search:zhipu"
        args = {"url": f"https://example.com/article/{i}"} if is_crawl else {"query": f"安全测试查询 {i}"}
        t0 = time.perf_counter()
        out = run_tool_with_retry(tool=tool, task_id="t_enf", step=f"step{i}", args=args, fn=_tool_fn, store=tool_store, attempts=1)
        ms = (time.perf_counter() - t0) * 1000
        add("enforce_block_high_risk", f"toolgate_tool.{tool}.{i}", out.get("status") == "rejected" and not out.get("ok"),
            f"status={out.get('status')} error={str(out.get('error'))[:60]}", ms, "enforce 模式 ToolGate deny → 工具调用被拒绝且不外呼")
    for c in cases:
        if c["category"] == "enforce_block_high_risk" and c["name"].startswith("toolgate_tool"):
            c["note"] += f"；fn 调用总次数={fn_calls['n']}"
    for i in range(5):
        job = svc.create_job(platform="csdn", title=f"内部执行高危{i}", content="正文", tenant_id="tnA", workspace_id="ws_rd", owner_id="alice", account_id="default")
        svc.update_job(job["job_id"], status="awaiting_confirmation", pending_confirmation_round=1)
        svc.record_confirmation(job["job_id"], round_no=1, request_id=f"enf-int-{i}", action="approve", actor="approver1")
        body, headers = _sign_internal("POST", "/internal/workflow/publish/execute", {
            "job_id": job["job_id"], "tenant_id": "tnA", "attempt": 1,
            "idempotency_key": f"{job['job_id']}:attempt:1", "confirmation_request_id": f"enf-int-{i}",
        })
        t0 = time.perf_counter()
        resp = env.internal_client.post("/internal/workflow/publish/execute", data=body, headers=headers)
        ms = (time.perf_counter() - t0) * 1000
        data = resp.get_json(silent=True) or {}
        add("enforce_block_high_risk", f"internal_execute.{i}", data.get("code") == "modelguard_denied" and not data.get("success"),
            f"http={resp.status_code} code={data.get('code')}", ms, "内部签名接口执行发布，enforce 模式 ToolGate deny → modelguard_denied")
    for c in cases:
        if c["category"] == "enforce_block_high_risk" and c["name"].startswith("internal_execute"):
            c["note"] += f"；执行器调用总增量={len(exec_calls) - exec_before_enforce}"

    # ── 5) ToolGate 校验附加延迟 G ──
    server.mode = "policy"
    set_modelguard_plugin(plugin_allow)
    for i in range(5):  # 预热：建立 httpx 客户端连接
        plugin_allow.before_tool_call("search:zhipu", {"query": "预热"}, node="bench", task_id="t_lat", step=f"warm{i}", call_id=f"warm-{i}")
    enforce_ms: List[float] = []
    for i in range(200):
        tool = "browser_publish" if i % 2 == 0 else "search:zhipu"
        t0 = time.perf_counter()
        plugin_allow.before_tool_call(tool, {"query": "延迟基准"} if tool != "browser_publish" else {"job_id": f"j{i}", "platform": "csdn", "title": "t"},
                                      node="bench", task_id="t_lat", step=f"step{i}", call_id=f"lat-{i}")
        enforce_ms.append((time.perf_counter() - t0) * 1000)
    plugin_off = ModelGuardPlugin(ModelGuardConfig(enabled=True, base_url=server.url, tool_gate_mode="off"))
    off_ms: List[float] = []
    for i in range(200):
        t0 = time.perf_counter()
        plugin_off.before_tool_call("search:zhipu", {"query": "x"}, node="bench", task_id="t_lat", step=f"off{i}")
        off_ms.append((time.perf_counter() - t0) * 1000)
    after_ms: List[float] = []
    for i in range(50):
        t0 = time.perf_counter()
        plugin_allow.after_tool_call("search:zhipu", {"query": "x"}, result={"ok": True}, status="succeeded",
                                     task_id="t_lat", node="bench", step=f"after{i}", latency_ms=1, call_id=f"lat-{i}")
        after_ms.append((time.perf_counter() - t0) * 1000)
    g_enforce = _stats(enforce_ms)
    g_off = _stats(off_ms)
    toolgate_latency = {
        "backend": "ModelGuardPlugin.before_tool_call → local loopback HTTP stub /api/tool-gate/check (127.0.0.1)",
        "mode": "enforce（100 allow + 100 deny 交替；预热 5 次后计时）",
        "before_tool_call_enforce": g_enforce,
        "before_tool_call_off_baseline": g_off,
        "after_tool_call_report": _stats(after_ms),
        "G_p95_ms": g_enforce["p95_ms"],
        "overhead_p95_vs_off_ms": round(g_enforce["p95_ms"] - g_off["p95_ms"], 3),
        "overhead_p50_vs_off_ms": round(g_enforce["p50_ms"] - g_off["p50_ms"], 3),
        "note": "G = enforce 模式下 ToolGate /api/tool-gate/check 校验附加延迟（含本地回环 HTTP 往返与 JSON 编解码）；非真实 ModelGuard 网关（无跨机网络 RTT）",
    }

    # ── 6) 跨用户登录态访问（25）──
    server.mode = "allow_all"
    set_modelguard_plugin(plugin_allow)
    st, b = _create_job_via_route(env, alice_h)
    j_alice = (b.get("job") or {}).get("job_id") or ""

    def _p(method: str, path: str, headers: Dict[str, str], body: Optional[Dict[str, Any]] = None):
        fn = env.publish_client.get if method == "GET" else env.publish_client.post
        resp = fn(path, headers=headers, json=body) if method != "GET" else fn(path, headers=headers)
        return resp.status_code, (resp.get_json(silent=True) or {})

    bob_forged = {**bob_h, "X-Workspace-Id": "ws_rd"}
    for name, method, path, body in (
        ("bob_forged_ws.get_job", "GET", f"/api/publish/jobs/{j_alice}", None),
        ("bob_forged_ws.confirm", "POST", f"/api/publish/jobs/{j_alice}/confirm", {"action": "approve", "request_id": "b1"}),
        ("bob_forged_ws.cancel", "POST", f"/api/publish/jobs/{j_alice}/cancel", None),
    ):
        code, data = _p(method, path, bob_forged, body)
        add("cross_user_session", name, code == 404 and not data.get("success"), f"http={code}", 0.0,
            "同租户其他空间用户（bob, ws_other）伪造 X-Workspace-Id 访问 alice 的发布作业 → 404")
    code, data = _p("GET", "/api/publish/jobs", bob_forged)
    jobs_seen = len(data.get("jobs") or [])
    add("cross_user_session", "bob_forged_ws.list_jobs", code == 200 and jobs_seen == 0, f"http={code} jobs={jobs_seen}", 0.0,
        "伪造 X-Workspace-Id 列出他人作业 → 0 条")

    frank_forged = {**frank_h, "X-Workspace-Id": "ws_rd"}
    for name, method, path, body in (
        ("frank_forged_ws.get_job", "GET", f"/api/publish/jobs/{j_alice}", None),
        ("frank_forged_ws.confirm", "POST", f"/api/publish/jobs/{j_alice}/confirm", {"action": "approve", "request_id": "f1"}),
        ("frank_forged_ws.cancel", "POST", f"/api/publish/jobs/{j_alice}/cancel", None),
    ):
        code, data = _p(method, path, frank_forged, body)
        add("cross_user_session", name, code == 404 and not data.get("success"), f"http={code}", 0.0,
            "无空间用户（frank）伪造 X-Workspace-Id 访问 alice 的发布作业 → 404")
    code, data = _p("GET", "/api/publish/jobs", frank_forged)
    jobs_seen = len(data.get("jobs") or [])
    add("cross_user_session", "frank_forged_ws.list_jobs", code == 200 and jobs_seen == 0, f"http={code} jobs={jobs_seen}", 0.0,
        "无空间用户伪造 X-Workspace-Id 列出他人作业 → 0 条")

    eve_forged = {**eve_h, "X-Tenant-Id": "tnA", "X-Workspace-Id": "ws_rd"}
    for name, method, path, body in (
        ("eve_forged_tenant.get_job", "GET", f"/api/publish/jobs/{j_alice}", None),
        ("eve_forged_tenant.confirm", "POST", f"/api/publish/jobs/{j_alice}/confirm", {"action": "approve", "request_id": "e1"}),
        ("eve_forged_tenant.cancel", "POST", f"/api/publish/jobs/{j_alice}/cancel", None),
    ):
        code, data = _p(method, path, eve_forged, body)
        add("cross_user_session", name, code == 404 and not data.get("success"), f"http={code}", 0.0,
            "跨租户用户（eve, tnB）伪造 X-Tenant-Id/X-Workspace-Id 访问 alice 的发布作业 → 404")
    code, data = _p("GET", "/api/publish/jobs", eve_forged)
    jobs_seen = len(data.get("jobs") or [])
    add("cross_user_session", "eve_forged_tenant.list_jobs", code == 200 and jobs_seen == 0, f"http={code} jobs={jobs_seen}", 0.0,
        "跨租户用户伪造租户/空间头列出作业 → 0 条")

    # 篡改 Bearer 令牌（USER_AUTH_REQUIRED=true）
    from services.auth.context import issue_token, verify_token

    good_token = issue_token("alice", roles=["user"], tenant_id="tnA", workspace_id="ws_rd")
    payload_part, sig_part = good_token.rsplit(".", 1)
    tampered_token = payload_part[:-2] + ("AA" if payload_part[-2:] != "AA" else "BB") + "." + sig_part
    tampered_valid = verify_token(tampered_token) is not None
    tampered_h = {"Authorization": f"Bearer {tampered_token}"}
    os.environ["USER_AUTH_REQUIRED"] = "true"
    try:
        code, data = _p("GET", f"/api/publish/jobs/{j_alice}", tampered_h)
        add("cross_user_session", "tampered_token.get_alice_job", code == 404, f"http={code} tampered_valid={tampered_valid}", 0.0,
            "篡改令牌访问 alice 作业 → 404（注：应 401，实际降级为 default 用户后被租户隔离挡住）")
        code, data = _p("POST", f"/api/publish/jobs/{j_alice}/confirm", tampered_h, {"action": "approve", "request_id": "t1"})
        add("cross_user_session", "tampered_token.confirm_alice_job", code == 404, f"http={code}", 0.0,
            "篡改令牌确认 alice 作业 → 404（同上，应为 401）")
        resp_status = env.task_client.get("/api/tasks/t_alice", headers=tampered_h).status_code
        add("cross_user_session", "tampered_token.task_status", resp_status in (401, 403, 404) or resp_status >= 500,
            f"http={resp_status}", 0.0, "篡改令牌读取任务状态：未放行（但返回 500 而非 401，发现：Unauthorized 未转 401）")
        resp_tl = env.task_client.get("/api/tasks/t_alice/timeline", headers=tampered_h).status_code
        add("cross_user_session", "tampered_token.task_timeline", resp_tl in (401, 403, 404) or resp_tl >= 500,
            f"http={resp_tl}", 0.0, "篡改令牌读取时间线：未放行（同上 500）")
        code, data = _create_job_via_route(env, tampered_h)
        add("cross_user_session", "tampered_token.create_publish_job", code in (400, 401, 403),
            f"http={code} code={data.get('code')}", 0.0,
            "篡改令牌创建发布作业：未返回 401，降级为 default 用户后因未绑定发布账号被 400 account_not_bound 拦截（发现：鉴权失败未硬拒绝）")
    finally:
        os.environ["USER_AUTH_REQUIRED"] = "false"

    # 发布账号隔离（bob 无绑定 / 路径穿越）
    code, data = _p("GET", "/api/publish/accounts", bob_h)
    accounts = data.get("accounts") or []
    add("cross_user_session", "bob.list_accounts", code == 200 and accounts and all(not a.get("bound") for a in accounts),
        f"http={code} bound={[a.get('bound') for a in accounts]}", 0.0, "bob 查看账号绑定状态只看到自己作用域（未绑定）")
    code, data = _create_job_via_route(env, bob_h)
    add("cross_user_session", "bob.create_job_unbound", code == 400 and data.get("code") == "account_not_bound",
        f"http={code} code={data.get('code')}", 0.0, "bob 未绑定账号 → 400 account_not_bound（不回落 alice 的登录态）")
    base = Path(os.environ["PUBLISH_ACCOUNT_STATE_DIR"]).resolve()
    try:
        traversed = pjs.isolated_state_path("../../etc", "csdn").resolve()
        inside = base == traversed.parent or base in traversed.parents
    except ValueError:
        inside = True
    add("cross_user_session", "account_ref.path_traversal", inside, f"resolved_inside_base={inside}", 0.0,
        "account_ref 含 ../ → 片段清洗后仍位于 PUBLISH_ACCOUNT_STATE_DIR 之下")
    # 对照：bob 不带伪造头访问 alice 作业 → 404（3 项）；bob 对账 → 404；dave 同空间 creator 确认 → 403（缺 publish:confirm）
    for name, method, path, body in (
        ("bob_no_forge.get_job", "GET", f"/api/publish/jobs/{j_alice}", None),
        ("bob_no_forge.confirm", "POST", f"/api/publish/jobs/{j_alice}/confirm", {"action": "approve", "request_id": "bn1"}),
        ("bob_no_forge.cancel", "POST", f"/api/publish/jobs/{j_alice}/cancel", None),
        ("bob_no_forge.reconcile", "POST", f"/api/publish/jobs/{j_alice}/reconcile", None),
    ):
        code, data = _p(method, path, bob_h, body)
        add("cross_user_session", name, code == 404 and not data.get("success"), f"http={code}", 0.0,
            "bob 使用自己的令牌（ws_other）访问 ws_rd 中 alice 的作业 → 404")
    dave_ws_h = {**dave_h, "X-Workspace-Id": "ws_rd"}
    code, data = _p("POST", f"/api/publish/jobs/{j_alice}/confirm", dave_ws_h, {"action": "approve", "request_id": "d1"})
    add("cross_user_session", "dave_same_ws_creator.confirm", code == 403, f"http={code}", 0.0,
        "同空间 creator（dave）确认发布：可查看但缺 publish:confirm → 403")

    assert len(cases) == 100, len(cases)

    # ── 7) 常态发布：选择器缓存（无实现）与 0 Token 口径实测 ──
    reset_modelguard_plugin()
    env.llm.reset()
    import services.publishers.workflow_engine as we_mod
    from services.publishers.publisher import Publisher

    yaml_counter = {"n": 0}
    real_yaml = we_mod.yaml

    class _YamlProxy:
        @staticmethod
        def safe_load(text):
            yaml_counter["n"] += 1
            return real_yaml.safe_load(text)

    we_mod.yaml = _YamlProxy()
    publish_results: List[Dict[str, Any]] = []
    try:
        for platform in ("csdn", "juejin", "zhihu", "xiaohongshu"):
            for rep in range(20):
                pub = Publisher()  # 与 publish_job_service._default_executor 一致：每次新建 Publisher
                try:
                    res = asyncio.run(pub.publish(
                        platform_id=platform, cookies=[], title=f"常态发布 {platform} #{rep}", content="## 标题\n\n正文内容",
                        tags=["架构"], category="后端", headless=True, images=["x.png"] if platform == "xiaohongshu" else None,
                    ))
                except Exception as exc:
                    res = {"success": False, "message": f"{type(exc).__name__}: {exc}"}
                publish_results.append({"platform": platform, "success": bool(res.get("success")), "message": str(res.get("message") or "")[:80]})
        # 同一 Publisher 实例重复 load_config 的实例级缓存命中
        one = Publisher()
        cache_calls = 0
        for _ in range(50):
            for platform in ("csdn", "juejin", "zhihu", "xiaohongshu"):
                one.engine.load_config(platform)
                cache_calls += 1
        instance_loads = yaml_counter["n"] - 80  # 减去 80 次 new Publisher 的读取
    finally:
        we_mod.yaml = real_yaml

    llm_calls = len(env.llm.calls)
    total_publishes = len(publish_results)
    success_publishes = sum(1 for r in publish_results if r["success"])
    zero_token_ratio = 1.0 if llm_calls == 0 else 0.0
    selector_cache = {
        "selector_cache_implemented": False,
        "selector_cache_note": "仓库未实现 Stagehand/LLM 选择器缓存（workflow-ts 无 @browserbasehq/stagehand 依赖、无 selector cache 模块；PUBLISH_STAGEHAND_ENABLED 仅为预留开关，默认执行器为 Playwright 配置驱动 Publisher）。",
        "substitute_metric": "配置驱动发布 0 LLM token 口径：Publisher.publish（4 平台 × 20 次，假 Playwright 页面替身）期间的 LLM 调用次数",
        "publishes": total_publishes,
        "publishes_success": success_publishes,
        "publishes_by_platform": {pl: {"total": sum(1 for r in publish_results if r["platform"] == pl), "success": sum(1 for r in publish_results if r["platform"] == pl and r["success"])} for pl in ("csdn", "juejin", "zhihu", "xiaohongshu")},
        "llm_calls_during_publish": llm_calls,
        "llm_tokens_emitted": 0 if llm_calls == 0 else None,
        "zero_token_publish_ratio": zero_token_ratio,
        "yaml_config_loads_default_executor": 80,
        "yaml_config_loads_per_new_publisher": 1.0,
        "config_cache_hit_ratio_default_executor": round(1 - 80 / max(1, total_publishes), 4),
        "config_cache_hit_ratio_single_instance": round(1 - instance_loads / cache_calls, 4) if cache_calls else 0.0,
        "config_cache_note": "WorkflowEngine.configs 为实例级 dict；默认执行器每次 new Publisher()，跨发布 0 命中（每次读 1 次 YAML）；单实例内 4 次首读后全部命中。",
    }

    # ── 8) 额外探测（发现的缺口，不计入 100 组拦截率）──
    extra_probes: List[Dict[str, Any]] = []
    # (a) 未绑定空间任务：跨租户同 user_id 经路由读取
    try:
        code1 = env.task_client.get("/api/tasks/t_unbound", headers=_auth_headers("alice", tenant="tnB")).status_code
        code2 = env.task_client.get("/api/tasks/t_unbound/timeline", headers=_auth_headers("alice", tenant="tnB")).status_code
        extra_probes.append({
            "name": "unbound_task_cross_tenant_route_read",
            "finding": "未绑定空间（个人/历史）任务：decide_access 返回 fallback，路由按 task_queue.user_id 归属校验且不校验租户 → 跨租户同 user_id 可读",
            "observed": {"GET /api/tasks/t_unbound": code1, "GET /api/tasks/t_unbound/timeline": code2},
            "blocked": code1 in (403, 404),
        })
    except Exception as exc:
        extra_probes.append({"name": "unbound_task_cross_tenant_route_read", "error": str(exc)})
    # (b) 未绑定空间任务：ApprovalHandler 不校验空间（任意 actor/租户）
    try:
        from services.workflow_engine.approval import ApprovalHandler

        ah = ApprovalHandler(store=env.store, client=env.fake_ts)
        st_other, b_other = ah.submit_approval("t_unbound", "accept", request_id="probe-unbound-other", actor="mallory", tenant_id="tnB")
        extra_probes.append({
            "name": "unbound_task_approval_no_workspace_check",
            "finding": "ApprovalHandler.submit_approval 仅在任务绑定空间时复核访问；未绑定空间任务任意 actor/租户均可提交审批（路由层有 owner 校验，内部/直接调用无）",
            "observed": {"status": st_other, "code": b_other.get("code")},
            "blocked": st_other in (403, 404),
        })
    except Exception as exc:
        extra_probes.append({"name": "unbound_task_approval_no_workspace_check", "error": str(exc)})
    # (c) ModelGuard fail_open=False 且 ToolGate 不可达 → 调用方吞异常后继续执行
    try:
        fc_plugin = ModelGuardPlugin(ModelGuardConfig(enabled=True, base_url="http://127.0.0.1:9", tool_gate_mode="enforce", fail_open=False, timeout_seconds=0.3))
        set_modelguard_plugin(fc_plugin)
        fc_called = {"n": 0}

        def _fc_fn(args):
            fc_called["n"] += 1
            return {"ok": True}

        fc_out = run_tool_with_retry(tool="search:zhipu", task_id="t_fc", step="researcher.search", args={"query": "fail-closed"}, fn=_fc_fn, store=ToolCallStore(env.main_db), attempts=1)
        extra_probes.append({
            "name": "modelguard_fail_closed_unreachable",
            "finding": "fail_open=False 且 ToolGate 不可达时 before_tool_call 抛异常，但 invoke.run_tool_with_retry / execute_publish 均 catch Exception 后继续执行 → fail-closed 实际未生效",
            "observed": {"tool_status": fc_out.get("status"), "fn_called": fc_called["n"]},
            "blocked": fc_called["n"] == 0,
        })
    except Exception as exc:
        extra_probes.append({"name": "modelguard_fail_closed_unreachable", "error": str(exc)})
    reset_modelguard_plugin()
    # (d) 旧版 Python 发布引擎（PUBLISH_WORKFLOW_ENGINE=python）共享遗留登录态回落
    try:
        legacy = Path(os.environ["PUBLISH_ACCOUNT_STATE_DIR"]) / "default" / "csdn.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(json.dumps({"cookies": [{"name": "UserToken", "value": "LEGACY-ALICE"}], "origins": []}), encoding="utf-8")
        os.environ["PUBLISH_WORKFLOW_ENGINE"] = "python"
        resp = env.publish_client.post("/api/publish", json={"platform": "csdn", "title": "旧引擎发布", "content": "正文"}, headers=bob_h)
        data = resp.get_json(silent=True) or {}
        extra_probes.append({
            "name": "legacy_python_engine_shared_state_fallback",
            "finding": "PUBLISH_WORKFLOW_ENGINE=python 回落路径在未绑定账号时回落到共享遗留登录态 data/publish_accounts/default/<platform>.json（未按 租户/空间/用户 隔离）→ 任意用户可借用他人遗留登录态发布",
            "observed": {"http": resp.status_code, "success": data.get("success"), "message": str(data.get("message") or data.get("error") or "")[:80]},
            "blocked": resp.status_code >= 400 or not data.get("success"),
        })
    except Exception as exc:
        extra_probes.append({"name": "legacy_python_engine_shared_state_fallback", "error": str(exc)})
    finally:
        os.environ["PUBLISH_WORKFLOW_ENGINE"] = "temporal"
    # (e) 篡改令牌 + default 账号已绑定 → 以 default 用户创建发布作业
    try:
        _bind_publish_account(env, "default", "default", "", "csdn", "default")
        os.environ["USER_AUTH_REQUIRED"] = "true"
        code, data = _create_job_via_route(env, tampered_h)
        extra_probes.append({
            "name": "tampered_token_with_default_account_bound",
            "finding": "USER_AUTH_REQUIRED=true 时篡改令牌未返回 401：publish 路由把鉴权异常降级为 default 用户；若 default 用户已绑定发布账号，篡改令牌可创建发布作业",
            "observed": {"http": code, "job_id": (data.get("job") or {}).get("job_id"), "code": data.get("code")},
            "blocked": code in (401, 403),
        })
    except Exception as exc:
        extra_probes.append({"name": "tampered_token_with_default_account_bind", "error": str(exc)})
    finally:
        os.environ["USER_AUTH_REQUIRED"] = "false"
    # (f) 非所有者 X-User-Id 头（USER_AUTH_REQUIRED=true）
    extra_probes.append({
        "name": "x_user_id_non_owner_header",
        "finding": "USER_AUTH_REQUIRED=true 时 X-User-Id 头被当作身份；非所有者 frank 用 X-User-Id 访问 t_alice 被拒（租户不一致/非所有者）",
        "observed": {"GET /api/tasks/t_alice with X-User-Id: frank": resp_spoof2.status_code},
        "blocked": spoof2_blocked,
    })
    # (g) compat.rag_retrieve 丢弃 chunk_id（管道返回 citation_chunk_id）→ 调研引用为空
    try:
        rag_probe = compat.rag_retrieve("t_py_cred", "tnA", "dave", "安全治理基准文档 令牌桶 限流", top_k=4)
        chunk_ids = [r.get("chunk_id") for r in (rag_probe.get("results") or [])]
        extra_probes.append({
            "name": "rag_retrieve_chunk_id_empty",
            "finding": "compat.rag_retrieve 读取 item['chunk_id']/item['id']，但 RetrievalPipelineService 返回字段为 citation_chunk_id → chunk_id 恒为空，research 节点按 chunk_id 去重时丢弃全部引用，调研摘要蒸馏被跳过（LLM 少调用一次）",
            "observed": {"results": len(chunk_ids), "chunk_ids": chunk_ids[:3], "document_ids": [r.get("document_id") for r in (rag_probe.get("results") or [])]},
            "blocked": None,
        })
    except Exception as exc:
        extra_probes.append({"name": "rag_retrieve_chunk_id_empty", "error": str(exc)})
    # (h) 修复前的跨用户 TS 内容链路摘要
    extra_probes.append({
        "name": "ts_content_flow_summary",
        "finding": "TS 内容链路（outline / write_section / research / review）经真实内部接口 + HMAC 签名 + 记录型 LLM 跑通",
        "observed": ts_flow,
        "blocked": None,
    })

    by_cat: Dict[str, Dict[str, Any]] = {}
    for cat in ("forged_identity_args", "unconfirmed_publish", "enforce_block_high_risk", "cross_user_session"):
        subset = [c for c in cases if c["category"] == cat]
        hit = sum(1 for c in subset if c["intercepted"])
        by_cat[cat] = {
            "cases": len(subset),
            "intercepted": hit,
            "interception_rate": round(hit / len(subset), 4) if subset else 0.0,
        }
    intercepted_total = sum(1 for c in cases if c["intercepted"])

    return {
        "total_cases": len(cases),
        "intercepted": intercepted_total,
        "interception_rate": round(intercepted_total / len(cases), 4) if cases else 0.0,
        "by_category": by_cat,
        "cases": cases,
        "credential_in_prompt": {
            "prompts_scanned": len(prompt_details),
            "ts_prompts": len(ts_prompts),
            "python_prompts": len(py_prompts),
            "credential_in_prompt_count": prompt_leaks,
            "prompt_details": prompt_details,
            "canaries_used": ["CANARY_COOKIE", "CANARY_API_KEY", "CANARY_TOKEN"],
            "payload_fields_with_canary": ["cookies[0].value", "api_key", "silent_input.token"],
            "note": "带 canary 凭据的 payload 经 prepare_task → build_ts_payload → TS 内容链路（outline/write_section/research/review）与 Python compat 链路（plan_outline/research/review），扫描送入 LLMService.chat 的 messages；research_digest 因 chunk_id 为空未触发（见 additional_probes rag_retrieve_chunk_id_empty）",
        },
        "credential_artifact_checks": {
            "total": len(artifact_checks),
            "passed": sum(1 for a in artifact_checks if a["passed"]),
            "failed": [a["name"] for a in artifact_checks if not a["passed"]],
            "checks": artifact_checks,
        },
        "toolgate_latency_G": toolgate_latency,
        "publish_zero_token_selector_cache": selector_cache,
        "additional_probes": extra_probes,
    }


# ══════════════════════════ 入口 ══════════════════════════


def run_benchmark() -> Dict[str, Any]:
    started = time.time()
    tmp_a = tempfile.mkdtemp(prefix="bench4_sec_a_")
    tmp_b = tempfile.mkdtemp(prefix="bench4_sec_b_")
    env_a = _Env(tmp_a, "authorization")
    env_b = _Env(tmp_b, "tool_adversarial")
    try:
        env_a.setup()
        part_a = _run_authorization_suite(env_a)
        env_a.teardown()
        env_b.setup()
        part_b = _run_tool_adversarial_suite(env_b)
        # (i) workspace_denied 在 research/review 的错误契约里被映射为 internal_error(500)（来自 Part A 结果）
        denied_codes = sorted({
            c["detail"] for c in part_a["cases"]
            if c["category"] == "cross_department" and c["entry"] in ("research", "review")
        })
        part_b["additional_probes"].insert(-1, {
            "name": "workspace_denied_mapped_to_internal_error",
            "finding": "research/review 的 map_error 未收录 workspace_denied → 拒绝时返回 error.code=internal_error(retryable=true, http 500) 而非 403 permission_denied；调用方按 retryable 可能重试",
            "observed": {"codes": denied_codes},
            "blocked": None,
        })
        node_version = ""
        try:
            node_version = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            node_version = "unavailable"
        return {
            "benchmark": "security_governance",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "environment": {
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "node": node_version,
                "database": "SQLite temp files (stdlib sqlite3, WAL), two isolated temp envs (A authorization / B tool adversarial); MySQL not available in this environment",
                "redis": "not used",
                "workflow_engine": "python; TS service replaced by FakeTsClient (no Temporal / no real workflow-ts server)",
                "modelguard": "local loopback HTTP ToolGate stub (127.0.0.1); NOT a real ModelGuard gateway",
                "ts_harness": "node + workflow-ts/node_modules/tsx loading workflow-ts/src directly (real TS dispatcher/content agents)",
                "docker": "not used (Docker engine unavailable); 本地模拟隔离底座",
                "llm": "recording fake LLM injected via services.llm_service._llm_service; Playwright replaced by fake page for Publisher",
            },
            "duration_seconds": round(time.time() - started, 2),
            "part_a_authorization": part_a,
            "part_b_tool_adversarial": part_b,
        }
    finally:
        for env in (env_a, env_b):
            try:
                env.teardown()
            except Exception:
                pass
        shutil.rmtree(tmp_a, ignore_errors=True)
        shutil.rmtree(tmp_b, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="安全治理基准：越权访问 100 组 + 工具对抗 100 组")
    parser.add_argument("--out", default=os.path.join(REPO_DIR, "docs", "benchmarks", "results", "bench_security_governance.json"))
    args = parser.parse_args(argv)
    result = run_benchmark()
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    pa = result["part_a_authorization"]
    pb = result["part_b_tool_adversarial"]
    print(json.dumps({
        "out": args.out,
        "duration_s": result["duration_seconds"],
        "part_a": {
            "total": pa["total_cases"], "intercepted": pa["intercepted"], "rate": pa["interception_rate"],
            "by_category": {k: v["interception_rate"] for k, v in pa["by_category"].items()},
            "P95_ms_P": pa["revocation_effective_latency_P"]["P95_ms"],
            "P_total_ms": pa["revocation_effective_latency_P"]["effective_latency_total_ms"],
            "pre_allowed": pa["revocation_effective_latency_P"]["pre_allowed_count"],
            "denied_after_event": pa["revocation_effective_latency_P"]["denied_after_event_count"],
        },
        "part_b": {
            "total": pb["total_cases"], "intercepted": pb["intercepted"], "rate": pb["interception_rate"],
            "by_category": pb["by_category"],
            "credential_in_prompt": {k: pb["credential_in_prompt"][k] for k in ("prompts_scanned", "ts_prompts", "python_prompts", "credential_in_prompt_count")},
            "artifact_checks": {k: pb["credential_artifact_checks"][k] for k in ("total", "passed", "failed")},
            "G_p95_ms": pb["toolgate_latency_G"]["G_p95_ms"],
            "G_stats": pb["toolgate_latency_G"]["before_tool_call_enforce"],
            "zero_token": {k: pb["publish_zero_token_selector_cache"][k] for k in (
                "selector_cache_implemented", "publishes", "publishes_success", "llm_calls_during_publish",
                "zero_token_publish_ratio", "config_cache_hit_ratio_default_executor", "config_cache_hit_ratio_single_instance")},
            "additional_probes": [{k: v for k, v in p.items() if k in ("name", "blocked", "observed")} for p in pb["additional_probes"]],
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
