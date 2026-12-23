"""
对话式写作 REST API 路由
15+ 个端点，覆盖会话管理、调研、大纲、写作、质量检查、组装全流程。
"""
import asyncio
import json
import logging
import os
from pathlib import Path
from flask import Blueprint, request, jsonify
from services.published_article_service import PublishedArticleService

logger = logging.getLogger(__name__)

chat_bp = Blueprint('chat', __name__, url_prefix='/api/chat')

_session_mgr = None
_dispatcher = None


def init_chat_service(session_mgr, dispatcher):
    global _session_mgr, _dispatcher
    _session_mgr = session_mgr
    _dispatcher = dispatcher


def _get_user_id():
    """从请求中提取 user_id（优先 header，其次 JSON body）。
    WhatsApp 场景下 NanoClaw Bridge 会在 header 中传 X-User-Id（即 WhatsApp JID）。
    """
    uid = request.headers.get('X-User-Id', '').strip()
    if not uid:
        data = request.get_json(silent=True) or {}
        uid = data.get('user_id', '').strip()
    return uid


def _get_session_or_404(session_id):
    user_id = _get_user_id()
    session = _session_mgr.get(session_id, user_id=user_id or None)
    if not session:
        return None, jsonify({"error": "Session not found"}), 404
    return session, None, None


# ========== 会话管理 ==========

@chat_bp.route('/session', methods=['POST'])
def create_session():
    data = request.get_json(silent=True) or {}
    topic = data.get('topic', '').strip()
    if not topic:
        return jsonify({"error": "topic is required"}), 400
    user_id = _get_user_id()
    kwargs = {k: v for k, v in data.items()
              if k in ('article_type', 'target_audience', 'target_length', 'document_ids')}
    session = _session_mgr.create(topic=topic, user_id=user_id, **kwargs)
    return jsonify({"session_id": session.session_id, "topic": session.topic,
                     "user_id": session.user_id, "status": session.status}), 201


@chat_bp.route('/sessions', methods=['GET'])
def list_sessions():
    limit = request.args.get('limit', 20, type=int)
    offset = request.args.get('offset', 0, type=int)
    user_id = _get_user_id()
    sessions = _session_mgr.list(limit=limit, offset=offset, user_id=user_id or None)
    return jsonify([{"session_id": s.session_id, "topic": s.topic,
                      "user_id": s.user_id, "status": s.status} for s in sessions])


@chat_bp.route('/session/<session_id>', methods=['GET'])
def get_session(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    from dataclasses import asdict
    return jsonify(asdict(session))


# ========== 调研 ==========

@chat_bp.route('/session/<session_id>/search', methods=['POST'])
def do_search(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.search(session, **{k: v for k, v in data.items() if k == 'max_results'})
    _session_mgr.update(session_id, search_results=result.get("search_results", []),
                        status="researching")
    return jsonify(result)


@chat_bp.route('/session/<session_id>/knowledge-gaps', methods=['POST'])
def knowledge_gaps(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.detect_knowledge_gaps(session, content=data.get("content", ""))
    return jsonify(result)


# ========== 大纲 ==========

@chat_bp.route('/session/<session_id>/outline', methods=['POST'])
def generate_outline(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    result = _dispatcher.generate_outline(session)
    outline = result.get("outline")
    if outline:
        sections = [{"id": s.get("id"), "title": s.get("title"), "content": ""}
                     for s in outline.get("sections", [])]
        _session_mgr.update(session_id, outline=outline, sections=sections, status="outlining")
    return jsonify(result)


@chat_bp.route('/session/<session_id>/outline/edit', methods=['POST'])
def edit_outline(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.edit_outline(session, changes=data)
    outline = result.get("outline")
    if outline:
        _session_mgr.update(session_id, outline=outline)
    return jsonify(result)


# ========== 写作 ==========

@chat_bp.route('/session/<session_id>/write', methods=['POST'])
def write_section(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    section_id = data.get("section_id", "")
    if not section_id:
        return jsonify({"error": "section_id is required"}), 400
    result = _dispatcher.write_section(session, section_id)
    if "error" in result:
        return jsonify(result), 400
    # 更新 sections 列表
    section_data = result.get("section", {})
    sections = list(session.sections or [])
    updated = False
    for i, s in enumerate(sections):
        if s.get("id") == section_id:
            sections[i] = section_data
            updated = True
            break
    if not updated:
        sections.append(section_data)
    _session_mgr.update(session_id, sections=sections, status="writing")
    return jsonify(result)


@chat_bp.route('/session/<session_id>/edit', methods=['POST'])
def edit_section(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.edit_section(session, data.get("section_id", ""),
                                       data.get("instructions", ""))
    if "error" in result:
        return jsonify(result), 400
    return jsonify(result)


@chat_bp.route('/session/<session_id>/enhance', methods=['POST'])
def enhance_section(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.enhance_section(session, data.get("section_id", ""))
    if "error" in result:
        return jsonify(result), 400
    return jsonify(result)


@chat_bp.route('/session/<session_id>/revise', methods=['POST'])
def revise_article(session_id):
    """根据审核意见修改全文，修改后重新进入待审核状态。"""
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    instructions = data.get("instructions", "").strip()
    if not instructions:
        return jsonify({"error": "instructions is required"}), 400
    if session.status in ("generating", "revising", "publishing"):
        return jsonify({"error": f"当前状态 {session.status} 不允许修改"}), 409

    _session_mgr.update(session_id, status="revising")
    try:
        result = _dispatcher.revise_article(session, instructions)
        if "error" in result:
            _session_mgr.update(session_id, status="awaiting_review")
            return jsonify(result), 400
        revised_sections = result.get("sections") or []
        _session_mgr.update(
            session_id,
            sections=revised_sections,
            markdown_content="",
            status="awaiting_review",
        )
        refreshed = _session_mgr.get(session_id)
        preview = _dispatcher.get_preview(refreshed)
        return jsonify({
            "success": True,
            "status": "awaiting_review",
            "sections": revised_sections,
            "preview": preview.get("preview", ""),
        })
    except Exception:
        _session_mgr.update(session_id, status="awaiting_review")
        raise


# ========== 代码 & 配图 ==========

@chat_bp.route('/session/<session_id>/code', methods=['POST'])
def generate_code(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.generate_code(session, data.get("description", ""),
                                        data.get("language", "python"))
    return jsonify(result)


@chat_bp.route('/session/<session_id>/image', methods=['POST'])
def generate_image(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.generate_image(session, data.get("description", ""),
                                         data.get("image_type", "diagram"))
    return jsonify(result)


# ========== 质量检查 ==========

@chat_bp.route('/session/<session_id>/review', methods=['POST'])
def review(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    result = _dispatcher.review(session)
    _session_mgr.update(session_id, status="reviewing")
    return jsonify(result)


@chat_bp.route('/session/<session_id>/factcheck', methods=['POST'])
def factcheck(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    result = _dispatcher.factcheck(session)
    return jsonify(result)


@chat_bp.route('/session/<session_id>/humanize', methods=['POST'])
def humanize(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    result = _dispatcher.humanize(session, section_id=data.get("section_id"))
    return jsonify(result)


# ========== 组装 & 发布 ==========

@chat_bp.route('/session/<session_id>/assemble', methods=['POST'])
def assemble(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    result = _dispatcher.assemble(session)
    _session_mgr.update(session_id, status="assembling")
    return jsonify(result)


@chat_bp.route('/session/<session_id>/generate', methods=['POST'])
def generate(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    from services.task_service import get_task_manager
    from services.task_dispatcher import is_redis_queue_mode, submit_task
    from services.auth.quotas import get_user_quota_service
    import uuid as _uuid

    owner = session.user_id or _get_user_id() or None
    quota = get_user_quota_service()
    decision = quota.check_can_submit(owner or '', is_admin=quota.is_admin(owner or ''))
    if not decision.allowed:
        resp = jsonify({"error": "已超过配额限制", "reason": decision.reason})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(max(1, decision.retry_after or 30))
        return resp

    if is_redis_queue_mode():
        task_id = f"task_{_uuid.uuid4().hex[:12]}"
        try:
            submit_task(
                task_id, "chat",
                {"session_id": session_id, "topic": session.topic},
                name=f"对话写作: {session.topic[:30]}",
                user_id=owner,
                session_id=session_id,
            )
            if owner:
                quota.record_submit(owner)
        except Exception as exc:
            return jsonify({"error": f"任务队列不可用: {exc}"}), 503
    else:
        task_manager = get_task_manager()
        task_id = task_manager.create_task(user_id=owner or 'default')
        if owner:
            quota.record_submit(owner)
        from services.chat.generate_service import run_chat_generate
        from flask import current_app
        run_chat_generate(
            session_id=session_id,
            session_mgr=_session_mgr,
            dispatcher=_dispatcher,
            task_manager=task_manager,
            task_id=task_id,
            app=current_app._get_current_object(),
        )
    return jsonify({
        "task_id": task_id,
        "session_id": session_id,
        "message": "一键生成已启动，订阅 /api/tasks/{task_id}/stream 获取进度",
    }), 202


@chat_bp.route('/session/<session_id>/publish', methods=['POST'])
def publish(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    if data.get("confirmed") is not True:
        return jsonify({"error": "发布前必须明确确认", "confirmation_required": True}), 400
    if session.status == "published":
        return jsonify({"error": "该文章已经发布，请勿重复操作"}), 409
    if session.status in ("generating", "revising", "publishing"):
        return jsonify({"error": f"当前状态 {session.status} 不允许发布"}), 409
    if session.status not in ("awaiting_review", "completed"):
        return jsonify({"error": "文章尚未完成审核，不能发布"}), 409

    platform = (data.get("platform") or os.getenv("FEISHU_PUBLISH_PLATFORM", "csdn")).strip().lower()
    platforms = data.get("platforms")
    if isinstance(platforms, str):
        platforms = [p.strip().lower() for p in platforms.split(",") if p.strip()]
    elif isinstance(platforms, list):
        platforms = [str(p).strip().lower() for p in platforms if str(p).strip()]
    else:
        platforms = [platform]
    platforms = list(dict.fromkeys(platforms))
    if not platforms:
        return jsonify({"error": "请提供发布平台"}), 400

    cookies_map = {p: _load_publish_cookies(p) for p in platforms}
    storage_state_map = {p: _load_bound_storage_state(p) for p in platforms}
    missing_login = [
        p for p in platforms
        if not cookies_map.get(p) and not storage_state_map.get(p)
    ]
    if len(platforms) == 1 and missing_login:
        return jsonify({
            "error": (
                f"未配置 {platforms[0]} 发布登录信息；请先扫码绑定该平台账号，"
                "或设置 FEISHU_PUBLISH_COOKIES_JSON / FEISHU_PUBLISH_COOKIES_FILE"
            )
        }), 400

    assembled = _dispatcher.assemble(session).get("markdown")
    if isinstance(assembled, dict):
        assembled = (
            assembled.get("final_markdown")
            or assembled.get("markdown")
            or assembled.get("content")
            or ""
        )
    if not isinstance(assembled, str) or not assembled.strip():
        return jsonify({"error": "文章正文为空，不能发布"}), 400

    title = (session.outline or {}).get("title") or session.topic
    _session_mgr.update(session_id, status="publishing")
    try:
        from services.publishers import Publisher
        publisher = Publisher()
        loop = asyncio.new_event_loop()
        try:
            if len(platforms) == 1:
                result = loop.run_until_complete(publisher.publish(
                    platform_id=platforms[0],
                    cookies=cookies_map.get(platforms[0], []),
                    title=title,
                    content=assembled,
                    tags=data.get("tags"),
                    category=data.get("category"),
                    article_type=data.get("article_type", "original"),
                    pub_type=data.get("pub_type", "public"),
                    headless=data.get("headless", True),
                    storage_state_path=storage_state_map.get(platforms[0]),
                ))
            else:
                result = {
                    "success": True,
                    "platform": "multiple",
                    "results": loop.run_until_complete(publisher.publish_to_multiple(
                        platforms=platforms,
                        cookies_map=cookies_map,
                        title=title,
                        content=assembled,
                        tags=data.get("tags"),
                        category=data.get("category"),
                        storage_state_map=storage_state_map,
                    )),
                }
        finally:
            loop.close()
    except Exception as exc:
        logger.exception("会话发布失败: %s", session_id)
        _session_mgr.update(session_id, status="awaiting_review")
        return jsonify({"success": False, "error": str(exc), "platform": ",".join(platforms)}), 500

    if result.get("results"):
        all_success = all(r.get("success") for r in result.get("results", []))
        partial_success = any(r.get("success") for r in result.get("results", []))
        result["success"] = all_success
        result["partial_success"] = partial_success and not all_success

    if not result.get("success") and not result.get("partial_success"):
        _session_mgr.update(session_id, status="awaiting_review")
        return jsonify(result), 400

    if result.get("results"):
        publish_results = result.get("results", [])
    else:
        publish_results = [{
            "platform": result.get("platform") or platforms[0],
            "success": result.get("success"),
            "url": result.get("url"),
            "message": result.get("message") or result.get("error") or "",
        }]

    _session_mgr.update(
        session_id,
        status="published" if result.get("success") else "awaiting_review",
        publish_results=publish_results,
    )
    try:
        store = PublishedArticleService()
        for item in publish_results:
            if item.get("success"):
                store.record(
                    platform=item.get("platform") or "",
                    platform_name=item.get("platform") or "",
                    title=title,
                    url=item.get("url") or "",
                    source="chat_session",
                    source_id=session_id,
                    success=True,
                    message=item.get("message") or "",
                )
    except Exception as exc:
        logger.warning("记录会话发布文章失败: session=%s error=%s", session_id, exc)
    return jsonify({
        **result,
        "status": "published" if result.get("success") else "awaiting_review",
        "session_id": session_id,
        "publish_results": publish_results,
    })


@chat_bp.route('/session/<session_id>/preview', methods=['GET'])
def preview(session_id):
    session, err, code = _get_session_or_404(session_id)
    if err:
        return err, code
    result = _dispatcher.get_preview(session)
    return jsonify(result)


def _load_publish_cookies(platform: str) -> list:
    """从环境变量或本地 JSON 文件加载发布 Cookie，不记录敏感内容。"""
    raw = os.getenv("FEISHU_PUBLISH_COOKIES_JSON", "").strip()
    cookie_file = os.getenv("FEISHU_PUBLISH_COOKIES_FILE", "").strip()

    if not raw and cookie_file:
        path = Path(cookie_file).expanduser()
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent / path
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.error("读取发布 Cookie 文件失败: %s", exc)
            return []

    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("FEISHU_PUBLISH_COOKIES_JSON 不是合法 JSON")
        return []

    if isinstance(parsed, dict):
        parsed = parsed.get(platform, [])
    return parsed if isinstance(parsed, list) else []


def _load_bound_storage_state(platform: str) -> str | None:
    """读取扫码绑定后的发布账号登录态路径。"""
    try:
        from services.publish_account_service import PublishAccountService
        return PublishAccountService().get_state_path(platform)
    except Exception as exc:
        logger.warning("读取绑定发布账号失败: platform=%s error=%s", platform, exc)
        return None
