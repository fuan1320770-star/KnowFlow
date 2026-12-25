"""
用户上下文（阶段 H，§2.13）：统一识别请求归属用户。

身份来源（按优先级）：
1. `Authorization: Bearer <token>`：HMAC 签名的轻量会话令牌（`issue_token` 生成，
   载荷 `user_id` + `exp` + 可选 `roles`），用于有登录态的场景；
2. `X-User-Id` 请求头（飞书桥接 / WhatsApp 桥接 / 内部调用沿用）；
3. `user_id` 查询参数或 JSON body（兼容旧前端与测试）。

配置：
- `USER_AUTH_REQUIRED=false`（默认）：不会拒绝匿名请求；缺省时归到 `USER_DEFAULT_ID`（默认 `default`）。
- `USER_AUTH_REQUIRED=true`：无 token 且无 `X-User-Id` 时 `resolve_user()` 抛 `Unauthorized`（路由转 401）。
- `USER_ADMIN_IDS=admin1,admin2`：管理员用户（可跨用户查看/运维接口）；也可用 token 里的 `roles` 带 `admin`。
- `USER_TOKEN_SECRET`：HMAC 密钥（缺省用 `SECRET_KEY` 或开发默认值）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

DEFAULT_USER_ID = "default"
LEGACY_USER_ID = "legacy"


class Unauthorized(Exception):
    """未认证（USER_AUTH_REQUIRED=true 时无 token / X-User-Id）。"""


@dataclass
class UserContext:
    user_id: str
    display_name: str = ""
    roles: List[str] = field(default_factory=list)
    tier: str = "default"
    workspace_id: Optional[str] = None
    tenant_id: Optional[str] = None
    is_admin: bool = False
    authenticated: bool = False

    def has_role(self, role: str) -> bool:
        return role in (self.roles or []) or (role == "admin" and self.is_admin)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "roles": list(self.roles or []),
            "tier": self.tier,
            "workspace_id": self.workspace_id,
            "tenant_id": self.tenant_id,
            "is_admin": self.is_admin,
        }


# ══════════════════════════ 配置 ══════════════════════════


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def auth_required() -> bool:
    return _env_bool("USER_AUTH_REQUIRED", False)


def default_user_id() -> str:
    return (os.getenv("USER_DEFAULT_ID", DEFAULT_USER_ID).strip() or DEFAULT_USER_ID)


def admin_ids() -> Set[str]:
    raw = os.getenv("USER_ADMIN_IDS", "").strip()
    return {part.strip() for part in raw.split(",") if part.strip()}


def _token_secret() -> bytes:
    secret = (
        os.getenv("USER_TOKEN_SECRET")
        or os.getenv("SECRET_KEY")
        or "knowflow-dev-secret"
    )
    return secret.encode("utf-8")


# ══════════════════════════ 令牌（无状态 HMAC） ══════════════════════════


def _b64encode(payload: bytes) -> str:
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def issue_token(user_id: str, ttl_seconds: int = 86400, roles: Iterable[str] = (),
                display_name: str = "", tier: str = "default",
                workspace_id: Optional[str] = None, tenant_id: Optional[str] = None) -> str:
    """签发 <payload>.<signature> 形式的用户令牌（HMAC-SHA256）。

    workspace_id / tenant_id 可选（团队工作空间与多租户隔离用）；缺省时令牌只承载用户身份。
    """
    body = {
        "uid": str(user_id),
        "exp": int(time.time()) + int(ttl_seconds),
        "roles": list(roles or []),
        "name": display_name,
        "tier": tier,
    }
    if workspace_id:
        body["workspace_id"] = str(workspace_id)
    if tenant_id:
        body["tenant_id"] = str(tenant_id)
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    payload = _b64encode(raw)
    sig = hmac.new(_token_secret(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_token(token: str) -> Optional[Dict[str, Any]]:
    """校验令牌；过期/签名不符返回 None。"""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(_token_secret(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        body = json.loads(_b64decode(payload).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    try:
        exp = int(body.get("exp") or 0)
    except (TypeError, ValueError):
        return None
    if exp and exp < int(time.time()):
        return None
    return body


# ══════════════════════════ 解析 ══════════════════════════


def _context_from_claims(claims: Dict[str, Any], authenticated: bool = True) -> UserContext:
    uid = str(claims.get("uid") or claims.get("user_id") or "").strip()
    roles = [str(r) for r in (claims.get("roles") or []) if r]
    is_admin = uid in admin_ids() or "admin" in roles
    if is_admin and "admin" not in roles:
        roles.append("admin")
    return UserContext(
        user_id=uid,
        display_name=str(claims.get("name") or ""),
        roles=roles,
        tier=str(claims.get("tier") or "default"),
        workspace_id=claims.get("workspace_id"),
        tenant_id=claims.get("tenant_id"),
        is_admin=is_admin,
        authenticated=authenticated,
    )


def parse_authorization(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    value = auth_header.strip()
    if value.lower().startswith("bearer "):
        return value[7:].strip() or None
    return None


def resolve_user(
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    args: Optional[Dict[str, str]] = None,
) -> UserContext:
    """
    根据请求头 / body / 查询参数解析用户上下文。
    优先 Bearer token；其次 X-User-Id；其次 body/args 的 user_id；最后 default。
    USER_AUTH_REQUIRED=true 且没有 token 也没有 X-User-Id 时抛 Unauthorized。
    """
    headers = headers or {}
    body = body or {}
    args = args or {}
    auth_header = headers.get("Authorization") or headers.get("authorization")
    token = parse_authorization(auth_header)
    if not token:
        # EventSource 无法自定义请求头：仅当无 Authorization 头时允许 ?token= 传入会话令牌（SSE 订阅场景）
        query_token = str((args or {}).get("token") or "").strip() if args else ""
        if query_token:
            token = query_token
    if token:
        claims = verify_token(token)
        if claims and claims.get("uid"):
            return _context_from_claims(claims, authenticated=True)
        if auth_required():
            raise Unauthorized("会话令牌无效或已过期")

    header_uid = (headers.get("X-User-Id") or headers.get("x-user-id") or "").strip()
    if header_uid:
        return _context_from_claims({"uid": header_uid}, authenticated=False)
    if auth_required():
        raise Unauthorized("需要登录（缺少 Bearer token 或 X-User-Id）")

    body_uid = ""
    if isinstance(body, dict):
        body_uid = str(body.get("user_id") or "").strip()
    args_uid = str(args.get("user_id") or "").strip() if args else ""
    uid = body_uid or args_uid or default_user_id()
    return _context_from_claims({"uid": uid}, authenticated=False)


def current_user_context() -> UserContext:
    """从当前 Flask 请求解析（非 Flask 上下文时返回 default 用户）。"""
    try:
        from flask import has_request_context, request

        if not has_request_context():
            ctx = _scope_user.get()
            if ctx is not None:
                return ctx
            return _context_from_claims({"uid": default_user_id()})
        body = None
        if request.method in ("POST", "PUT", "PATCH"):
            try:
                body = request.get_json(silent=True) or {}
            except Exception:
                body = {}
        try:
            return resolve_user(dict(request.headers), body or {}, dict(request.args))
        except Unauthorized:
            raise
    except ImportError:
        return _context_from_claims({"uid": default_user_id()})


def current_user_id() -> str:
    """便捷函数：取当前请求的 user_id（未认证模式缺省 default）。"""
    try:
        return current_user_context().user_id
    except Unauthorized:
        return default_user_id()


def is_admin(user: Optional[UserContext] = None) -> bool:
    ctx = user or current_user_context()
    return bool(ctx.is_admin)


def can_access_resource(owner_user_id: Optional[str], user: Optional[UserContext] = None) -> bool:
    """资源归属校验：本人可访问；legacy（历史无主数据）与跨用户仅 admin 可访问。"""
    ctx = user or current_user_context()
    if ctx.is_admin:
        return True
    owner = (owner_user_id or "").strip()
    if not owner:
        return False
    if owner == LEGACY_USER_ID:
        return False
    return owner == ctx.user_id


# ══════════════════════════ 请求级归属上下文（contextvar） ══════════════════════════
#
# Flask `before_request` 里调用 `bind_request_user()` 解析并绑定当前请求的用户；
# Repository / Service 层用 `request_scope_user()` 读取：
#   - 返回 None：非请求上下文（CLI/测试直接调用/后台线程）→ 不做隐式过滤（兼容旧调用）
#   - 返回 UserContext：普通用户 → 过滤 `user_id = ctx.user_id`；admin → 不过滤

from contextvars import ContextVar
from typing import Tuple

_scope_user: ContextVar[Optional[UserContext]] = ContextVar("vb_request_user", default=None)


def set_request_user(user: Optional[UserContext]):
    return _scope_user.set(user)


def reset_request_user(token) -> None:
    try:
        _scope_user.reset(token)
    except (ValueError, LookupError):
        pass


def request_scope_user() -> Optional[UserContext]:
    """当前请求绑定的用户；未绑定返回 None（非请求上下文）。"""
    return _scope_user.get()


def set_scope_user_id(user_id: Optional[str]):
    """在后台线程 / Worker 内显式绑定任务归属用户（返回 token，供 reset_request_user 复位）。"""
    if not user_id:
        return _scope_user.set(None)
    return _scope_user.set(_context_from_claims({"uid": str(user_id)}, authenticated=False))


def bind_request_user() -> UserContext:
    """在 Flask 请求开始时解析并绑定用户；必须已有请求上下文。"""
    ctx = current_user_context()
    set_request_user(ctx)
    return ctx


def install_user_context(app) -> None:
    """注册 Flask before_request / teardown_request：解析身份并设置归属上下文。"""
    @app.before_request
    def _vb_bind_user():
        from flask import g

        try:
            user = bind_request_user()
            g.vb_user = user
        except Unauthorized as exc:
            g.vb_user_error = str(exc)

    @app.after_request
    def _vb_reset_user(_response):
        # 请求结束（非流式响应）清理；流式响应在 teardown 清理
        return _response

    @app.teardown_request
    def _vb_teardown_user(_exc):
        # teardown 跑在请求线程内，contextvar 自然随请求结束失效；这里显式清空避免复用
        set_request_user(None)


def scope_owner_filter(explicit_user_id: Optional[str] = None, column: str = "user_id",
                       allow_legacy: bool = False) -> Tuple[Optional[str], Tuple[Any, ...]]:
    """
    统一的归属过滤口径（Repository 层调用）：
        返回 (sql_suffix, params)：
          sql_suffix 为 None → 不过滤（admin / 非请求上下文 / 显式传 None 且无请求上下文）
          sql_suffix 为 " AND user_id = ?" → 追加条件
    - 显式 user_id 参数：总是精确过滤（不管是否有请求上下文）。
    - 否则看 request_scope_user()：admin 不过滤；普通用户过滤自己的 user_id。
    - allow_legacy=True：普通用户也能看到 user_id='legacy' 的历史无主数据（迁移期兼容）。
    """
    if explicit_user_id is not None:
        uid = str(explicit_user_id).strip()
        if not uid:
            return None, ()
        return f" AND {column} = ?", (uid,)
    ctx = request_scope_user()
    if ctx is None or ctx.is_admin:
        return None, ()
    if allow_legacy:
        return f" AND ({column} = ? OR {column} = ? OR {column} IS NULL)", (ctx.user_id, LEGACY_USER_ID)
    return f" AND {column} = ?", (ctx.user_id,)


def can_see_owner(owner_user_id: Optional[str], user: Optional[UserContext] = None,
                  allow_legacy: bool = True) -> bool:
    """对象级归属检查（读单条后判断）：管理员全部可见；本人可见；allow_legacy 时 legacy/空归属可见。

    归属上下文来源（与 scope_owner_filter 口径一致）：
    - 显式 user（测试/调用方直接传入）；
    - request_scope_user()（Flask before_request / Worker set_scope_user_id 绑定）；
    - 处于 Flask 请求上下文但未绑定 scope（如 app.test_request_context 不带 before_request）时，
      按当前请求头/参数解析 current_user_context()；
    - 完全非请求上下文（CLI / 后台线程 / 测试直接调用）→ 不做隐式过滤，返回 True（兼容旧调用）。
    """
    ctx = user or request_scope_user()
    if ctx is None:
        try:
            from flask import has_request_context
        except ImportError:  # pragma: no cover - 非 Flask 环境
            has_request_context = lambda: False  # type: ignore[assignment]
        if not has_request_context():
            return True
        ctx = current_user_context()
    if ctx.is_admin:
        return True
    owner = (owner_user_id or "").strip()
    if not owner or owner == LEGACY_USER_ID:
        return bool(allow_legacy)
    return owner == ctx.user_id
