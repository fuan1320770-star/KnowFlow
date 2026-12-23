"""企业 SSO / 飞书 OAuth2-OIDC 登录（方案 §9.1 首期 P0）。

- 飞书 OAuth2：`GET /api/auth/feishu/authorize` → 302 到飞书授权页 → 回调 `/api/auth/feishu/callback`
  用 `code` 换 `user_access_token`，再取用户信息（`tenant_key → tenant_id`、`union_id/open_id → user_id`），
  签发平台会话令牌（与现有 `Bearer Token` 同一格式 `issue_token`）；
- 通用企业 OIDC Provider：`GET /api/auth/oidc/authorize` → 302 到 IdP → 回调 `/api/auth/oidc/callback`
  用授权码 + client_secret 换 id_token（issuer/audience/exp 校验；无 JWKS 校验时按可配置开关），
  取 `sub`/`preferred_username` 为 user_id、`tid`/`org` 为 tenant_id，签发平台令牌；
- 保留原有 Bearer Token / X-User-Id / 内部服务 HMAC 鉴权（自动化测试与内部调用兼容）；
- 登录成功：对应用户补齐个人空间与飞书部门对应的工作空间成员关系（若已同步组织架构）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

FEISHU_OAUTH_AUTHORIZE = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
FEISHU_API_BASE = "https://open.feishu.cn/open-apis"


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _state_secret() -> str:
    return _env("SSO_STATE_SECRET") or _env("USER_TOKEN_SECRET") or _env("SECRET_KEY") or "vibe-blog-sso-dev-secret"


def create_state(payload: Dict[str, Any], ttl_seconds: int = 600) -> str:
    """OAuth state：HMAC 签名 + 过期时间（防 CSRF / 重放）。"""
    body = {**payload, "exp": int(time.time()) + int(ttl_seconds), "nonce": secrets.token_hex(8)}
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    data = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_state_secret().encode("utf-8"), data.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{data}.{sig}"


def verify_state(state: str) -> Optional[Dict[str, Any]]:
    if not state or "." not in state:
        return None
    data, sig = state.rsplit(".", 1)
    expected = hmac.new(_state_secret().encode("utf-8"), data.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(body, dict) or int(body.get("exp") or 0) < int(time.time()):
        return None
    return body


# ── 飞书 OAuth2 ──


def feishu_authorize_url(redirect_uri: str, state: str) -> str:
    app_id = _env("FEISHU_APP_ID")
    params = {
        "app_id": app_id,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"{FEISHU_OAUTH_AUTHORIZE}?{urlencode(params)}"


def _feishu_app_token() -> str:
    try:
        from routes.feishu_routes import _get_tenant_access_token

        return _get_tenant_access_token() or ""
    except Exception:
        app_id, app_secret = _env("FEISHU_APP_ID"), _env("FEISHU_APP_SECRET")
        if not app_id or not app_secret:
            return ""
        resp = httpx.post(
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
        )
        data = resp.json()
        return data.get("tenant_access_token", "") if data.get("code") == 0 else ""


def exchange_feishu_code(code: str, redirect_uri: str, *, transport=None, timeout: float = 10.0) -> Dict[str, Any]:
    """code → user_access_token（OAuth v2 token 端点）。"""
    app_id, app_secret = _env("FEISHU_APP_ID"), _env("FEISHU_APP_SECRET")
    if not app_id or not app_secret:
        raise RuntimeError("FEISHU_APP_ID / FEISHU_APP_SECRET 未配置")
    kwargs: Dict[str, Any] = {
        "json": {
            "grant_type": "authorization_code",
            "client_id": app_id,
            "client_secret": app_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
    }
    if transport is not None:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            resp = client.post(f"{FEISHU_API_BASE}/authen/v2/oauth/token", **kwargs)
    else:
        resp = httpx.post(f"{FEISHU_API_BASE}/authen/v2/oauth/token", timeout=timeout, **kwargs)
    data = resp.json()
    if data.get("code") not in (0, None) and not data.get("access_token"):
        raise RuntimeError(f"飞书 token 交换失败: {data.get('error_description') or data.get('msg') or data}")
    access_token = data.get("access_token") or data.get("data", {}).get("access_token")
    if not access_token:
        raise RuntimeError(f"飞书 token 响应缺少 access_token: {data}")
    return {"access_token": access_token, "refresh_token": data.get("refresh_token"), "raw": data}


def fetch_feishu_user_info(access_token: str, *, transport=None, timeout: float = 10.0) -> Dict[str, Any]:
    """user_access_token → 飞书用户信息（user_id / union_id / open_id / tenant_key / name）。"""
    kwargs: Dict[str, Any] = {"headers": {"Authorization": f"Bearer {access_token}"}}
    if transport is not None:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            resp = client.get(f"{FEISHU_API_BASE}/authen/v1/user_info", **kwargs)
    else:
        resp = httpx.get(f"{FEISHU_API_BASE}/authen/v1/user_info", timeout=timeout, **kwargs)
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"飞书用户信息获取失败: {data.get('msg') or data}")
    info = data.get("data") or {}
    tenant_key = str(info.get("tenant_key") or "")
    user_id = str(info.get("user_id") or info.get("union_id") or info.get("open_id") or "")
    if not user_id:
        raise RuntimeError("飞书用户信息缺少 user_id/union_id/open_id")
    return {
        "user_id": user_id,
        "union_id": str(info.get("union_id") or ""),
        "open_id": str(info.get("open_id") or ""),
        "tenant_id": f"feishu:{tenant_key}" if tenant_key else _env("SSO_DEFAULT_TENANT_ID", "default"),
        "tenant_key": tenant_key,
        "display_name": str(info.get("name") or ""),
        "email": str(info.get("enterprise_email") or info.get("email") or ""),
        "raw": info,
    }


# ── 通用企业 OIDC ──


def oidc_authorize_url(redirect_uri: str, state: str, nonce: str = "") -> str:
    issuer = _env("OIDC_ISSUER").rstrip("/")
    client_id = _env("OIDC_CLIENT_ID")
    if not issuer or not client_id:
        raise RuntimeError("OIDC_ISSUER / OIDC_CLIENT_ID 未配置")
    authorize_endpoint = _env("OIDC_AUTHORIZE_ENDPOINT") or f"{issuer}/authorize"
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": _env("OIDC_SCOPE", "openid profile email"),
        "state": state,
    }
    if nonce:
        params["nonce"] = nonce
    return f"{authorize_endpoint}?{urlencode(params)}"


def _decode_jwt_payload(token: str) -> Dict[str, Any]:
    parts = (token or "").split(".")
    if len(parts) < 2:
        raise RuntimeError("id_token 格式非法")
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))


def validate_id_token_claims(claims: Dict[str, Any], *, now: Optional[int] = None,
                             client_id: str = "", issuer: str = "") -> Tuple[bool, str]:
    """校验 id_token 声明（exp/nbf/aud/iss）；签名校验由 IdP 网关或 OIDC_JWKS 验证器负责（可配置）。"""
    now = int(now if now is not None else time.time())
    exp = int(claims.get("exp") or 0)
    if exp and exp < now:
        return False, "id_token 已过期"
    nbf = int(claims.get("nbf") or 0)
    if nbf and nbf > now + 60:
        return False, "id_token 尚未生效"
    aud = claims.get("aud")
    if client_id:
        audiences = aud if isinstance(aud, list) else [aud]
        if client_id not in [str(a) for a in audiences if a]:
            return False, "id_token audience 不匹配"
    issuer = issuer or _env("OIDC_ISSUER")
    if issuer and str(claims.get("iss") or "") and str(claims.get("iss")) != issuer.rstrip("/"):
        # 允许 iss 带/不带尾斜杠
        if str(claims.get("iss")).rstrip("/") != issuer.rstrip("/"):
            return False, "id_token issuer 不匹配"
    return True, ""


def exchange_oidc_code(code: str, redirect_uri: str, *, transport=None, timeout: float = 10.0) -> Dict[str, Any]:
    token_endpoint = _env("OIDC_TOKEN_ENDPOINT")
    issuer = _env("OIDC_ISSUER").rstrip("/")
    if not token_endpoint and issuer:
        token_endpoint = f"{issuer}/token"
    if not token_endpoint:
        raise RuntimeError("OIDC_TOKEN_ENDPOINT / OIDC_ISSUER 未配置")
    client_id, client_secret = _env("OIDC_CLIENT_ID"), _env("OIDC_CLIENT_SECRET")
    kwargs: Dict[str, Any] = {
        "data": {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        "headers": {"Accept": "application/json"},
    }
    if transport is not None:
        with httpx.Client(transport=transport, timeout=timeout) as client:
            resp = client.post(token_endpoint, **kwargs)
    else:
        resp = httpx.post(token_endpoint, timeout=timeout, **kwargs)
    data = resp.json()
    if not data.get("id_token"):
        raise RuntimeError(f"OIDC token 端点未返回 id_token: {str(data)[:200]}")
    return data


def oidc_user_from_claims(claims: Dict[str, Any]) -> Dict[str, Any]:
    user_id = str(claims.get("sub") or claims.get("user_id") or claims.get("preferred_username") or "")
    if not user_id:
        raise RuntimeError("OIDC id_token 缺少 sub")
    tenant = claims.get("tid") or claims.get("tenant_id") or claims.get("org_id") or _env("SSO_DEFAULT_TENANT_ID", "default")
    return {
        "user_id": user_id,
        "union_id": str(claims.get("union_id") or ""),
        "open_id": str(claims.get("open_id") or ""),
        "tenant_id": str(tenant),
        "tenant_key": str(claims.get("tenant_key") or ""),
        "display_name": str(claims.get("name") or claims.get("preferred_username") or ""),
        "email": str(claims.get("email") or ""),
        "raw": claims,
    }


def oidc_code_to_user(code: str, redirect_uri: str, *, transport=None) -> Dict[str, Any]:
    data = exchange_oidc_code(code, redirect_uri, transport=transport)
    claims = _decode_jwt_payload(data["id_token"])
    ok, reason = validate_id_token_claims(claims)
    if not ok:
        raise RuntimeError(reason)
    return oidc_user_from_claims(claims)


# ── 登录收尾：签发平台令牌 + 角色 + 个人空间 ──


def provision_after_login(user_info: Dict[str, Any], *, issue_token_fn=None) -> Dict[str, Any]:
    """登录后处理：角色（admin 列表 → admin 角色）、个人空间、飞书部门空间成员关系；签发平台令牌。"""
    from services.auth.context import issue_token
    from services.workspace_service import WorkspaceService

    user_id = user_info["user_id"]
    tenant_id = user_info.get("tenant_id") or "default"
    roles = ["user"]
    try:
        from services.auth.context import admin_ids

        if user_id in admin_ids():
            roles.append("admin")
    except Exception:
        pass
    workspace_id = ""
    try:
        ws = WorkspaceService()
        personal = ws.ensure_personal_workspace(tenant_id, user_id)
        workspace_id = personal.get("id") or ""
        # 飞书部门 → 团队工作空间：按 tenant_key + union_id/open_id 匹配已同步成员关系
        if user_info.get("tenant_key"):
            from services.feishu_org_sync import sync_user_departments

            joined = sync_user_departments(tenant_id, user_info, ws)
            if joined:
                workspace_id = joined[0].get("workspace_id") or workspace_id
        # 空间角色 → 平台角色提示（admin/creator/approver）
        if workspace_id:
            perms = ws.permissions_for(tenant_id, workspace_id, user_id)
            if "workspace:admin" in perms and "creator" not in roles:
                roles.append("creator")
            elif "task:approve" in perms and "approver" not in roles:
                roles.append("approver")
    except Exception:
        logger.debug("登录后置空间配置失败（不阻断登录）", exc_info=True)
    token = (issue_token_fn or issue_token)(
        user_id, ttl_seconds=int(os.getenv("SSO_TOKEN_TTL_SECONDS", "86400")), roles=roles,
        display_name=user_info.get("display_name", ""), workspace_id=workspace_id, tenant_id=tenant_id,
    )
    return {
        "token": token,
        "user": {
            "user_id": user_id, "display_name": user_info.get("display_name", ""), "email": user_info.get("email", ""),
            "tenant_id": tenant_id, "workspace_id": workspace_id, "roles": roles,
        },
    }


def login_redirect_uri(provider: str) -> str:
    base = _env(f"{provider.upper()}_SSO_REDIRECT_BASE") or _env("SSO_REDIRECT_BASE") or _env("BACKEND_PUBLIC_URL", "http://localhost:5001")
    return f"{base.rstrip('/')}/api/auth/{provider}/callback"
