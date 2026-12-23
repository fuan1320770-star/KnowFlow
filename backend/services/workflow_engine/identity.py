"""服务间鉴权（Python <-> TypeScript 工作流服务）。

- 出站（Python -> TS）：`X-VB-Service: python-backend` + `X-VB-Timestamp` + `X-VB-Signature`
  签名串：`"{timestamp}\\n{METHOD}\\n{path}\\n{sha256(body)}"`，HMAC-SHA256(secret)。
- 入站（TS -> Python 内部回调）：同一契约反向验签，`X-VB-Service: workflow-ts`。
- 时间戳窗口默认 300s，防止重放；比较使用 `hmac.compare_digest`。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional

SERVICE_PYTHON = "python-backend"
SERVICE_TS = "workflow-ts"

DEFAULT_WINDOW_SECONDS = 300


def _secret(secret: Optional[str] = None) -> bytes:
    if secret:
        return secret.encode("utf-8")
    from .config import get_config

    return get_config().hmac_secret.encode("utf-8")


def _body_digest(body: bytes) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def sign_request(method: str, path: str, body: bytes, *, service: str = SERVICE_PYTHON,
                 timestamp: Optional[int] = None, secret: Optional[str] = None) -> Dict[str, str]:
    ts = str(int(timestamp if timestamp is not None else time.time()))
    payload = f"{ts}\n{method.upper()}\n{path}\n{_body_digest(body)}".encode("utf-8")
    signature = hmac.new(_secret(secret), payload, hashlib.sha256).hexdigest()
    return {
        "X-VB-Service": service,
        "X-VB-Timestamp": ts,
        "X-VB-Signature": signature,
    }


def verify_request(method: str, path: str, body: bytes, headers: Dict[str, str], *,
                   expected_service: str = SERVICE_TS, secret: Optional[str] = None,
                   window_seconds: int = DEFAULT_WINDOW_SECONDS, now: Optional[int] = None) -> bool:
    lower = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    service = lower.get("x-vb-service", "")
    ts = lower.get("x-vb-timestamp", "")
    sig = lower.get("x-vb-signature", "")
    if not service or not ts or not sig:
        return False
    if expected_service and service != expected_service:
        return False
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    current = int(now if now is not None else time.time())
    if window_seconds and abs(current - ts_int) > window_seconds:
        return False
    payload = f"{ts}\n{method.upper()}\n{path}\n{_body_digest(body)}".encode("utf-8")
    expected = hmac.new(_secret(secret), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def encode_body(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
