"""模型调用审计与成本观测（方案 §8 阶段 2：补齐模型及工具审计、成本观测和错误映射）。

- 所有 TS 主链路节点的模型调用经 `call_llm` 统一入口：优先使用 Python 现有 LLMService（沿用 ModelGuard 网关与重试），
  不可用时使用兼容 HTTP 模型网关（MODEL_GATEWAY_URL），都不可用时确定性降级（degraded=1）。
- 每次调用记录到 `workflow_llm_calls`（模型、用途、token、成本、延迟、是否降级、错误），按任务可汇总成本。
- 成本按模型单价表估算（LLM_PRICE_TABLE_JSON 覆盖；缺省用内置单价），token 缺失时用字符数近似。
- 错误映射：统一为 ERROR_CONTRACT 中的 code/retryable，供 TS 侧按 retryable/非重试 决定是否重试。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

from .store import WorkflowStore

logger = logging.getLogger(__name__)

# 模型单价（USD / 1K tokens）：输入、输出
DEFAULT_PRICE_TABLE: Dict[str, Dict[str, float]] = {
    "gpt-4o": {"input": 0.0025, "output": 0.01},
    "gpt-4o-mini": {"input": 0.00015, "output": 0.0006},
    "o3-mini": {"input": 0.0011, "output": 0.0044},
    "claude-sonnet-4-20250514": {"input": 0.003, "output": 0.015},
    "claude-3-5-sonnet-20241022": {"input": 0.003, "output": 0.015},
    "deepseek-chat": {"input": 0.00027, "output": 0.0011},
    "deepseek-reasoner": {"input": 0.00055, "output": 0.00219},
    "qwen3-max": {"input": 0.0012, "output": 0.006},
    "qwen3-235b-a22b": {"input": 0.0007, "output": 0.0028},
    "glm-4-plus": {"input": 0.0007, "output": 0.0007},
    "gemini-3.1-pro": {"input": 0.002, "output": 0.012},
    "gemini-2.5-pro": {"input": 0.00125, "output": 0.01},
    "default": {"input": 0.001, "output": 0.004},
}

# 错误映射契约（与 Phase 0 基线 §5.3 一致）
ERROR_CODES = {
    "invalid_input": {"retryable": False, "http": 400},
    "permission_denied": {"retryable": False, "http": 403},
    "tenant_denied": {"retryable": False, "http": 403},
    "not_found": {"retryable": False, "http": 404},
    "conflict": {"retryable": False, "http": 409},
    "approval_round_conflict": {"retryable": False, "http": 409},
    "llm_timeout": {"retryable": True, "http": 504},
    "llm_rate_limited": {"retryable": True, "http": 429},
    "llm_unavailable": {"retryable": True, "http": 503},
    "retrieval_unavailable": {"retryable": True, "http": 503},
    "degraded_fallback": {"retryable": False, "http": 200},
    "internal_error": {"retryable": True, "http": 500},
}


def map_error(code: str, message: str = "", detail: Dict[str, Any] | None = None) -> Dict[str, Any]:
    spec = ERROR_CODES.get(code) or ERROR_CODES["internal_error"]
    return {
        "ok": False,
        "error": {"code": code if code in ERROR_CODES else "internal_error", "message": str(message)[:500],
                  "retryable": spec["retryable"], "http_status": spec["http"], **(detail or {})},
    }


def _price_table() -> Dict[str, Dict[str, float]]:
    raw = os.getenv("LLM_PRICE_TABLE_JSON", "").strip()
    if not raw:
        return DEFAULT_PRICE_TABLE
    try:
        custom = json.loads(raw)
        if isinstance(custom, dict):
            merged = dict(DEFAULT_PRICE_TABLE)
            for model, price in custom.items():
                if isinstance(price, dict) and "input" in price and "output" in price:
                    merged[str(model)] = {"input": float(price["input"]), "output": float(price["output"])}
            return merged
    except Exception:
        logger.debug("LLM_PRICE_TABLE_JSON 解析失败，使用默认单价", exc_info=True)
    return DEFAULT_PRICE_TABLE


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    table = _price_table()
    price = table.get(model) or table.get("default") or {"input": 0.001, "output": 0.004}
    return round((prompt_tokens / 1000.0) * price["input"] + (completion_tokens / 1000.0) * price["output"], 8)


def _approx_tokens(text: str) -> int:
    """无 tokenizer 时的近似：CJK 字符按 1 token，其它按 4 字符 1 token。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    other = len(text) - cjk
    return int(cjk + other / 4)


def _extract_usage(resp: Any) -> Dict[str, int]:
    """从不同形态的 LLM 响应中提取 token 用量。"""
    usage = None
    if isinstance(resp, dict):
        usage = resp.get("usage")
    else:
        usage = getattr(resp, "usage_metadata", None) or getattr(resp, "usage", None)
    if not usage:
        return {}
    if isinstance(usage, dict):
        return {
            "prompt_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        }
    return {
        "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0),
        "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
    }


def _get_llm_service():
    """经模块属性取服务（不用 `from services import ...`，避免包级缓存绕过测试/运行时替换）。"""
    import services.llm_service as llm_module

    return llm_module.get_llm_service()


def _active_model() -> str:
    try:
        svc = _get_llm_service()
        if svc is not None:
            return str(getattr(svc, "text_model", "") or getattr(svc, "smart_model", "") or "")
    except Exception:
        pass
    return os.getenv("LLM_MODEL", "") or "unknown"


def _call_python_llm(messages: List[Dict[str, str]], *, model: str, temperature: float, json_mode: bool) -> Optional[str]:
    svc = _get_llm_service()
    if svc is None:
        return None
    kwargs: Dict[str, Any] = {"messages": messages, "temperature": temperature}
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    return svc.chat(**kwargs)


def _call_http_gateway(messages: List[Dict[str, str]], *, model: str, temperature: float, json_mode: bool,
                       timeout_s: float) -> Optional[Dict[str, Any]]:
    """OpenAI 兼容的模型网关（MODEL_GATEWAY_URL）；返回 {content, usage, model}。"""
    url = os.getenv("MODEL_GATEWAY_URL", "").strip()
    if not url:
        return None
    import httpx

    base = url.rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: Dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    resp = httpx.post(endpoint, json=payload, headers=headers, timeout=timeout_s)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    content = ""
    if choices:
        content = ((choices[0].get("message") or {}).get("content")) or ""
    return {"content": content, "usage": data.get("usage") or {}, "model": data.get("model") or model}


def _parse_json_lenient(text: str) -> Optional[Any]:
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except ValueError:
            pass
    return None


class LlmGateway:
    """统一模型调用 + 审计 + 成本观测（按任务记录到 workflow_llm_calls）。"""

    def __init__(self, store: Optional[WorkflowStore] = None):
        self.store = store or WorkflowStore()

    def call(
        self,
        task_id: str,
        *,
        purpose: str,
        messages: List[Dict[str, str]],
        json_mode: bool = False,
        temperature: float = 0.7,
        model: str = "",
        timeout_s: float = 120.0,
        tenant_id: str = "",
        workspace_id: str = "",
        owner_id: str = "",
    ) -> Dict[str, Any]:
        """调用模型并记录审计；返回 {ok, content, json, degraded, error, model, usage, latency_ms}。

        不会抛异常（错误映射为 error code，调用方按 retryable 决定是否重试）。
        """
        started = time.monotonic()
        chosen_model = model or _active_model()
        prompt_text = "\n".join(str(m.get("content") or "") for m in messages)
        prompt_tokens_est = _approx_tokens(prompt_text)
        backend = "none"
        content: Optional[str] = None
        usage: Dict[str, int] = {}
        error_code = ""
        error_msg = ""
        status = "ok"

        if os.getenv("WORKFLOW_LLM_GATEWAY", "python").lower() in ("python", "auto", "1", "true"):
            try:
                content = _call_python_llm(messages, model=chosen_model, temperature=temperature, json_mode=json_mode)
                if content:
                    backend = "python_llm"
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                error_code = _classify_llm_error(err_text)
                error_msg = err_text
                logger.warning("Python LLM 调用失败 purpose=%s: %s", purpose, err_text)
        if not content:
            try:
                gw = _call_http_gateway(messages, model=chosen_model, temperature=temperature, json_mode=json_mode, timeout_s=timeout_s)
                if gw and gw.get("content"):
                    content = gw["content"]
                    usage = gw.get("usage") or {}
                    chosen_model = gw.get("model") or chosen_model
                    backend = "http_gateway"
                    error_code = ""
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                if not error_code:
                    error_code = _classify_llm_error(err_text)
                    error_msg = err_text
                logger.warning("模型网关调用失败 purpose=%s: %s", purpose, err_text)

        degraded = False
        if not content:
            degraded = True
            status = "degraded"
            if not error_code:
                error_code = "llm_unavailable"
            content = None

        if degraded:
            prompt_tokens = prompt_tokens_est
            completion_tokens = 0
        else:
            prompt_tokens = int(usage.get("prompt_tokens") or 0) or prompt_tokens_est
            completion_tokens = int(usage.get("completion_tokens") or 0) or _approx_tokens(content or "")
            if not usage.get("prompt_tokens"):
                usage["prompt_tokens"] = prompt_tokens
            if not usage.get("completion_tokens"):
                usage["completion_tokens"] = completion_tokens
            usage["total_tokens"] = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        latency_ms = int((time.monotonic() - started) * 1000)
        cost = 0.0 if degraded else estimate_cost(chosen_model, prompt_tokens, completion_tokens)
        try:
            self.store.record_llm_call(
                task_id, purpose=purpose, caller=f"workflow_ts:{purpose}", model=chosen_model, status=status,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens, cost_usd=cost, latency_ms=latency_ms,
                degraded=degraded, error=error_msg or error_code,
                tenant_id=tenant_id, workspace_id=workspace_id, owner_id=owner_id,
            )
        except Exception:
            logger.debug("记录 LLM 审计失败 task=%s", task_id, exc_info=True)
        parsed = _parse_json_lenient(content or "") if json_mode and not degraded else None
        out: Dict[str, Any] = {
            "ok": not degraded,
            "content": content,
            "json": parsed,
            "degraded": degraded,
            "backend": backend,
            "model": chosen_model,
            "usage": usage,
            "cost_usd": cost,
            "latency_ms": latency_ms,
        }
        if degraded:
            out["error"] = {"code": error_code, "message": error_msg[:300], "retryable": bool(ERROR_CODES.get(error_code, {}).get("retryable", True))}
        return out


def _classify_llm_error(text: str) -> str:
    low = (text or "").lower()
    if "timeout" in low or "timed out" in low:
        return "llm_timeout"
    if "rate limit" in low or "429" in low or "too many requests" in low:
        return "llm_rate_limited"
    if "401" in low or "403" in low or "invalid api key" in low or "unauthorized" in low:
        return "llm_unavailable"
    if "context" in low and "length" in low:
        return "invalid_input"
    return "llm_unavailable"


def get_llm_gateway(store: Optional[WorkflowStore] = None) -> LlmGateway:
    return LlmGateway(store=store)
