"""
长期记忆 REST API（阶段 G，§2.8）。

接口（user_id 默认取 X-User-Id 或 query/body 的 user_id，缺省 'default'；H 阶段接鉴权后改为上下文）：
- GET    /api/memory/facts?user_id=&status=active&category=     列出事实
- POST   /api/memory/facts                                      手动写入事实
- POST   /api/memory/facts/<id>/approve                         candidate → active
- DELETE /api/memory/facts/<id>                                 软删除（active→deleted + outbox delete）
- GET    /api/memory/profile?user_id=                           用户画像 + version
- POST   /api/memory/recall                                     混合召回（query/user_id/top_k，返回原文事实）
- GET    /api/memory/injection?user_id=&query=                  格式化注入片段（调试/预览）
- GET    /api/memory/extract-runs?task_id=                      抽取审计
- POST   /api/memory/outbox/sync                                同步一批向量 outbox
- POST   /api/memory/reindex                                    全量重建向量索引（运维）
- GET    /api/memory/outbox/stats                               向量 outbox 状态计数
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

memory_bp = Blueprint("memory", __name__, url_prefix="/api/memory")


def _user_id(data=None) -> str:
    data = data or {}
    uid = (
        request.headers.get("X-User-Id")
        or data.get("user_id")
        or request.args.get("user_id")
        or ""
    )
    return str(uid).strip() or "default"


def _service():
    from services.memory import get_memory_service
    return get_memory_service()


@memory_bp.route("/facts", methods=["GET"])
def list_facts():
    svc = _service()
    user_id = _user_id()
    status = request.args.get("status", "active")
    category = request.args.get("category") or None
    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200
    facts = svc.list_facts(user_id, status=status, category=category, limit=limit)
    return jsonify({"success": True, "user_id": user_id, "facts": facts, "count": len(facts)})


@memory_bp.route("/facts", methods=["POST"])
def add_fact():
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"success": False, "error": "content 不能为空"}), 400
    svc = _service()
    user_id = _user_id(data)
    try:
        confidence = float(data.get("confidence", 0.9))
    except (TypeError, ValueError):
        confidence = 0.9
    fact_id = svc.add_fact(
        user_id,
        content,
        category=data.get("category", "preference"),
        confidence=confidence,
        source=data.get("source", "manual"),
        subject=data.get("subject", ""),
    )
    if not fact_id:
        return jsonify({"success": False, "error": "写入失败"}), 500
    return jsonify({"success": True, "fact_id": fact_id, "user_id": user_id}), 201


@memory_bp.route("/facts/<fact_id>/approve", methods=["POST"])
def approve_fact(fact_id: str):
    svc = _service()
    user_id = _user_id(request.get_json(silent=True) or {})
    ok = svc.approve_fact(user_id, fact_id)
    if not ok:
        return jsonify({"success": False, "error": "事实不存在"}), 404
    return jsonify({"success": True, "fact_id": fact_id, "status": "active"})


@memory_bp.route("/facts/<fact_id>", methods=["DELETE"])
def delete_fact(fact_id: str):
    svc = _service()
    user_id = _user_id(request.get_json(silent=True) or {})
    ok = svc.delete_fact(user_id, fact_id)
    if not ok:
        return jsonify({"success": False, "error": "事实不存在"}), 404
    return jsonify({"success": True, "fact_id": fact_id, "status": "deleted"})


@memory_bp.route("/profile", methods=["GET"])
def get_profile():
    svc = _service()
    user_id = _user_id()
    return jsonify({"success": True, "profile": svc.repository.get_profile_row(user_id)})


@memory_bp.route("/recall", methods=["POST"])
def recall():
    data = request.get_json(silent=True) or {}
    query = (data.get("query") or "").strip()
    if not query:
        return jsonify({"success": False, "error": "query 不能为空"}), 400
    svc = _service()
    user_id = _user_id(data)
    top_k = data.get("top_k")
    try:
        top_k = int(top_k) if top_k is not None else None
    except (TypeError, ValueError):
        top_k = None
    facts = svc.recall.recall(user_id, query, top_k=top_k)
    return jsonify({
        "success": True,
        "user_id": user_id,
        "facts": [
            {
                "id": f.get("id"),
                "content": f.get("content"),
                "category": f.get("category"),
                "subject": f.get("subject"),
                "confidence": f.get("confidence"),
                "score": f.get("_final_score"),
                "sources": f.get("_retrieval_sources", []),
            }
            for f in facts
        ],
    })


@memory_bp.route("/injection", methods=["GET"])
def injection():
    svc = _service()
    user_id = _user_id()
    query = request.args.get("query", "")
    return jsonify({
        "success": True,
        "user_id": user_id,
        "injection": svc.format_for_injection(user_id, query=query),
    })


@memory_bp.route("/extract-runs", methods=["GET"])
def extract_runs():
    svc = _service()
    task_id = request.args.get("task_id") or None
    try:
        limit = int(request.args.get("limit", 50))
    except ValueError:
        limit = 50
    return jsonify({"success": True, "runs": svc.repository.list_extract_runs(task_id=task_id, limit=limit)})


@memory_bp.route("/outbox/stats", methods=["GET"])
def outbox_stats():
    svc = _service()
    return jsonify({"success": True, "stats": svc.vector_sync.outbox.stats()})


@memory_bp.route("/outbox/sync", methods=["POST"])
def outbox_sync():
    data = request.get_json(silent=True) or {}
    try:
        limit = int(data.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    svc = _service()
    processed = svc.sync_pending(limit=limit)
    return jsonify({"success": True, "processed": processed, "stats": svc.vector_sync.outbox.stats()})


@memory_bp.route("/reindex", methods=["POST"])
def reindex():
    svc = _service()
    try:
        result = svc.vector_sync.reindex_all()
    except Exception as exc:
        logger.warning("记忆向量全量重建失败: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500
    return jsonify({"success": True, **result})
