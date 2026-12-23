"""
认证与用户隔离（阶段 H，§2.13）：UserContext / 配额 / outputs 签名 URL。
"""
from .context import (
    DEFAULT_USER_ID,
    LEGACY_USER_ID,
    Unauthorized,
    UserContext,
    can_access_resource,
    can_see_owner,
    current_user_context,
    current_user_id,
    default_user_id,
    install_user_context,
    is_admin,
    issue_token,
    parse_authorization,
    bind_request_user,
    request_scope_user,
    resolve_user,
    scope_owner_filter,
    set_request_user,
    reset_request_user,
    set_scope_user_id,
    verify_token,
)
from .quotas import QuotaDecision, UserQuotaService, get_user_quota_service, set_user_quota_service
from .signatures import (
    check_output_request,
    outputs_signed_url_enabled,
    sign_output_path,
    signed_output_url,
    verify_output_signature,
)

__all__ = [
    "DEFAULT_USER_ID", "LEGACY_USER_ID", "Unauthorized", "UserContext",
    "can_access_resource", "can_see_owner", "current_user_context", "current_user_id",
    "default_user_id", "install_user_context", "is_admin", "issue_token",
    "parse_authorization", "bind_request_user", "request_scope_user", "resolve_user",
    "scope_owner_filter", "set_request_user", "reset_request_user", "set_scope_user_id",
    "verify_token", "QuotaDecision", "UserQuotaService", "get_user_quota_service",
    "set_user_quota_service", "check_output_request", "outputs_signed_url_enabled",
    "sign_output_path", "signed_output_url", "verify_output_signature",
]
