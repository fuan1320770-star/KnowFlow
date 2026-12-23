"""
ModelGuard 插件测试（阶段 F，§2.11 验收 12）：
- 默认关闭（MODELGUARD_ENABLED=false）：插件全 no-op，LLM 工厂/工具调用/任务事件无额外 HTTP；
- gateway 模式：LLM 客户端 base_url/api_key 指向网关，每次请求动态注入
  X-ModelGuard-Session: vb_<task_id> / X-ModelGuard-App / X-ModelGuard-User；
- ToolGate：observe 模式只记录（不阻断），enforce 模式 deny 时 run_tool_with_retry 返回 rejected 且不外呼；
- after_tool_call 上报 /api/tool-gate/executions；终态事件上报 /api/audit/events；
- callback 模式：chat() 旁路上报 /api/integrations/litellm/logs；
- 失败 fail-open：ModelGuard 不可达时不阻断生成。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List

import httpx
import pytest


def _cfg(**overrides):
    from integrations.modelguard import ModelGuardConfig

    base = dict(
        enabled=True,
        mode="gateway",
        base_url="http://mg.local:8000",
        api_key="mg_test_key",
        app="vibe-blog",
        tool_gate_mode="observe",
        audit_events=True,
        timeout_seconds=2.0,
        fail_open=True,
    )
    base.update(overrides)
    return ModelGuardConfig(**base)


class _Recorder:
    """httpx MockTransport 记录器：按路径返回预设 JSON。"""

    def __init__(self, responses: Dict[str, Dict[str, Any]] = None):
        self.requests: List[httpx.Request] = []
        self.responses = responses or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = None
        for path, resp in self.responses.items():
            if request.url.path == path:
                body = resp
                break
        if body is None:
            body = {"ok": True}
        return httpx.Response(200, json=body)

    def paths(self) -> List[str]:
        return [r.url.path for r in self.requests]


def _plugin(recorder: _Recorder, **overrides):
    from integrations.modelguard import ModelGuardPlugin

    plugin = ModelGuardPlugin(_cfg(**overrides), transport=httpx.MockTransport(recorder))
    from integrations.modelguard import set_modelguard_plugin

    set_modelguard_plugin(plugin)
    return plugin


@pytest.fixture(autouse=True)
def _reset_plugin():
    yield
    from integrations.modelguard import reset_modelguard_plugin

    reset_modelguard_plugin()


class TestDisabledByDefault:
    def test_default_config_disabled(self, monkeypatch):
        for key in list(os.environ):
            if key.startswith("MODELGUARD_"):
                monkeypatch.delenv(key, raising=False)
        from integrations.modelguard import ModelGuardConfig

        cfg = ModelGuardConfig.from_env()
        assert cfg.enabled is False

    def test_disabled_plugin_is_noop(self):
        from integrations.modelguard import ModelGuardPlugin

        plugin = ModelGuardPlugin(_cfg(enabled=False))
        assert plugin.enabled is False
        assert plugin.llm_client_kwargs() == {}
        assert plugin.before_tool_call("search:zhipu", {"query": "x"}).decision == "allow"
        assert plugin.after_tool_call("search:zhipu", {"query": "x"}, result=[]) is None
        assert plugin.emit_event("t1", "agent.task_completed", {}) is None
        assert plugin.report_llm_call(model="m", messages=[]) is None

    def test_disabled_plugin_makes_no_http(self, monkeypatch):
        from integrations.modelguard import ModelGuardPlugin, set_modelguard_plugin

        rec = _Recorder()
        plugin = ModelGuardPlugin(_cfg(enabled=False), transport=httpx.MockTransport(rec))
        set_modelguard_plugin(plugin)
        # 即使整个链路被调用，也不应发任何 HTTP
        from services.blog_generator.tools.invoke import run_tool_with_retry

        out = run_tool_with_retry(
            tool="search:zhipu", task_id="", step="researcher.search",
            args={"query": "hello", "max_results": 2}, fn=lambda a: {"ok": True}, attempts=1,
            store=None, use_cache=False,
        )
        assert out["ok"] is True
        assert rec.requests == []

    def test_llm_factory_unchanged_when_disabled(self, monkeypatch):
        from services import llm_factory
        from integrations.modelguard import get_modelguard_plugin

        monkeypatch.setattr(llm_factory, "ChatOpenAI", None)

        class _FakeChat:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        monkeypatch.setattr(llm_factory, "ChatOpenAI", _FakeChat)
        # 默认单例未启用
        assert get_modelguard_plugin().enabled is False
        client = llm_factory.create_llm_client("deepseek", "deepseek-chat", api_key="sk-x")
        assert "deepseek.com" in client.kwargs["base_url"]
        assert client.kwargs["api_key"] == "sk-x"


class TestGatewayMode:
    def test_llm_client_kwargs_point_to_gateway(self):
        plugin = _plugin(_Recorder())
        kwargs = plugin.llm_client_kwargs()
        assert kwargs == {"base_url": "http://mg.local:8000/v1", "api_key": "mg_test_key"}

    def test_gateway_headers_injected_per_request(self):
        from integrations.modelguard import set_task_context, reset_task_context

        rec = _Recorder()
        plugin = _plugin(rec)
        tokens = set_task_context("task_abc", "alice")
        try:
            headers = plugin.dynamic_model_headers()
            assert headers["X-ModelGuard-Session"] == "vb_task_abc"
            assert headers["X-ModelGuard-App"] == "vibe-blog"
            assert headers["X-ModelGuard-User"] == "alice"

            # 真正发一个请求，验证 event hook 注入 header（上下文仍在任务线程内）
            client = plugin.build_http_client()
            client.post("http://mg.local:8000/v1/chat/completions", json={"model": "m"})
            sent = rec.requests[-1]
            assert sent.headers["x-modelguard-session"] == "vb_task_abc"
            assert sent.headers["x-modelguard-app"] == "vibe-blog"
            assert sent.headers["x-modelguard-user"] == "alice"
        finally:
            reset_task_context(tokens)

    def test_factory_uses_gateway_when_enabled(self, monkeypatch):
        from services import llm_factory

        class _FakeChat:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        monkeypatch.setattr(llm_factory, "ChatOpenAI", _FakeChat)
        plugin = _plugin(_Recorder())
        client = llm_factory.create_llm_client("deepseek", "deepseek-chat", api_key="sk-original")
        assert client.kwargs["base_url"] == "http://mg.local:8000/v1"
        assert client.kwargs["api_key"] == "mg_test_key"
        # http_client 带 event_hooks
        hooks = getattr(client.kwargs["http_client"], "_event_hooks", {})
        assert "request" in hooks

    def test_session_id_format(self):
        from integrations.modelguard import session_id_for

        assert session_id_for("task_123") == "vb_task_123"
        assert session_id_for("vb_already") == "vb_already"


class TestToolGate:
    def test_observe_mode_records_but_does_not_block(self):
        from services.blog_generator.tools.invoke import run_tool_with_retry
        from integrations.modelguard import reset_task_context, set_task_context

        rec = _Recorder({
            "/api/tool-gate/check": {"decision_id": "tdc_1", "decision": "deny", "allowed": False,
                                     "requires_approval": False, "reason": "blocked by policy", "severity": "high", "enforced": False},
        })
        plugin = _plugin(rec, tool_gate_mode="observe")
        tokens = set_task_context("task_tool", "bob")
        try:
            out = run_tool_with_retry(
                tool="search:zhipu", task_id="task_tool", step="researcher.search",
                args={"query": "hello", "max_results": 2},
                fn=lambda a: {"results": [1, 2]}, attempts=1, store=None, use_cache=False,
            )
        finally:
            reset_task_context(tokens)

        assert out["ok"] is True
        assert out["result"] == {"results": [1, 2]}
        assert rec.paths() == ["/api/tool-gate/check", "/api/tool-gate/executions"]
        check_body = json.loads(rec.requests[0].content)
        assert check_body["tool"] == "search:zhipu"
        assert check_body["session_id"] == "vb_task_tool"
        assert check_body["agent"] == "vibe-blog/researcher"
        assert rec.requests[0].headers["authorization"] == "Bearer mg_test_key"
        exec_body = json.loads(rec.requests[1].content)
        assert exec_body["status"] == "succeeded"
        assert exec_body["decision_id"] == "tdc_1"
        assert exec_body["session_id"] == "vb_task_tool"
        assert plugin.config.tool_gate_mode == "observe"

    def test_enforce_mode_denies_and_skips_http(self):
        from services.blog_generator.tools.invoke import STATUS_REJECTED, run_tool_with_retry
        from integrations.modelguard import set_task_context

        rec = _Recorder({
            "/api/tool-gate/check": {"decision_id": "tdc_2", "decision": "deny", "allowed": False,
                                     "reason": "tool denied", "severity": "critical", "enforced": True},
        })
        _plugin(rec, tool_gate_mode="enforce")
        called = {"n": 0}

        def fn(args):
            called["n"] += 1
            return {"x": 1}

        tokens = set_task_context("task_deny", None)
        try:
            out = run_tool_with_retry(
                tool="crawl:jina", task_id="task_deny", step="researcher.crawl",
                args={"url": "https://example.com/a", "max_results": 1},
                fn=fn, attempts=3, store=None, use_cache=False,
            )
        finally:
            from integrations.modelguard import reset_task_context
            reset_task_context(tokens)

        assert out["ok"] is False
        assert out["status"] == STATUS_REJECTED
        assert "toolgate" in out["error"]
        assert called["n"] == 0
        assert rec.paths() == ["/api/tool-gate/check"]

    def test_enforce_mode_allows_when_gate_allows(self):
        from services.blog_generator.tools.invoke import run_tool_with_retry

        rec = _Recorder({
            "/api/tool-gate/check": {"decision_id": "tdc_3", "decision": "allow", "allowed": True},
        })
        _plugin(rec, tool_gate_mode="enforce")
        out = run_tool_with_retry(
            tool="search:zhipu", task_id="", step="researcher.search",
            args={"query": "hi", "max_results": 1}, fn=lambda a: {"ok": 1}, attempts=1,
            store=None, use_cache=False,
        )
        assert out["ok"] is True

    def test_tool_gate_off_makes_no_calls(self):
        from services.blog_generator.tools.invoke import run_tool_with_retry

        rec = _Recorder()
        _plugin(rec, tool_gate_mode="off")
        out = run_tool_with_retry(
            tool="search:zhipu", task_id="", step="researcher.search",
            args={"query": "hi", "max_results": 1}, fn=lambda a: {"ok": 1}, attempts=1,
            store=None, use_cache=False,
        )
        assert out["ok"] is True
        assert rec.requests == []

    def test_fail_open_on_unreachable(self):
        def _boom(request):
            raise httpx.ConnectError("connection refused", request=request)

        from integrations.modelguard import ModelGuardPlugin, set_modelguard_plugin
        from services.blog_generator.tools.invoke import run_tool_with_retry

        plugin = ModelGuardPlugin(_cfg(tool_gate_mode="enforce", fail_open=True), transport=httpx.MockTransport(_boom))
        set_modelguard_plugin(plugin)
        out = run_tool_with_retry(
            tool="search:zhipu", task_id="", step="researcher.search",
            args={"query": "hi", "max_results": 1}, fn=lambda a: {"ok": 1}, attempts=1,
            store=None, use_cache=False,
        )
        assert out["ok"] is True


class TestAuditEvents:
    def test_emit_event_payload(self):
        rec = _Recorder({"/api/audit/events": {"ingested": 1, "event_ids": ["ev_1"], "sessions": ["vb_task_evt"]}})
        plugin = _plugin(rec)
        res = plugin.emit_event("task_evt", "agent.task_completed", {"topic": "AI", "word_count": 1000}, status="ok")
        assert res["ingested"] == 1
        body = json.loads(rec.requests[0].content)
        event = body["events"][0]
        assert event["session_id"] == "vb_task_evt"
        assert event["type"] == "agent.task_completed"
        assert event["agent"] == "vibe-blog"
        assert event["detail"]["topic"] == "AI"
        assert event["idempotency_key"] == "vb_task_evt:agent.task_completed"

    def test_task_manager_send_event_forwards_terminal_events(self):
        from services.task_service import TaskManager

        rec = _Recorder({"/api/audit/events": {"ingested": 1}})
        _plugin(rec)
        # 不能通过 TaskManager() 单例构造（会污染后续测试），用 object.__new__ 建隔离实例
        tm = object.__new__(TaskManager)
        tm._initialized = True
        tm.tasks = {}
        tm.queues = {}
        tm.event_stream = None
        from queue import Queue

        tm.queues["t_fwd"] = Queue()
        tm._publish_remote = lambda *a, **k: None
        tm.send_event("t_fwd", "complete", {"id": "t_fwd", "topic": "x"})
        tm.send_event("t_fwd", "log", {"message": "not terminal"})
        tm.send_event("t_fwd", "error", {"message": "boom", "recoverable": False})
        assert rec.paths() == ["/api/audit/events", "/api/audit/events"]
        types = [json.loads(r.content)["events"][0]["type"] for r in rec.requests]
        assert types == ["agent.task_completed", "agent.task_failed"]

    def test_audit_events_can_be_disabled(self):
        rec = _Recorder()
        plugin = _plugin(rec, audit_events=False)
        assert plugin.emit_event("t1", "agent.task_completed", {}) is None
        plugin.emit_task_event("t1", "complete", {})
        assert rec.requests == []


class TestCallbackMode:
    def test_callback_reports_litellm_payload(self):
        rec = _Recorder({"/api/integrations/litellm/logs": {"ingested": 1, "trace_ids": ["trc_1"]}})
        plugin = _plugin(rec, mode="callback")
        assert plugin.llm_client_kwargs() == {}
        tid = plugin.report_llm_call(
            model="deepseek-chat",
            messages=[{"role": "user", "content": "hi"}],
            response="hello",
            usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            latency_ms=120,
            task_id="task_cb",
            caller="writer",
        )
        assert tid == "trc_1"
        body = json.loads(rec.requests[0].content)
        assert body["model"] == "deepseek-chat"
        assert body["metadata"]["session_id"] == "vb_task_cb"
        assert body["metadata"]["agent"] == "writer"
        assert body["usage"]["total_tokens"] == 5

    def test_callback_hook_from_llm_chat(self, monkeypatch):
        from services.llm_service import LLMService

        rec = _Recorder({"/api/integrations/litellm/logs": {"ingested": 1, "trace_ids": ["trc_x"]}})
        _plugin(rec, mode="callback")
        svc = LLMService(provider_format="openai", openai_api_key="sk-x", text_model="gpt-4o")
        monkeypatch.setattr(svc, "_get_tier_info", lambda tier: (object(), "gpt-4o", 100))
        import utils.resilient_llm_caller as rlc

        monkeypatch.setattr(rlc, "resilient_chat", lambda model, messages, caller="": ("answer", {"attempts": 1}))
        out = svc.chat([{"role": "user", "content": "hi"}], caller="writer")
        assert out == "answer"
        assert rec.paths() == ["/api/integrations/litellm/logs"]
        body = json.loads(rec.requests[0].content)
        assert body["response"]["choices"][0]["message"]["content"] == "answer"
        assert body["latency_ms"] is not None

    def test_gateway_mode_does_not_send_callback(self, monkeypatch):
        from services.llm_service import LLMService

        rec = _Recorder()
        _plugin(rec, mode="gateway")
        svc = LLMService(provider_format="openai", openai_api_key="sk-x", text_model="gpt-4o")
        monkeypatch.setattr(svc, "_get_tier_info", lambda tier: (object(), "gpt-4o", 100))
        import utils.resilient_llm_caller as rlc

        monkeypatch.setattr(rlc, "resilient_chat", lambda model, messages, caller="": ("answer", {"attempts": 1}))
        assert svc.chat([{"role": "user", "content": "hi"}]) == "answer"
        assert rec.requests == []


class TestLLMServiceGatewayApply:
    def test_apply_gateway_to_llm_sets_base_url_and_key(self):
        from services.llm_service import LLMService

        plugin = _plugin(_Recorder())
        svc = LLMService(provider_format="openai", openai_api_key="sk-old", openai_api_base="http://old", text_model="gpt-4o")
        assert plugin.apply_gateway_to_llm(svc) is True
        assert svc._openai_api_base == "http://mg.local:8000/v1"
        assert svc._openai_api_key == "mg_test_key"
        assert svc._modelguard_plugin() is plugin

    def test_apply_gateway_noop_when_disabled(self):
        from integrations.modelguard import ModelGuardPlugin
        from services.llm_service import LLMService

        plugin = ModelGuardPlugin(_cfg(enabled=False))
        svc = LLMService(provider_format="openai", openai_api_key="sk-old", openai_api_base="http://old", text_model="gpt-4o")
        assert plugin.apply_gateway_to_llm(svc) is False
        assert svc._openai_api_base == "http://old"
