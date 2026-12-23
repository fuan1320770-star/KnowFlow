"""
ModelGuard 插件（阶段 F，§2.11）。

职责（都走 try/except + 超时，失败按 `MODELGUARD_FAIL_OPEN` 降级，默认不阻断生成）：
- `session_id_for(task_id)` → `vb_<task_id>`（网关 Trace、ToolGate、审计事件统一）
- `llm_client_kwargs()` → 网关模式下的 `{base_url, api_key}` + 动态请求头钩子
- `before_tool_call(...)` / `after_tool_call(...)` → ToolGate `/api/tool-gate/check` 与 `/executions`
- `emit_event(task_id, type, payload)` → `POST /api/audit/events`
- `report_llm_call(...)` → callback 模式的 LiteLLM 兼容 Trace 上报 `/api/integrations/litellm/logs`

默认 `MODELGUARD_ENABLED=false` 时 `get_modelguard_plugin()` 返回一个 no-op 单例。
"""
from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import httpx

from .config import ModelGuardConfig

logger = logging.getLogger(__name__)

# 当前任务的 ModelGuard 会话上下文（由 blog_service / worker_runtime 在任务线程内设置）
_current_task_id: contextvars.ContextVar[str] = contextvars.ContextVar("mg_task_id", default="")
_current_user_id: contextvars.ContextVar[str] = contextvars.ContextVar("mg_user_id", default="")

DECISION_ALLOW = "allow"
DECISION_DENY = "deny"
DECISION_REQUIRE_APPROVAL = "require_approval"


def session_id_for(task_id: str) -> str:
    if not task_id:
        return ""
    return task_id if task_id.startswith("vb_") else f"vb_{task_id}"


def set_task_context(task_id: Optional[str], user_id: Optional[str] = None):
    """在任务线程内绑定 ModelGuard 会话上下文；返回 (task_token, user_token) 供 reset。"""
    t_tok = _current_task_id.set(task_id or "")
    u_tok = _current_user_id.set(user_id or "")
    return t_tok, u_tok


def reset_task_context(tokens) -> None:
    try:
        t_tok, u_tok = tokens
        _current_task_id.reset(t_tok)
        _current_user_id.reset(u_tok)
    except Exception:
        pass


def current_task_id() -> str:
    return _current_task_id.get() or ""


def current_user_id() -> str:
    return _current_user_id.get() or ""


@dataclass
class ToolDecision:
    decision: str = DECISION_ALLOW
    allowed: bool = True
    reason: str = ""
    severity: str = ""
    decision_id: Optional[str] = None
    enforced: bool = False
    call_id: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def requires_approval(self) -> bool:
        return self.decision == DECISION_REQUIRE_APPROVAL


class ModelGuardPlugin:
    """vibe-blog 的 ModelGuard 插件。启用与否由 `config.enabled` 决定。"""

    def __init__(self, config: Optional[ModelGuardConfig] = None, transport: Optional[httpx.BaseTransport] = None):
        self.config = config or ModelGuardConfig.from_env()
        self._transport = transport
        self._client_lock = threading.Lock()
        self._client: Optional[httpx.Client] = None

    # ── 基础 ──

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def mode(self) -> str:
        return (self.config.mode or "gateway").lower()

    def session_id_for(self, task_id: Optional[str]) -> str:
        return session_id_for(task_id or current_task_id())

    def _http(self) -> httpx.Client:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    kwargs = {
                        "timeout": httpx.Timeout(self.config.timeout_seconds),
                        "trust_env": False,
                    }
                    if self._transport is not None:
                        kwargs["transport"] = self._transport
                    self._client = httpx.Client(**kwargs)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _post(self, path: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
        """JSON POST 到 ModelGuard；失败按 fail_open 返回 None 或抛出。"""
        if not self.enabled:
            return None
        url = f"{self.config.base_url}{path}"
        merged = {"Content-Type": "application/json", **self.config.auth_headers()}
        if headers:
            merged.update(headers)
        try:
            resp = self._http().post(url, json=payload, headers=merged)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            try:
                return resp.json()
            except ValueError:
                return {}
        except Exception as exc:
            if self.config.fail_open:
                logger.warning("ModelGuard 调用失败（fail-open 忽略） %s: %s", path, exc)
                return None
            raise

    # ── LLM 网关 ──

    def llm_client_kwargs(self) -> Dict[str, Any]:
        """gateway 模式下覆盖 LLMService 的 base_url/api_key；未启用或 callback 模式返回空。"""
        if not self.enabled or self.mode != "gateway":
            return {}
        kwargs: Dict[str, Any] = {"base_url": self.config.gateway_base_url}
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key
        return kwargs

    def apply_gateway_to_llm(self, llm_service) -> bool:
        """把网关地址/密钥与动态请求头钩子挂到 LLMService 实例上；返回是否生效。"""
        kwargs = self.llm_client_kwargs()
        if not kwargs:
            return False
        try:
            llm_service._openai_api_base = kwargs["base_url"]
            if "api_key" in kwargs:
                llm_service._openai_api_key = kwargs["api_key"]
            llm_service._modelguard_plugin_instance = self
            return True
        except Exception as exc:
            logger.warning("ModelGuard 网关挂载 LLMService 失败: %s", exc)
            return False

    def build_http_client(self, timeout: float = 300.0) -> httpx.Client:
        """给 LangChain ChatOpenAI 用的 httpx.Client：每次请求时动态注入会话/用户头。"""
        plugin = self

        def _hook(request: httpx.Request) -> None:
            try:
                for key, value in plugin.dynamic_model_headers().items():
                    request.headers[key] = value
            except Exception:
                pass

        kwargs = {
            "timeout": httpx.Timeout(timeout=timeout, connect=10.0),
            "event_hooks": {"request": [_hook]},
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        else:
            kwargs["proxy"] = None
        return httpx.Client(**kwargs)

    def dynamic_model_headers(self) -> Dict[str, str]:
        """由 LLMService 的 httpx event hook 在每次请求时调用。"""
        if not self.enabled:
            return {}
        task_id = current_task_id()
        return self.config.headers_for_session(
            session_id=session_id_for(task_id) if task_id else None,
            user_id=current_user_id() or None,
        )

    # ── callback 模式（非网关直连旁路观测） ──

    def report_llm_call(
        self,
        *,
        model: str,
        messages: Any,
        response: Any = None,
        usage: Optional[Dict[str, int]] = None,
        latency_ms: Optional[int] = None,
        error: Optional[str] = None,
        status: str = "success",
        task_id: Optional[str] = None,
        user_id: Optional[str] = None,
        caller: str = "",
    ) -> Optional[str]:
        """callback 模式：以 LiteLLM StandardLoggingPayload 兼容格式上报 Trace。"""
        if not self.enabled or self.mode != "callback":
            return None
        tid = task_id or current_task_id()
        sid = session_id_for(tid) if tid else f"vb_llm_{uuid.uuid4().hex[:8]}"
        payload = {
            "model": model,
            "messages": messages if isinstance(messages, list) else [],
            "response": response if isinstance(response, dict) else {"choices": [{"message": {"role": "assistant", "content": response or ""}}]},
            "usage": usage or {},
            "latency_ms": latency_ms,
            "status": status,
            "error": error,
            "metadata": {
                "session_id": sid,
                "user_id": user_id or current_user_id() or None,
                "agent": caller or "vibe-blog",
                "app": self.config.app,
            },
        }
        res = self._post("/api/integrations/litellm/logs", payload)
        if res:
            return (res.get("trace_ids") or [None])[0]
        return None

    # ── 工具调用（ToolGate） ──

    def before_tool_call(
        self,
        tool: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        node: str = "",
        task_id: Optional[str] = None,
        step: str = "",
        call_id: Optional[str] = None,
    ) -> ToolDecision:
        """ToolGate `/api/tool-gate/check`；`observe` 模式只记录不改行为，`enforce` 模式 deny 时阻断。"""
        if not self.enabled or self.config.tool_gate_mode == "off":
            return ToolDecision()
        tid = task_id or current_task_id()
        sid = self.session_id_for(tid) if tid else None
        call_id = call_id or f"vb_{tid or 'anon'}_{step or 'tool'}_{uuid.uuid4().hex[:8]}"
        payload = {
            "tool": tool,
            "arguments": args or {},
            "session_id": sid,
            "agent": f"{self.config.app}/{node}" if node else self.config.app,
            "call_id": call_id,
            "idempotency_key": f"{call_id}:check"[:160],
        }
        res = self._post("/api/tool-gate/check", payload, headers={"Idempotency-Key": payload["idempotency_key"]})
        if not res:
            # ModelGuard 不可达：fail_open 放行；否则按配置阻断
            if self.config.fail_open:
                return ToolDecision(decision=DECISION_ALLOW, allowed=True, reason="modelguard-unreachable")
            return ToolDecision(decision=DECISION_DENY, allowed=False, reason="modelguard-unreachable")
        decision = str(res.get("decision") or DECISION_ALLOW)
        if res.get("requires_approval"):
            decision = DECISION_REQUIRE_APPROVAL
        # observe 模式只记录不改行为：无论网关判定为何都放行
        observe = self.config.tool_gate_mode != "enforce"
        td = ToolDecision(
            decision=decision,
            allowed=True if observe else (decision == DECISION_ALLOW),
            reason=str(res.get("reason") or ""),
            severity=str(res.get("severity") or ""),
            decision_id=res.get("decision_id"),
            enforced=bool(res.get("enforced")),
            raw=res if isinstance(res, dict) else {},
        )
        td.call_id = call_id
        return td

    def after_tool_call(
        self,
        tool: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        result: Any = None,
        status: str = "succeeded",
        task_id: Optional[str] = None,
        node: str = "",
        step: str = "",
        decision: Optional[ToolDecision] = None,
        latency_ms: Optional[int] = None,
        error: Optional[str] = None,
        call_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """ToolGate `/api/tool-gate/executions` 上报执行回执。"""
        if not self.enabled or self.config.tool_gate_mode == "off":
            return None
        tid = task_id or current_task_id()
        sid = self.session_id_for(tid) if tid else None
        if not call_id and decision is not None:
            call_id = getattr(decision, "call_id", None)
        if not call_id:
            call_id = f"vb_{tid or 'anon'}_{step or 'tool'}_{uuid.uuid4().hex[:8]}"
        payload = {
            "tool": tool,
            "arguments": args or {},
            "session_id": sid,
            "agent": f"{self.config.app}/{node}" if node else self.config.app,
            "call_id": call_id,
            "decision_id": getattr(decision, "decision_id", None) if decision is not None else None,
            "status": status,
            "duration_ms": latency_ms,
            "result_summary": _summarize(result),
            "error": (error or None) and str(error)[:2000],
            "source": "vibe-blog",
            "phase": "report",
        }
        return self._post("/api/tool-gate/executions", payload)

    # ── 审计事件 ──

    def emit_event(
        self,
        task_id: Optional[str],
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        severity: str = "info",
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """`POST /api/audit/events`（type=agent.task_completed/failed/cancelled 等）。"""
        if not self.enabled or not self.config.audit_events:
            return None
        tid = task_id or current_task_id()
        sid = self.session_id_for(tid) if tid else None
        if not sid:
            return None
        event = {
            "session_id": sid,
            "type": event_type,
            "source": "agent",
            "agent": self.config.app,
            "severity": severity,
            "status": status or "ok",
            "detail": dict(payload or {}),
            "idempotency_key": f"{sid}:{event_type}"[:160],
        }
        return self._post("/api/audit/events", {"events": [event]})

    def emit_task_event(self, task_id: str, event: str, data: Optional[Dict[str, Any]] = None) -> None:
        """TaskManager.send_event 的转发钩子：只上报终态事件，失败静默。"""
        if not self.enabled or not self.config.audit_events:
            return
        mapping = {
            "complete": ("agent.task_completed", "ok"),
            "error": ("agent.task_failed", "error"),
            "cancelled": ("agent.task_cancelled", "warn"),
        }
        mapped = mapping.get(event)
        if not mapped:
            return
        event_type, status = mapped
        data = data or {}
        detail = {k: v for k, v in data.items() if k in ("topic", "word_count", "duration_ms", "error", "message", "stage", "recoverable")}
        if "message" in data and "error" not in detail:
            detail["error"] = data.get("message")
        try:
            self.emit_event(
                task_id, event_type, detail,
                severity="error" if status == "error" else ("warning" if status == "warn" else "info"),
                status=status,
            )
        except Exception:
            pass


def _summarize(result: Any, limit: int = 500) -> str:
    if result is None:
        return ""
    try:
        import json

        if isinstance(result, (dict, list)):
            text = json.dumps(result, ensure_ascii=False, default=str)
        else:
            text = str(result)
    except Exception:
        text = str(result)
    return text[:limit]


# ── 全局单例 ──

_plugin: Optional[ModelGuardPlugin] = None


def get_modelguard_plugin() -> ModelGuardPlugin:
    global _plugin
    if _plugin is None:
        _plugin = ModelGuardPlugin(ModelGuardConfig.from_env())
    return _plugin


def set_modelguard_plugin(plugin: Optional[ModelGuardPlugin]) -> None:
    global _plugin
    _plugin = plugin


def reset_modelguard_plugin() -> None:
    global _plugin
    if _plugin is not None:
        _plugin.close()
    _plugin = None
