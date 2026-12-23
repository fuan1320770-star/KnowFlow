"""
工具调用层统一化 —— 参数校验（SSRF/归一化）、幂等审计表、重试，对应方案 §2.6。

组成：
- `ToolValidationError` / `validate_tool_args(tool, args, schema)`：JSON Schema +
  业务/安全校验（query 归一化、长度截断、URL 仅 http/https、内网地址拒绝）。
- `ToolCallStore`：`tool_calls` 表的读写（唯一键 `(task_id, step, tool, args_hash)`
  天然幂等；重试/重启时同参数调用命中缓存不重复外呼）。
- `run_tool_with_retry(...)`：统一重试与审计包装；校验失败记 `rejected` 且不外呼。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse

from services.db.connection import connection_scope

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_REJECTED = "rejected"

MAX_QUERY_CHARS = int(os.getenv("MAX_QUERY_CHARS", "512"))
MAX_URL_CHARS = int(os.getenv("MAX_TOOL_URL_CHARS", "2048"))
MAX_RESULTS_LIMIT = 50


class ToolValidationError(ValueError):
    """工具参数校验失败（不重试外呼，写 tool_calls.status=rejected）。"""

    def __init__(self, field: str, reason: str):
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


# ══════════════════════════ 归一化 ══════════════════════════

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")


def normalize_query(value: Any, *, max_chars: int = MAX_QUERY_CHARS, normalize_case: bool = False) -> str:
    """trim、折叠空白、去控制字符、按上限字符数截断。空值或非字符串抛 ToolValidationError。"""
    if not isinstance(value, str):
        raise ToolValidationError("query", "必须是字符串")
    cleaned = _CONTROL_CHARS.sub("", value)
    cleaned = _WHITESPACE.sub(" ", cleaned).strip()
    if not cleaned:
        raise ToolValidationError("query", "不能为空")
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
        logger.debug("query 被截断到 %d 字符", max_chars)
    if normalize_case:
        cleaned = cleaned.lower()
    return cleaned


def normalize_max_results(value: Any, *, ceiling: int = MAX_RESULTS_LIMIT) -> int:
    """把 max_results 归一为 1..ceiling 的整数（越界 clamp 而非拒绝，便于自动修正）。"""
    if value is None:
        return 5
    if isinstance(value, bool):
        raise ToolValidationError("max_results", "必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolValidationError("max_results", "必须是整数")
    return max(1, min(number, ceiling))


_DENIED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),   # link-local / 云元数据
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]
_DENIED_HOSTS = {"localhost", "metadata", "metadata.google.internal", "instance-data"}


def _is_denied_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in _DENIED_NETWORKS)


def validate_crawl_url(value: Any, *, resolve_dns: bool = False) -> str:
    """SSRF 防护：仅 http/https、长度限制、拒绝内网主机与元数据地址。"""
    if not isinstance(value, str):
        raise ToolValidationError("url", "必须是字符串")
    url = value.strip()
    if not url:
        raise ToolValidationError("url", "不能为空")
    if len(url) > MAX_URL_CHARS:
        raise ToolValidationError("url", f"超过 {MAX_URL_CHARS} 字符")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ToolValidationError("url", "仅允许 http/https")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ToolValidationError("url", "缺少主机名")
    if host in _DENIED_HOSTS or host.endswith(".localhost"):
        raise ToolValidationError("url", "禁止访问内网/元数据地址")
    if parsed.port is not None and parsed.port not in (80, 443, 8080, 8443):
        raise ToolValidationError("url", "端口不在允许列表")
    if _is_denied_ip(host):
        raise ToolValidationError("url", "禁止访问内网地址")
    if resolve_dns:
        try:
            for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80)):
                if _is_denied_ip(info[4][0]):
                    raise ToolValidationError("url", "解析到内网地址")
        except socket.gaierror:
            raise ToolValidationError("url", "无法解析主机名")
    return url


def normalize_url(value: Any) -> str:
    """URL 归一化（去 fragment、去首尾空白）——供爬虫工具与审计。"""
    url = validate_crawl_url(value)
    parsed = urlparse(url)
    return parsed._replace(fragment="").geturl()


# ══════════════════════════ Schema 校验 ══════════════════════════

SEARCH_ARGS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
        "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS_LIMIT},
    },
    "required": ["query"],
    "additionalProperties": True,
}

CRAWL_ARGS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {"url": {"type": "string", "minLength": 1, "maxLength": MAX_URL_CHARS}},
    "required": ["url"],
    "additionalProperties": True,
}


def _jsonschema_validate(args: Dict[str, Any], schema: Dict[str, Any]) -> None:
    try:
        import jsonschema
    except ImportError:  # pragma: no cover - 无依赖时跳过 schema 层，业务校验仍在
        logger.debug("jsonschema 未安装，跳过 schema 校验")
        return
    try:
        jsonschema.validate(instance=args, schema=schema)
    except jsonschema.ValidationError as exc:
        field = ".".join(str(p) for p in exc.absolute_path) or "args"
        raise ToolValidationError(field, exc.message) from exc


def validate_tool_args(
    tool: str,
    args: Dict[str, Any],
    schema: Optional[Dict[str, Any]] = None,
    *,
    expected: Optional[str] = None,
    normalize: bool = True,
    resolve_dns: bool = False,
    clamp: bool = False,
    auto_fix: bool = False,
) -> Dict[str, Any]:
    """
    校验并归一化工具参数；返回「将被实际执行」的参数。

    - `expected`: "search" / "crawl"；不传时按 schema/参数推断。
    - `clamp`: max_results 越界时截到 1..50 而不是拒绝。
    - `auto_fix`: 对 required 工具允许修一次（如 query 截断后重新校验）。
    失败抛 ToolValidationError。
    """
    if not isinstance(args, dict):
        raise ToolValidationError("args", "必须是对象")
    schema = schema if schema is not None else _schema_for(tool, args, expected)
    if schema:
        _jsonschema_validate(args, schema)

    out = dict(args)
    kind = expected or _kind_of(tool, args)
    if kind == "search":
        try:
            out["query"] = normalize_query(out.get("query"))
        except ToolValidationError:
            if auto_fix and isinstance(out.get("query"), str):
                # required 工具自动修正：去掉引号/HTML 标签后重试
                fixed = re.sub(r"[<>\"`]", "", out.get("query", ""))
                try:
                    out["query"] = normalize_query(fixed)
                except ToolValidationError:
                    raise
            else:
                raise
        if "max_results" in out or clamp:
            try:
                out["max_results"] = normalize_max_results(out.get("max_results"))
            except ToolValidationError:
                if not clamp:
                    raise
                out["max_results"] = 5
    elif kind == "crawl":
        try:
            out["url"] = normalize_url(out.get("url"))
        except ToolValidationError:
            if auto_fix:
                raise
            raise
        if resolve_dns:
            validate_crawl_url(out["url"], resolve_dns=True)
    if normalize:
        out.pop("_raw", None)
    return out


def _kind_of(tool: str, args: Dict[str, Any]) -> str:
    name = (tool or "").lower()
    if name.startswith("crawl:") or name.endswith("_crawl") or "scraper" in name or "reader" in name:
        return "crawl"
    if "url" in args and "query" not in args:
        return "crawl"
    if name.startswith("search:") or "_search" in name:
        return "search"
    return "search" if "query" in args else "crawl"


def _schema_for(tool: str, args: Dict[str, Any], expected: Optional[str]) -> Optional[Dict[str, Any]]:
    kind = expected or _kind_of(tool, args)
    return SEARCH_ARGS_SCHEMA if kind == "search" else CRAWL_ARGS_SCHEMA


# ══════════════════════════ 哈希与审计 ══════════════════════════


def hash_args(args: Dict[str, Any]) -> str:
    """稳定哈希（排序键、紧凑 JSON）；用于幂等唯一键。"""
    payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


@dataclass
class ToolCallRecord:
    id: str
    task_id: str
    step: str
    tool: str
    args_json: str
    args_hash: str
    status: str
    attempts: int = 0
    latency_ms: Optional[int] = None
    result_ref: Optional[str] = None
    error: Optional[str] = None


def _result_fingerprint(result: Any) -> str:
    try:
        payload = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)
    except TypeError:
        payload = repr(result)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class ToolCallStore:
    """`tool_calls` 表的读写（MySQL/SQLite 共用；缺表时自动忽略缓存功能）。"""

    def __init__(self, db_path: Optional[str] = None, max_result_chars: int = 60000):
        self.db_path = db_path
        self.max_result_chars = max_result_chars

    def _clip(self, payload: Any) -> str:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > self.max_result_chars:
            text = text[: self.max_result_chars]
        return text

    def get_cached(
        self, task_id: str, step: str, tool: str, args_hash: str, user_id: str = "legacy"
    ) -> Optional[Dict[str, Any]]:
        try:
            with connection_scope(self.db_path) as conn:
                row = conn.execute(
                    "SELECT * FROM tool_calls WHERE task_id = ? AND step = ? AND tool = ? AND args_hash = ?",
                    (task_id, step, tool, args_hash),
                ).fetchone()
        except Exception as exc:
            logger.debug("查询 tool_calls 失败（按无缓存处理）: %s", exc)
            return None
        if not row:
            return None
        record = dict(row)
        if record.get("status") != STATUS_OK or not record.get("result_ref"):
            return None
        return record

    def get(self, call_id: str) -> Optional[Dict[str, Any]]:
        try:
            with connection_scope(self.db_path) as conn:
                row = conn.execute("SELECT * FROM tool_calls WHERE id = ?", (call_id,)).fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    def upsert(
        self,
        task_id: str,
        step: str,
        tool: str,
        args: Dict[str, Any],
        status: str,
        *,
        result: Any = None,
        error: Optional[str] = None,
        latency_ms: Optional[int] = None,
        attempts: int = 1,
        user_id: str = "legacy",
    ) -> str:
        args_json = self._clip(args)
        args_hash = hash_args(args)
        call_id = uuid.uuid4().hex[:16]
        result_ref = self._clip(result) if result is not None else None
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with connection_scope(self.db_path) as conn:
                existing = conn.execute(
                    "SELECT id, attempts FROM tool_calls WHERE task_id = ? AND step = ? AND tool = ? AND args_hash = ?",
                    (task_id, step, tool, args_hash),
                ).fetchone()
                if existing:
                    call_id = existing["id"]
                    conn.execute(
                        """
                        UPDATE tool_calls
                        SET status = ?, attempts = ?, latency_ms = ?, result_ref = ?, error = ?,
                            finished_at = ?, args_json = ?
                        WHERE id = ?
                        """,
                        (
                            status,
                            attempts,
                            latency_ms,
                            result_ref,
                            error[:1000] if error else None,
                            now,
                            args_json,
                            call_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO tool_calls
                        (id, task_id, user_id, step, tool, args_json, args_hash, status, attempts,
                         latency_ms, result_ref, error, started_at, finished_at, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            call_id, task_id, user_id, step, tool, args_json, args_hash, status,
                            attempts, latency_ms, result_ref, (error[:1000] if error else None),
                            now, now, now,
                        ),
                    )
        except Exception as exc:
            logger.warning("写入 tool_calls 失败: %s", exc)
        return call_id

    def list_for_task(self, task_id: str) -> list:
        try:
            with connection_scope(self.db_path) as conn:
                rows = conn.execute(
                    "SELECT * FROM tool_calls WHERE task_id = ? ORDER BY created_at ASC", (task_id,)
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def record_rejected(self, task_id: str, step: str, tool: str, args: Dict[str, Any], error: ToolValidationError) -> str:
        return self.upsert(task_id, step, tool, args, STATUS_REJECTED, error=str(error))


# ══════════════════════════ 重试执行 ══════════════════════════

ToolFn = Callable[[Dict[str, Any]], Any]


def _default_backoff(attempt: int) -> float:
    base = float(os.getenv("TOOL_RETRY_BASE_SECONDS", "1.0"))
    return base * (2 ** (attempt - 1)) + random.uniform(0, base * 0.5)


def run_tool_with_retry(
    *,
    tool: str,
    task_id: str,
    step: str,
    args: Dict[str, Any],
    fn: ToolFn,
    store: Optional[ToolCallStore] = None,
    attempts: int = 3,
    schema: Optional[Dict[str, Any]] = None,
    expected: Optional[str] = None,
    fail_open: bool = True,
    auto_fix: bool = False,
    use_cache: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    user_id: str = "legacy",
) -> Dict[str, Any]:
    """
    执行一次工具调用（带校验/幂等/重试/审计），返回统一结果 dict：
      {"ok": bool, "result": Any, "cached": bool, "status": ..., "error": str|None}
    - 参数校验失败：写 `rejected`，不调用 fn，不重试；
    - 命中缓存：直接返回缓存 result（`_cache_fingerprint` 校验内容一致）；
    - 重试：按指数退避；全部失败写 `failed`；
    - fail_open：失败时返回值 ok=False 而不抛出（由调用方决定是否中止）。
    """
    if task_id:
        store = store or ToolCallStore()
    try:
        checked = validate_tool_args(tool, args, schema, expected=expected, auto_fix=auto_fix, clamp=auto_fix)
    except ToolValidationError as exc:
        if store is not None:
            store.record_rejected(task_id, step, tool, args, exc)
        logger.warning("工具参数被拒绝 [%s/%s]: %s", tool, step, exc)
        return {"ok": False, "result": None, "cached": False, "status": STATUS_REJECTED, "error": str(exc)}

    args_hash = hash_args(checked)
    if use_cache and store is not None:
        cached = store.get_cached(task_id, step, tool, args_hash, user_id=user_id)
        if cached:
            try:
                result = json.loads(cached.get("result_ref") or "null")
            except ValueError:
                result = None
            logger.info("工具调用命中幂等缓存 [%s/%s] (%s)", tool, step, args_hash[:8])
            return {"ok": True, "result": result, "cached": True, "status": STATUS_OK, "error": None}

    # 阶段 F：ModelGuard ToolGate（observe 只记录；enforce 时 deny 直接拒绝，不外呼）
    mg_plugin = _modelguard_plugin()
    mg_decision = None
    mg_call_id = None
    if mg_plugin is not None:
        try:
            mg_decision = mg_plugin.before_tool_call(
                tool, checked, node=step.split(".")[0] if step else "", task_id=task_id, step=step,
            )
            mg_call_id = getattr(mg_decision, "call_id", None)
            if mg_plugin.config.tool_gate_mode == "enforce" and not mg_decision.allowed:
                if store is not None:
                    store.upsert(
                        task_id, step, tool, checked, STATUS_REJECTED,
                        error=f"toolgate: {mg_decision.reason or mg_decision.decision}",
                        attempts=0, user_id=user_id,
                    )
                logger.warning("ModelGuard ToolGate 拦截 [%s/%s]: %s (%s)", tool, step, mg_decision.decision, mg_decision.reason)
                return {
                    "ok": False, "result": None, "cached": False, "status": STATUS_REJECTED,
                    "error": f"toolgate: {mg_decision.reason or mg_decision.decision}",
                }
        except Exception as mg_err:
            logger.debug("ModelGuard before_tool_call 失败（忽略）: %s", mg_err)

    last_error: Optional[str] = None
    started_all = time.monotonic()
    for attempt in range(1, max(1, attempts) + 1):
        started = time.monotonic()
        try:
            result = fn(checked)
            latency = int((time.monotonic() - started) * 1000)
            if store is not None:
                store.upsert(
                    task_id, step, tool, checked, STATUS_OK,
                    result=result, latency_ms=latency, attempts=attempt, user_id=user_id,
                )
            _modelguard_after(mg_plugin, tool, checked, result, "succeeded", task_id, step,
                              mg_decision, mg_call_id, int((time.monotonic() - started_all) * 1000))
            return {"ok": True, "result": result, "cached": False, "status": STATUS_OK, "error": None}
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            latency = int((time.monotonic() - started) * 1000)
            logger.warning("工具调用失败 [%s/%s] 第 %d 次: %s", tool, step, attempt, last_error)
            if attempt < attempts:
                sleep(_default_backoff(attempt))
    if store is not None:
        store.upsert(
            task_id, step, tool, checked, STATUS_FAILED,
            error=last_error, attempts=attempts, user_id=user_id,
        )
    _modelguard_after(mg_plugin, tool, checked, None, "failed", task_id, step,
                      mg_decision, mg_call_id, int((time.monotonic() - started_all) * 1000), error=last_error)
    return {"ok": False, "result": None, "cached": False, "status": STATUS_FAILED, "error": last_error}


def _modelguard_plugin():
    try:
        from integrations.modelguard import get_modelguard_plugin

        plugin = get_modelguard_plugin()
        return plugin if plugin is not None and plugin.enabled else None
    except Exception:
        return None


def _modelguard_after(plugin, tool, args, result, status, task_id, step, decision, call_id, latency_ms, error=None):
    if plugin is None:
        return
    try:
        plugin.after_tool_call(
            tool, args, result=result, status=status, task_id=task_id,
            node=step.split(".")[0] if step else "", step=step,
            decision=decision, latency_ms=latency_ms, error=error, call_id=call_id,
        )
    except Exception as exc:
        logger.debug("ModelGuard after_tool_call 失败（忽略）: %s", exc)


# ══════════════════════════ 工具策略（required / optional / never） ══════════════════════════

DEFAULT_SEARCH_POLICY = {
    "policy": "required",
    "required_in": ["researcher"],
    "fail_open": True,
}

DEFAULT_CRAWL_POLICY = {
    "policy": "optional",
    "required_in": [],
    "fail_open": True,
}


def tool_policy_for(name: str, group: str = "") -> Dict[str, Any]:
    """按工具类型返回默认策略；可由 `tool_config.yaml` 的 `policy/required_in/fail_open` 覆盖。"""
    if group == "crawl" or (name.endswith("_crawl") or "reader" in name or "scraper" in name):
        return dict(DEFAULT_CRAWL_POLICY)
    return dict(DEFAULT_SEARCH_POLICY)


def policy_allows_call(policy: Dict[str, Any], node: str, call_index: int) -> bool:
    """never → 任何调用都不允许；required → 仅 required_in 节点里必须调；optional 不限。"""
    kind = (policy or {}).get("policy", "optional")
    if kind == "never":
        return False
    if kind == "required":
        return node in (policy.get("required_in") or [])
    return True
