"""
会话归档运维接口（阶段 E，§2.10）。

- GET  /api/archive/runs?limit=20        归档审计记录（archive_runs）
- POST /api/archive/run                  手动触发一轮归档（body: dry_run 默认 true；运维 admin 限制同 outbox）
- GET  /api/history/<id>                 已归档记录自动回读（由 DatabaseService.get_history 处理）
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

archive_bp = Blueprint("archive", __name__, url_prefix="/api/archive")


def _ops_guard():
    import os

    if os.getenv("USER_OPS_ADMIN_ONLY", "true").lower() == "false":
        return None
    try:
        from services.auth.context import current_user_context, is_admin

        if is_admin(current_user_context()):
            return None
    except Exception:
        pass
    return jsonify({"success": False, "error": "需要管理员权限"}), 403


def _service():
    from services.archive import ArchiveService, ArchiveSettings

    return ArchiveService(settings=ArchiveSettings.from_env())


@archive_bp.route("/runs", methods=["GET"])
def list_runs():
    guard = _ops_guard()
    if guard is not None:
        return guard
    try:
        limit = min(int(request.args.get("limit", 20)), 200)
    except ValueError:
        limit = 20
    runs = _service().list_runs(limit=limit)
    return jsonify({"success": True, "runs": runs, "count": len(runs)})


@archive_bp.route("/run", methods=["POST"])
def run_archive():
    guard = _ops_guard()
    if guard is not None:
        return guard
    data = request.get_json(silent=True) or {}
    dry_run = data.get("dry_run", True)
    if isinstance(dry_run, str):
        dry_run = dry_run.lower() not in ("0", "false", "no")
    try:
        result = _service().run(dry_run=bool(dry_run))
        return jsonify({"success": True, "result": result})
    except Exception as exc:
        logger.error("手动归档失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "error": str(exc)}), 500
