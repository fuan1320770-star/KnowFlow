"""认证路由（阶段 3，方案 §9.1 首期 P0）：飞书 OAuth2 / 通用企业 OIDC SSO 登录 + 当前会话信息。

- GET  /api/auth/me                     当前会话用户（含 tenant/workspace/roles）
- GET  /api/auth/feishu/authorize       302 到飞书授权页（state 防 CSRF）
- GET  /api/auth/feishu/callback        code → 飞书用户信息 → 签发平台会话令牌（JSON 或 302 前端带 token）
- GET  /api/auth/oidc/authorize         302 到企业 OIDC IdP
- GET  /api/auth/oidc/callback          授权码换 id_token → 校验 claims → 签发平台会话令牌
- 保留原有 Bearer Token / X-User-Id / 服务间 HMAC 鉴权
"""
from __future__ import annotations

import logging
import os
from urllib.parse import quote

from flask import Blueprint, jsonify, redirect, request

logger = logging.getLogger(__name__)

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@auth_bp.get("/me")
def auth_me():
    try:
        from services.auth.context import current_user_context

        user = current_user_context()
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 401
    try:
        multi = request.headers.get("Authorization") or request.headers.get("X-User-Id")
        return jsonify({
            "success": True,
            "user": {
                "user_id": user.user_id,
                "display_name": user.display_name,
                "roles": list(user.roles or []),
                "tenant_id": user.tenant_id,
                "workspace_id": user.workspace_id,
                "is_admin": bool(user.is_admin),
                "authenticated": bool(getattr(user, "authenticated", False)),
                "sso": bool(multi and user.user_id not in ("", "default")),
            },
        })
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 500


def _finish_login(user_info: dict):
    from services.sso_service import provision_after_login

    result = provision_after_login(user_info)
    # 浏览器跳转入口：redirect 参数存在且非 ajax → 302 到前端并带 token；否则返回 JSON
    redirect_to = request.args.get("redirect") or os.getenv("SSO_FRONTEND_CALLBACK", "")
    accept = request.headers.get("Accept", "")
    if redirect_to and "application/json" not in accept:
        sep = "&" if "?" in redirect_to else "?"
        return redirect(f"{redirect_to}{sep}token={quote(result['token'])}&user_id={quote(result['user']['user_id'])}")
    return jsonify({"success": True, **result})


@auth_bp.get("/feishu/authorize")
def feishu_authorize():
    from services.sso_service import create_state, feishu_authorize_url, login_redirect_uri

    try:
        next_url = request.args.get("redirect", "")
        state = create_state({"provider": "feishu", "redirect": next_url})
        return redirect(feishu_authorize_url(login_redirect_uri("feishu"), state))
    except Exception as exc:
        logger.warning("飞书授权入口不可用: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 503


@auth_bp.get("/feishu/callback")
def feishu_callback():
    from services.sso_service import create_state, exchange_feishu_code, fetch_feishu_user_info, verify_state

    code = request.args.get("code", "")
    state = request.args.get("state", "")
    parsed = verify_state(state) if state else None
    if not code:
        return jsonify({"success": False, "error": "缺少 code"}), 400
    if state and parsed is None:
        return jsonify({"success": False, "error": "state 校验失败（过期或被篡改）"}), 400
    try:
        from services.sso_service import login_redirect_uri

        token_data = exchange_feishu_code(code, login_redirect_uri("feishu"))
        user_info = fetch_feishu_user_info(token_data["access_token"])
    except Exception as exc:
        logger.warning("飞书登录回调失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 502
    return _finish_login(user_info)


@auth_bp.get("/oidc/authorize")
def oidc_authorize():
    from services.sso_service import create_state, login_redirect_uri, oidc_authorize_url

    try:
        state = create_state({"provider": "oidc", "redirect": request.args.get("redirect", "")})
        return redirect(oidc_authorize_url(login_redirect_uri("oidc"), state))
    except Exception as exc:
        logger.warning("OIDC 授权入口不可用: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 503


@auth_bp.get("/oidc/callback")
def oidc_callback():
    from services.sso_service import login_redirect_uri, oidc_code_to_user, verify_state

    code = request.args.get("code", "")
    state = request.args.get("state", "")
    if not code:
        return jsonify({"success": False, "error": "缺少 code"}), 400
    if state and verify_state(state) is None:
        return jsonify({"success": False, "error": "state 校验失败（过期或被篡改）"}), 400
    try:
        user_info = oidc_code_to_user(code, login_redirect_uri("oidc"))
    except Exception as exc:
        logger.warning("OIDC 登录回调失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 502
    return _finish_login(user_info)
