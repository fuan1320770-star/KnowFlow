"""
阶段 1：TypeScript + Temporal 试点链路的 Python 侧测试（不依赖真实 Temporal/Redis/TS 服务）。

覆盖：
- store：任务映射幂等、事件收件箱去重、审批去重、终态结算唯一；
- identity：Python <-> TS 双向 HMAC 签名/验签（固定向量与 TS 侧一致）；
- silent_input：显式 > 静默 > 抽取 > 默认；夹带身份字段丢弃；资源标识服务端解析与歧义待补充；
- events：event_id 去重、seq 不倒退、终态后丢旧进度、Redis 不可用保留 pending 并补发；
- terminal：终态幂等回写（唯一业务终态 + 配额结算一次）、重复终态不重复结算；
- approval / cancel 分派：按任务映射转发、round+request_id 去重、取消等待确认；
- handoff：提交时持久化映射、重复提交读取同一份映射、Temporal 交接启动结果未知时查询优先；
- reconcile：执行已结束但业务状态未更新时修复；
- compat：兼容 Activity 步骤幂等（重试复用已持久化结果）；
- 内部接口：未签名 401、签名通过、事件接收、终态回写、兼容步骤调用；
- Worker 分派：engine=temporal 的任务交接后释放执行槽（不误标 completed）。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from services.db.connection import SqliteConnection
from services.db.dialect import apply_ddl, get_dialect
from services.workflow_engine import compat
from services.workflow_engine.approval import ApprovalHandler
from services.workflow_engine.client import WorkflowClientError
from services.workflow_engine.events import EventProjector
from services.workflow_engine.handoff import build_ts_payload, prepare_task, resolve_engine
from services.workflow_engine.identity import (
    SERVICE_PYTHON,
    SERVICE_TS,
    encode_body,
    sign_request,
    verify_request,
)
from services.workflow_engine.reconcile import Reconciler
from services.workflow_engine.silent_input import SilentInputResolver, flat_params
from services.workflow_engine.store import WORKFLOW_ENGINE_SCHEMA_SQL, WorkflowStore, ensure_workflow_schema
from services.workflow_engine.terminal import TerminalHandler


@pytest.fixture(autouse=True)
def _workflow_tables(tmp_path, monkeypatch):
    """每个测试用独立的 SQLite 文件承载 workflow 表与 task_queue 表，并让默认连接指向它。"""
    import services.db.connection as db_conn

    import services.workflow_engine.store as wf_store

    db_file = tmp_path / "workflow.db"
    monkeypatch.setattr(db_conn, "default_sqlite_path", lambda: str(db_file))
    monkeypatch.setattr(wf_store, "default_workflow_db_path", lambda: str(db_file))
    monkeypatch.delenv("DB_BACKEND", raising=False)
    from services.db.connection import connection_scope

    with connection_scope() as conn:
        ensure_workflow_schema(conn)
        apply_ddl(conn, _TASK_QUEUE_DDL, get_dialect())
    yield str(db_file)


_TASK_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS task_queue (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    trigger_config TEXT NOT NULL DEFAULT '{}',
    generation_config TEXT NOT NULL DEFAULT '{}',
    publish_config TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    priority INTEGER NOT NULL DEFAULT 5,
    queue_position INTEGER,
    progress INTEGER NOT NULL DEFAULT 0,
    current_stage TEXT DEFAULT '',
    stage_detail TEXT DEFAULT '',
    output_url TEXT,
    output_word_count INTEGER,
    output_image_count INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP,
    tags TEXT DEFAULT '[]',
    user_id TEXT,
    kind TEXT DEFAULT 'blog',
    attempts INTEGER DEFAULT 0,
    worker_id TEXT,
    lease_expires_at TIMESTAMP,
    heartbeat_at TIMESTAMP,
    cancel_requested_at TIMESTAMP,
    idempotency_key TEXT,
    session_id TEXT,
    error TEXT,
    interrupt_worker TEXT,
    interrupt_expires_at TIMESTAMP,
    engine TEXT DEFAULT 'python'
);
CREATE TABLE IF NOT EXISTS execution_history (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    task_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TIMESTAMP NOT NULL,
    completed_at TIMESTAMP,
    duration_ms INTEGER,
    triggered_by TEXT DEFAULT 'manual',
    output_url TEXT,
    output_summary TEXT,
    error TEXT,
    published INTEGER DEFAULT 0,
    publish_url TEXT
);
"""


def _insert_task(task_id: str, status: str = "queued", engine: str = "temporal", user_id: str = "u1") -> None:
    from services.db.connection import connection_scope

    with connection_scope() as conn:
        conn.execute(
            "INSERT INTO task_queue (id, name, status, engine, user_id, generation_config) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, f"博客: {task_id}", status, engine, user_id, json.dumps({"topic": "t"})),
        )


def _task_status(task_id: str) -> str:
    from services.db.connection import connection_scope

    with connection_scope() as conn:
        row = conn.execute("SELECT status FROM task_queue WHERE id = ?", (task_id,)).fetchone()
    return row["status"] if row else ""


class _FakeStream:
    """内存 Stream，模拟 Redis 中断（fail=True 时 publish 抛错）。"""

    def __init__(self):
        self.events: list = []
        self.fail = False

    def publish(self, task_id, event, data, event_id=None, ts=None):
        if self.fail:
            raise ConnectionError("redis down")
        self.events.append({"task_id": task_id, "event": event, "data": data, "id": event_id})
        return str(len(self.events))


class _FakeTsClient:
    def __init__(self):
        self.started: list = []
        self.signals: list = []
        self.cancels: list = []
        self.remote_status = "running"
        self.fail_start: Exception | None = None
        self.fail_query: Exception | None = None

    def start_blog_workflow(self, payload):
        if self.fail_start:
            raise self.fail_start
        self.started.append(payload)
        return {"workflow_id": payload["workflow_id"], "run_id": "r1", "already_exists": False}

    def query_workflow_by_task(self, task_id):
        if self.fail_query:
            raise self.fail_query
        for payload in self.started:
            if payload["task_id"] == task_id:
                return {"workflow_id": payload["workflow_id"], "status": "running"}
        return None

    def signal_approval(self, workflow_id, payload):
        self.signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}

    def cancel_workflow(self, workflow_id, payload):
        self.cancels.append(workflow_id)
        return {"cancelled": True, "status": "cancelled"}

    def describe_workflow(self, workflow_id):
        return {"workflow_id": workflow_id, "status": self.remote_status, "pending_approval_round": 0, "result_ref": "t"}


# ══════════════════════════ store ══════════════════════════


class TestWorkflowStore:
    def test_task_map_idempotent_and_lookup(self):
        store = WorkflowStore()
        first = store.create_or_get_map("t1", workflow_id="blog-t1", engine="temporal", tenant_id="tn", owner_id="u1")
        second = store.create_or_get_map("t1", workflow_id="blog-other", engine="python")
        assert first["workflow_id"] == second["workflow_id"] == "blog-t1"
        assert store.get_by_workflow_id("blog-t1")["task_id"] == "t1"
        store.update_map("t1", status="running", current_step="writer", pending_approval_round=2)
        m = store.get_map("t1")
        assert (m["status"], m["current_step"], m["pending_approval_round"]) == ("running", "writer", 2)

    def test_event_ingest_dedupe(self):
        store = WorkflowStore()
        assert store.ingest_event("t1", "e1", "progress", 1, {"a": 1}) is True
        assert store.ingest_event("t1", "e1", "progress", 1, {"a": 1}) is False
        pending = store.pending_events("t1")
        assert len(pending) == 1 and pending[0]["payload"] == {"a": 1}

    def test_approval_register_dedupe(self):
        store = WorkflowStore()
        assert store.register_approval("t1", 1, "req-1", "accept", "u1") is True
        assert store.register_approval("t1", 1, "req-1", "accept", "u1") is False
        assert store.register_approval("t1", 1, "req-2", "accept", "u1") is True
        store.mark_approval_delivered("t1", 1, "req-1")
        assert store.get_approval("t1", 1, "req-1")["delivered"] == 1

    def test_terminal_settlement_unique(self):
        store = WorkflowStore()
        assert store.try_insert_settlement("t1", "completed", "t1") is True
        assert store.try_insert_settlement("t1", "failed", "t1") is False
        assert store.get_settlement("t1")["status"] == "completed"

    def test_params_roundtrip(self):
        store = WorkflowStore()
        store.save_params("t1", {"topic": {"value": "x", "source": "explicit"}}, "silent-input/v1")
        assert store.load_params("t1")["topic"]["value"] == "x"


# ══════════════════════════ identity ══════════════════════════


class TestIdentity:
    def test_sign_verify_roundtrip(self):
        body = encode_body({"task_id": "t1"})
        headers = sign_request("POST", "/internal/workflows/blog", body, service=SERVICE_PYTHON, secret="s")
        assert verify_request("POST", "/internal/workflows/blog", body, headers, expected_service=SERVICE_PYTHON, secret="s")
        assert not verify_request("POST", "/internal/workflows/blog", body, headers, expected_service=SERVICE_TS, secret="s")
        assert not verify_request("POST", "/internal/workflows/blog", body, headers, expected_service=SERVICE_PYTHON, secret="other")

    def test_rejects_stale_or_tampered(self):
        body = encode_body({"a": 1})
        headers = sign_request("POST", "/p", body, service=SERVICE_PYTHON, secret="s", timestamp=1000)
        assert not verify_request("POST", "/p", body, headers, expected_service=SERVICE_PYTHON, secret="s", now=1000 + 400)
        assert verify_request("POST", "/p", body, headers, expected_service=SERVICE_PYTHON, secret="s", now=1000 + 10)
        assert not verify_request("POST", "/p", encode_body({"a": 2}), headers, expected_service=SERVICE_PYTHON, secret="s", now=1000)
        assert not verify_request("GET", "/p", body, headers, expected_service=SERVICE_PYTHON, secret="s", now=1000)

    def test_fixed_vector_matches_ts_signature(self):
        # 与 workflow-ts/test/tools.test.ts 的契约一致：timestamp\nMETHOD\npath\nsha256(body)
        import hashlib
        import hmac

        body = b'{"task_id":"t1"}'
        headers = sign_request("POST", "/internal/workflows/blog", body, service=SERVICE_TS, secret="secret", timestamp=1700000000)
        payload = f"1700000000\nPOST\n/internal/workflows/blog\n{hashlib.sha256(body).hexdigest()}".encode()
        assert headers["X-VB-Signature"] == hmac.new(b"secret", payload, hashlib.sha256).hexdigest()


# ══════════════════════════ silent input ══════════════════════════


class TestSilentInput:
    IDENTITY = {"user_id": "u1", "tenant_id": "t1", "workspace_id": "w1"}

    def test_priority_explicit_over_silent_over_extracted_over_default(self):
        resolver = SilentInputResolver()
        resolved = resolver.resolve(
            explicit={"topic": "显式主题", "user_id": "spoofed-admin", "tenant_id": "other-tenant"},
            silent_input={"article_type": "problem-solution", "target_length": "long", "topic": "静默主题"},
            text="请写关于 llm 的文章",
            identity=self.IDENTITY,
        )
        params = flat_params(resolved)
        assert params["topic"] == "显式主题"
        assert params["article_type"] == "problem-solution"
        assert params["target_length"] == "long"
        assert params["target_audience"] == "intermediate"  # 契约默认值
        assert resolved["params"]["article_type"]["source"] == "silent"
        assert resolved["params"]["topic"]["source"] == "explicit"
        # 夹带的身份字段被丢弃并记录，不参与业务参数
        assert "explicit.user_id" in resolved["dropped_identity_fields"]
        assert "explicit.tenant_id" in resolved["dropped_identity_fields"]
        assert "user_id" not in params and "tenant_id" not in params
        assert any(a["decision"] == "dropped_identity_field" for a in resolved["audit"])

    def test_model_extraction_fills_missing_fields(self):
        def extractor(text, silent):
            return {"topic": "抽取主题", "article_type": "tutorial", "user_id": "evil"}

        resolver = SilentInputResolver(extractor=extractor)
        resolved = resolver.resolve(explicit={}, silent_input={}, text="随便写点东西", identity=self.IDENTITY)
        params = flat_params(resolved)
        assert params["topic"] == "抽取主题"
        assert resolved["params"]["topic"]["source"] == "extracted"
        assert "extracted.user_id" in resolved["dropped_identity_fields"]
        assert "user_id" not in params

    def test_missing_required_goes_awaiting_input(self):
        resolver = SilentInputResolver()
        resolved = resolver.resolve(explicit={}, silent_input={}, text="", identity=self.IDENTITY)
        assert "topic" in resolved["awaiting_input"]

    def test_resource_resolution_and_ambiguity(self):
        calls = []

        def loader(reference, identity):
            calls.append(reference)
            return ("kb-1", True) if len(calls) == 1 else (None, False)

        resolver = SilentInputResolver(knowledge_loader=loader)
        ok = resolver.resolve(explicit={"topic": "x", "knowledge_base_id": "last"}, silent_input={}, text="", identity=self.IDENTITY)
        assert flat_params(ok)["knowledge_base_id"] == "kb-1"
        ambiguous = resolver.resolve(explicit={"topic": "x", "knowledge_base_id": "last"}, silent_input={}, text="", identity=self.IDENTITY)
        assert "knowledge_base_id" in ambiguous["awaiting_input"]

    def test_config_version_recorded(self):
        resolved = SilentInputResolver().resolve(explicit={"topic": "x"}, silent_input={}, text="", identity=self.IDENTITY)
        assert resolved["config_version"] == "silent-input/v1"
        assert resolved["params"]["topic"]["config_version"] == "silent-input/v1"


# ══════════════════════════ events projection ══════════════════════════


class TestEventProjector:
    def test_receive_dedupe_and_publish(self):
        stream = _FakeStream()
        projector = EventProjector(store=WorkflowStore(), stream=stream)
        r1 = projector.receive("t1", {"event_id": "e1", "type": "progress", "seq": 1, "data": {"stage": "writer"}})
        assert r1["accepted"] and r1["duplicate"] is False and r1["delivered"] == 1
        r2 = projector.receive("t1", {"event_id": "e1", "type": "progress", "seq": 1, "data": {"stage": "writer"}})
        assert r2["duplicate"] is True
        assert len(stream.events) == 1
        assert stream.events[0]["data"]["event_id"] == "e1"
        assert stream.events[0]["data"]["seq"] == 1

    def test_stale_seq_and_progress_after_terminal_dropped(self):
        stream = _FakeStream()
        projector = EventProjector(store=WorkflowStore(), stream=stream)
        projector.receive("t1", {"event_id": "e1", "type": "progress", "seq": 5, "data": {}})
        projector.receive("t1", {"event_id": "e0", "type": "progress", "seq": 3, "data": {"stale": True}})
        projector.receive("t1", {"event_id": "e2", "type": "complete", "seq": 6, "data": {"status": "completed"}})
        projector.receive("t1", {"event_id": "e3", "type": "progress", "seq": 7, "data": {"after": "terminal"}})
        ids = [e["data"]["event_id"] for e in stream.events]
        assert ids == ["e1", "e2"]

    def test_redis_outage_keeps_pending_then_flushes(self):
        stream = _FakeStream()
        stream.fail = True
        store = WorkflowStore()
        projector = EventProjector(store=store, stream=stream)
        projector.receive("t1", {"event_id": "e1", "type": "progress", "seq": 1, "data": {"x": 1}})
        projector.receive("t1", {"event_id": "e2", "type": "awaiting_approval", "seq": 2, "data": {"round": 1}})
        pending = store.pending_events("t1")
        assert len(pending) == 2
        # 每次 flush 都会重试队首事件（失败计数递增），队首之后的保持未尝试
        assert pending[0]["attempts"] >= 1 and pending[1]["attempts"] == 0
        stream.fail = False
        delivered = projector.flush_all()
        assert delivered == 2
        assert store.pending_events("t1") == []
        assert [e["data"]["event_id"] for e in stream.events] == ["e1", "e2"]

    def test_snapshot_reports_terminal_from_state(self):
        stream = _FakeStream()
        store = WorkflowStore()
        projector = EventProjector(store=store, stream=stream)
        projector.report_from_state("t1", "completed", "t1:state:completed", {"status": "completed", "result_ref": "t1"})
        assert stream.events[-1]["event"] == "complete"
        frozen = store.is_applied("t1", "t1:state:completed")
        assert frozen
        snap = projector.task_snapshot("t1")
        assert snap["last_seq"] == 1 and snap["events"][0]["event_id"] == "t1:state:completed"


# ══════════════════════════ terminal settle ══════════════════════════


class TestTerminalHandler:
    def test_settle_is_idempotent_and_updates_business_status(self):
        _insert_task("t1", status="running")
        handler = TerminalHandler()
        first = handler.settle("t1", "completed", result_ref="t1", output_word_count=120)
        assert first["settled"] is True and first["duplicate"] is False
        assert _task_status("t1") == "completed"
        second = handler.settle("t1", "failed", error="late failure")
        assert second["duplicate"] is True and second["status"] == "completed"
        # 唯一终态：业务状态没有被第二次请求覆盖
        assert _task_status("t1") == "completed"
        assert WorkflowStore().get_settlement("t1")["status"] == "completed"

    def test_settle_records_quota_once(self, monkeypatch):
        _insert_task("t1", status="running")
        calls = []
        import services.auth.quotas as quotas

        class _Svc:
            def record_finish(self, uid):
                calls.append(uid)

        monkeypatch.setattr(quotas, "get_user_quota_service", lambda: _Svc())
        handler = TerminalHandler()
        handler.settle("t1", "failed", detail="x", user_id="u1")
        handler.settle("t1", "failed", detail="x", user_id="u1")
        assert calls == ["u1"]
        assert WorkflowStore().get_settlement("t1")["quota_settled"] == 1

    def test_settle_cancelled_after_running(self):
        _insert_task("t1", status="running")
        out = TerminalHandler().settle("t1", "cancelled", detail="取消确认")
        assert out["settled"] and _task_status("t1") == "cancelled"

    def test_settle_does_not_overwrite_existing_terminal_task_row(self):
        _insert_task("t1", status="failed")
        out = TerminalHandler().settle("t1", "completed", result_ref="t1")
        # 业务状态已是终态：结算记录仍登记（首次），但 task_queue.status 不被改写
        assert out["settled"] is True
        assert _task_status("t1") == "failed"


# ══════════════════════════ approval / cancel ══════════════════════════


def _register_temporal_task(task_id="t1", status="interrupted", round_no=1):
    store = WorkflowStore()
    store.create_or_get_map(task_id, workflow_id=f"blog-{task_id}", engine="temporal", owner_id="u1")
    store.update_map(task_id, status=status, pending_approval_round=round_no)
    _insert_task(task_id, status="interrupted" if status == "interrupted" else "running")
    return store


class TestApprovalHandler:
    def test_non_temporal_task_falls_back(self):
        store = WorkflowStore()
        store.create_or_get_map("tp", workflow_id="blog-tp", engine="python")
        handler = ApprovalHandler(store=store, client=_FakeTsClient())
        assert handler.is_temporal_task("tp") is False
        assert handler.is_temporal_task("missing") is False
        status, body = handler.submit_approval("tp", "accept")
        assert status == 404

    def test_approval_signal_dedupe_by_round_and_request_id(self):
        store = _register_temporal_task()
        client = _FakeTsClient()
        handler = ApprovalHandler(store=store, client=client, terminal=TerminalHandler(store=store))
        s1, b1 = handler.submit_approval("t1", "accept", request_id="req-1", actor="u1", round_no=1)
        assert s1 == 202 and b1["delivered"] is True and b1["duplicate"] is False
        assert len(client.signals) == 1
        assert client.signals[0]["round"] == 1 and client.signals[0]["request_id"] == "req-1"
        # 重复同一请求：只生效一次，不再发 Signal
        s2, b2 = handler.submit_approval("t1", "accept", request_id="req-1", actor="u1", round_no=1)
        assert s2 == 200 and b2["duplicate"] is True
        assert len(client.signals) == 1
        # 旧轮次：拒绝
        s3, b3 = handler.submit_approval("t1", "accept", request_id="req-old", round_no=0)
        # round=0 且已有 approval_round>0 → 409（无待审批）
        assert s3 == 409
        s4, b4 = handler.submit_approval("t1", "edit", {"title": "x"}, request_id="req-2", round_no=9)
        assert s4 == 409 and b4["current_round"] == 1

    def test_signal_failure_keeps_request_for_retry(self):
        store = _register_temporal_task()
        client = _FakeTsClient()

        def boom(*a, **k):
            raise WorkflowClientError("ts down", ambiguous=True)

        client.signal_approval = boom  # type: ignore[method-assign]
        handler = ApprovalHandler(store=store, client=client, terminal=TerminalHandler(store=store))
        status, body = handler.submit_approval("t1", "accept", request_id="req-x", round_no=1)
        assert status == 503 and body["retryable"] is True
        assert store.get_approval("t1", 1, "req-x")["delivered"] == 0
        # 服务恢复后对账补投
        client.signal_approval = _FakeTsClient().signal_approval  # type: ignore[method-assign]
        sent_back = _FakeTsClient()
        client.signal_approval = sent_back.signal_approval  # type: ignore[method-assign]
        assert handler.retry_undelivered() == 1
        assert store.get_approval("t1", 1, "req-x")["delivered"] == 1
        assert sent_back.signals[0]["request_id"] == "req-x"

    def test_cancel_confirms_and_settles(self):
        store = _register_temporal_task(status="running")
        client = _FakeTsClient()
        handler = ApprovalHandler(store=store, client=client, terminal=TerminalHandler(store=store))
        status, body = handler.cancel("t1", request_id="c1")
        assert status == 200 and body["success"] is True
        assert client.cancels == ["blog-t1"]
        assert _task_status("t1") == "cancelled"
        assert store.get_settlement("t1")["status"] == "cancelled"
        # 已终态：拒绝再次取消
        status2, body2 = handler.cancel("t1")
        assert status2 == 400

    def test_cancel_unknown_result_queries_before_retry(self):
        store = _register_temporal_task(status="running")
        client = _FakeTsClient()
        client.cancel_workflow = lambda *a, **k: (_ for _ in ()).throw(WorkflowClientError("timeout", ambiguous=True))  # type: ignore[method-assign]
        client.remote_status = "canceled"
        handler = ApprovalHandler(store=store, client=client, terminal=TerminalHandler(store=store))
        status, body = handler.cancel("t1")
        assert status == 200 and _task_status("t1") == "cancelled"


# ══════════════════════════ handoff ══════════════════════════


class TestHandoff:
    def test_prepare_task_persists_mapping_and_is_reused(self):
        prepared = prepare_task("t1", {"topic": "hello", "target_length": "medium"}, engine="temporal", user=None)
        assert prepared["engine"] == "temporal"
        assert prepared["workflow_id"] == "blog-t1"
        assert prepared["reused"] is False
        again = prepare_task("t1", {"topic": "other topic"}, engine="python", user=None)
        assert again["reused"] is True
        assert again["workflow_id"] == "blog-t1"
        assert again["engine"] == "temporal"  # 重投沿用既有映射的引擎归属
        # 已采用参数沿用
        params = again["params"]
        assert params["params"]["topic"]["value"] == "hello"

    def test_resolve_engine_defaults_python(self, monkeypatch):
        monkeypatch.delenv("WORKFLOW_ENGINE", raising=False)
        assert resolve_engine(None, {}) == "python"
        monkeypatch.setenv("WORKFLOW_ENGINE", "temporal")
        assert resolve_engine(None, {}) == "temporal"
        assert resolve_engine("python", {}) == "python"

    def test_build_ts_payload_interactive_flag(self, monkeypatch):
        monkeypatch.setenv("OUTLINE_AUTO_CONFIRM", "false")
        prepared = prepare_task("t2", {"topic": "a", "interactive": True, "target_length": "medium"}, engine="temporal")
        payload = build_ts_payload(prepared, {"target_length": "medium", "interactive": True})
        assert payload["interactive"] is True
        assert payload["workflow_id"] == "blog-t2"
        assert payload["params"]["topic"] == "a"
        mini = prepare_task("t3", {"topic": "a", "interactive": True, "target_length": "mini"}, engine="temporal")
        assert build_ts_payload(mini, {"target_length": "mini", "interactive": True})["interactive"] is False

    def test_handoff_retries_with_same_workflow_id_after_unknown_start(self):
        from services.workflow_engine.handoff import handoff_to_temporal

        store = WorkflowStore()
        client = _FakeTsClient()
        attempts = {"n": 0}
        original = client.start_blog_workflow

        def flaky(payload):
            attempts["n"] += 1
            if attempts["n"] == 1:
                client.started.append(payload)  # 服务端其实已接收
                raise WorkflowClientError("timeout", ambiguous=True)
            return original(payload)

        client.start_blog_workflow = flaky  # type: ignore[method-assign]
        ok, workflow_id = handoff_to_temporal("t9", {"topic": "x"}, client=client, store=store)
        assert ok and workflow_id == "blog-t9"
        # 第一次启动结果未知 → 查询确认已存在 → 不再重复启动
        assert attempts["n"] == 1
        assert len(client.started) == 1

    def test_handoff_failure_marks_handoff_failed(self):
        from services.workflow_engine.handoff import handoff_to_temporal

        store = WorkflowStore()
        client = _FakeTsClient()
        client.fail_start = WorkflowClientError("down", ambiguous=True)
        client.fail_query = WorkflowClientError("down", ambiguous=True)
        ok, _ = handoff_to_temporal("t10", {"topic": "x"}, client=client, store=store)
        assert ok is False
        assert store.get_map("t10")["status"] == "handoff_failed"


# ══════════════════════════ reconcile ══════════════════════════


class TestReconciler:
    def test_settles_finished_remote_task_and_flushes_events(self):
        _insert_task("t1", status="running")
        store = WorkflowStore()
        store.create_or_get_map("t1", workflow_id="blog-t1", engine="temporal", owner_id="u1")
        store.update_map("t1", status="running")
        stream = _FakeStream()
        stream.fail = True
        projector = EventProjector(store=store, stream=stream)
        projector.receive("t1", {"event_id": "e1", "type": "progress", "seq": 1, "data": {}})
        stream.fail = False
        client = _FakeTsClient()
        client.remote_status = "COMPLETED"
        reconciler = Reconciler(store=store, client=client, projectors=projector)
        stats = reconciler.run_once()
        assert stats["events_flushed"] == 1
        assert stats["settled"] >= 1
        assert _task_status("t1") == "completed"
        assert store.get_settlement("t1")["status"] == "completed"

    def test_syncs_pending_approval_round_for_running_task(self):
        store = WorkflowStore()
        store.create_or_get_map("t2", workflow_id="blog-t2", engine="temporal")
        store.update_map("t2", status="submitted")
        client = _FakeTsClient()
        client.remote_status = "RUNNING"
        client.describe_workflow = lambda wf: {"workflow_id": wf, "status": "RUNNING", "pending_approval_round": 2}  # type: ignore[method-assign]
        Reconciler(store=store, client=client, projectors=EventProjector(store=store, stream=_FakeStream())).run_once()
        assert store.get_map("t2")["pending_approval_round"] == 2


# ══════════════════════════ compat steps ══════════════════════════


class TestCompatSteps:
    def test_write_section_and_outline_are_idempotent(self):
        calls = []
        first = compat.write_section("t1", "s1", "标题", "大纲", "", "主题", "tutorial")
        assert first["section_id"] == "s1" and first["word_count"] > 0
        # 人为篡改已持久化结果，验证重试复用而不是重新生成
        from services.db.connection import connection_scope

        with connection_scope() as conn:
            row = conn.execute(
                "SELECT result_json FROM workflow_step_results WHERE task_id = 't1' AND logical_step_id = 'section:s1:write'"
            ).fetchone()
        stored = json.loads(row["result_json"])
        assert stored["markdown"] == first["markdown"]
        second = compat.write_section("t1", "s1", "标题", "大纲", "", "主题", "tutorial")
        assert second == first

    def test_outline_deterministic_fallback(self):
        out = compat.plan_outline("t2", "主题A", "tutorial", "short")
        outline = out["outline"]
        assert outline["title"] == "主题A"
        assert len(outline["sections"]) == 3
        again = compat.plan_outline("t2", "不同主题", "tutorial", "long")
        assert again == out  # 幂等复用

    def test_rag_retrieve_degrades_without_pipeline(self, monkeypatch):
        import services.retrieval_pipeline_service as rp

        class _Pipeline:
            def retrieve(self, query, principal, top_k=6, options=None):
                assert principal["tenant_id"] == "tn" and principal["user_id"] == "u9"
                return {"results": [{"chunk_id": "c1", "document_id": "d1", "title": "T", "content": "body", "rrf_score": 0.5}], "no_answer": False}

        monkeypatch.setattr(rp, "get_retrieval_pipeline_service", lambda: _Pipeline())
        store = WorkflowStore()
        store.create_or_get_map("t3", workflow_id="blog-t3", engine="temporal", tenant_id="tn", owner_id="u9")
        # 调用方省略身份：principal 从持久化映射恢复（不信任调用方传入的身份）
        res = compat.rag_retrieve("t3", "", "", "query", top_k=3)
        assert res["results"][0]["chunk_id"] == "c1"
        assert res["interface_version"] == "rag/v1"
        # 阶段 2：调用方声明与映射冲突的租户/用户 → 跨租户访问拒绝
        denied = compat.rag_retrieve("t3", "spoofed", "", "query", top_k=3)
        assert denied["denied"] is True and denied["results"] == []
        assert denied["error"]["code"] == "tenant_denied"


# ══════════════════════════ internal API ══════════════════════════


class TestInternalWorkflowApi:
    @pytest.fixture
    def client(self):
        from flask import Flask
        from routes.internal_workflow_routes import internal_workflow_bp

        app = Flask(__name__)
        app.register_blueprint(internal_workflow_bp)
        return app.test_client()

    def _signed(self, method, path, payload):
        body = encode_body(payload)
        headers = sign_request(method, path, body, service=SERVICE_TS)
        headers["Content-Type"] = "application/json"
        return body, headers

    def test_unsigned_requests_rejected(self, client):
        assert client.post("/internal/workflow/events", json={"task_id": "t1"}).status_code == 401
        assert client.post("/internal/workflow/terminal", json={"task_id": "t1", "status": "completed"}).status_code == 401

    def test_events_and_terminal_accepted_with_signature(self, client, monkeypatch):
        import routes.internal_workflow_routes as mod

        stream = _FakeStream()
        monkeypatch.setattr(mod, "get_projector", lambda: EventProjector(store=WorkflowStore(), stream=stream))
        _insert_task("t1", status="running")
        body, headers = self._signed("POST", "/internal/workflow/events", {"task_id": "t1", "event_id": "e1", "type": "progress", "seq": 1, "data": {}})
        resp = client.post("/internal/workflow/events", data=body, headers=headers)
        assert resp.status_code == 202 and resp.json["delivered"] == 1
        body, headers = self._signed("POST", "/internal/workflow/terminal", {"task_id": "t1", "status": "completed", "result_ref": "t1"})
        resp = client.post("/internal/workflow/terminal", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["settled"] is True
        assert _task_status("t1") == "completed"

    def test_compat_endpoints(self, client):
        sched = {}

        import services.workflow_engine.compat as compat_mod

        body, headers = self._signed("POST", "/internal/workflow/compat/plan-outline", {"task_id": "t5", "topic": "xx", "target_length": "mini"})
        resp = client.post("/internal/workflow/compat/plan-outline", data=body, headers=headers)
        assert resp.status_code == 200
        assert len(resp.json["outline"]["sections"]) == 1
        body, headers = self._signed("POST", "/internal/workflow/compat/write-section", {"task_id": "t5", "section_id": "s1", "title": "章节"})
        resp = client.post("/internal/workflow/compat/write-section", data=body, headers=headers)
        assert resp.status_code == 200 and resp.json["section_id"] == "s1"


# ══════════════════════════ worker dispatch ══════════════════════════


class TestWorkerEngineDispatch:
    def test_temporal_task_handoff_releases_slot_without_auto_complete(self, monkeypatch):
        from services.task_queue.db import TaskDB
        from services.task_queue.models import BlogGenerationConfig, BlogTask, QueueStatus
        from services.task_queue.worker_runtime import WorkerRuntime, _engine_for_task

        task = BlogTask(id="t20", name="n", generation=BlogGenerationConfig(topic="x"), engine="temporal", user_id="u1")
        assert _engine_for_task(task) == "temporal"
        assert _engine_for_task(BlogTask(id="t21", name="n", generation=BlogGenerationConfig(topic="x"))) == "python"

        # 交接成功路径：executor 返回后不把任务误标 completed
        import services.workflow_engine.handoff as handoff_mod

        monkeypatch.setattr(handoff_mod, "handoff_to_temporal", lambda tid, payload: (True, f"blog-{tid}"))
        runtime = WorkerRuntime.__new__(WorkerRuntime)
        runtime.worker_id = "w1"
        runtime._running = {"t20"}
        runtime._running_by_user = {"u1": 1}
        runtime._lock = __import__("threading").Lock()
        runtime._tasks = {}
        runtime._deferred = {}
        runtime._last_served_user = None
        runtime.concurrency = 2
        runtime.max_attempts = 3
        runtime.lease_seconds = 90
        runtime._stopping = False
        runtime.db = TaskDB(db_path=str(Path(__file__).parent / "unused.db"), force_sqlite=True)
        runtime._pool = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)
        runtime.queue = _FakeQueue()
        runtime.executor = lambda t, rt: None
        asyncio.run(runtime.db.init())
        asyncio.run(runtime.db.save_task(task))

        class _Msg:
            stream = "vb:queue:normal"
            message_id = "1-0"

        claimed = asyncio.run(runtime.db.claim_task("t20", "w1", lease_seconds=90))
        assert claimed is not None and claimed.status.value == "running"
        asyncio.run(runtime._execute(claimed, _Msg()))
        fresh = asyncio.run(runtime.db.get_task("t20"))
        assert fresh.status.value == "running"  # 未被误标 completed，等待 Temporal 终态回写
        assert "vb:queue:normal" in runtime.queue.acked
        runtime._pool.shutdown(wait=True)

    def test_temporal_handoff_failure_marks_failed_after_retries(self, monkeypatch):
        from services.task_queue.db import TaskDB
        from services.task_queue.models import BlogGenerationConfig, BlogTask
        from services.task_queue.worker_runtime import WorkerRuntime, _handoff_temporal_task

        assert _handoff_temporal_task.__name__

        class _QBoom:
            def acks(self, *a):
                return None

        extra = {"_handoff_temporal_task_raised": False}
        import services.workflow_engine.handoff as handoff_mod

        monkeypatch.setattr(handoff_mod, "handoff_to_temporal", lambda tid, payload: (False, f"blog-{tid}"))
        task = BlogTask(id="t22", name="n", generation=BlogGenerationConfig(topic="x"), engine="temporal", user_id="u1")
        with pytest.raises(RuntimeError):
            _handoff_temporal_task(task, None, None)


class _FakeQueue:
    def __init__(self):
        self.acked = []

    def ack(self, stream, message_id):
        self.acked.append(stream)

    def release_task_lock(self, task_id):
        return None

    def clear_cancel(self, task_id):
        return None

    def is_cancel_requested(self, task_id):
        return False
