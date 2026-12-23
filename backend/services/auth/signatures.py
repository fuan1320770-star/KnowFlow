"""
outputs 静态资源签名 URL（阶段 H，§2.13）。

- `OUTPUTS_SIGNED_URL=true` 时，`/outputs/...` 访问必须带 `?exp=<unix_ts>&sig=<hmac>`；
  签名绑定「相对路径 + 过期时间 + 可选 user_id」。
- `OUTPUTS_SIGNED_URL=false`（默认）行为与现状一致，直接放行，不影响已有前端与测试。
- `signed_output_url(relpath, user_id=None, ttl=None)` 生成带签名 URL，供 API 返回给前端。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Optional
from urllib.parse import quote


def _secret() -> bytes:
    return (
        os.getenv("OUTPUTS_SIGN_SECRET")
        or os.getenv("SECRET_KEY")
        or "vibe-blog-dev-secret"
    ).encode("utf-8")


def outputs_signed_url_enabled() -> bool:
    return os.getenv("OUTPUTS_SIGNED_URL", "false").strip().lower() in ("1", "true", "yes", "on")


def _default_ttl() -> int:
    try:
        return int(os.getenv("OUTPUTS_URL_TTL_SECONDS", "3600"))
    except ValueError:
        return 3600


def _normalize_path(relpath: str) -> str:
    return str(relpath or "").replace("\\", "/").lstrip("/")


def sign_output_path(relpath: str, exp: int, user_id: Optional[str] = None) -> str:
    path = _normalize_path(relpath)
    payload = f"{path}|{int(exp)}|{user_id or ''}".encode("utf-8")
    return hmac.new(_secret(), payload, hashlib.sha256).hexdigest()


def verify_output_signature(relpath: str, exp: Optional[str], sig: Optional[str],
                            user_id: Optional[str] = None) -> bool:
    if not exp or not sig:
        return False
    try:
        exp_int = int(exp)
    except (TypeError, ValueError):
        return False
    if exp_int < int(time.time()):
        return False
    expected = sign_output_path(relpath, exp_int, user_id)
    return hmac.compare_digest(str(sig), expected)


def signed_output_url(relpath: str, user_id: Optional[str] = None, ttl: Optional[int] = None,
                      prefix: str = "/outputs/") -> str:
    """返回带 exp/sig 的 outputs 相对 URL（当 OUTPUTS_SIGNED_URL=false 时原样返回）。"""
    path = _normalize_path(relpath)
    if not outputs_signed_url_enabled():
        return f"{prefix}{quote(path)}"
    exp = int(time.time()) + int(ttl if ttl is not None else _default_ttl())
    sig = sign_output_path(path, exp, user_id)
    url = f"{prefix}{quote(path)}?exp={exp}&sig={sig}"
    if user_id:
        url += f"&u={quote(str(user_id))}"
    return url


def check_output_request(relpath: str) -> bool:
    """请求校验：未启用签名时放行；启用时校验 exp/sig/u。"""
    if not outputs_signed_url_enabled():
        return True
    try:
        from flask import request

        exp = request.args.get("exp")
        sig = request.args.get("sig")
        uid = request.args.get("u")
    except Exception:
        return False
    return verify_output_signature(relpath, exp, sig, uid)
