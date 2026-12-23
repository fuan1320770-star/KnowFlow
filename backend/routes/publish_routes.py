"""
多平台发布路由
/api/publish/..., /api/history/<id>/to-xhs, /api/publish/sync
"""
import asyncio
import json
import uuid
import logging
import re
from datetime import datetime

from flask import Blueprint, Response, jsonify, request

from services import get_llm_service, get_image_service
from services.database_service import get_db_service
from services.publish_account_service import PublishAccountService
from services.published_article_service import PublishedArticleService
from services.video_service import get_video_service
from services.publishers import Publisher
from services import publish_job_service as pjs

logger = logging.getLogger(__name__)

# 阶段 4：发布走 Temporal 工作流（账号解析/显式确认/回执对账）；PUBLISH_WORKFLOW_ENGINE=python 时回落同步执行
PUBLISH_TEMPORAL_STARTED = "__publish_started__"
_PUBLISH_LEGACY_FIELDS = ("cookies", "tags", "category", "article_type", "pub_type", "headless")


def _publish_actor():
    """当前发布请求用户与作用域（租户/空间/负责人）。"""
    from services.auth.context import current_user_context

    try:
        user = current_user_context()
    except Exception:
        user = None
    user_id = str(getattr(user, "user_id", None) or "default")
    tenant_id = str(getattr(user, "tenant_id", None) or "default") or "default"
    workspace_id = str(getattr(user, "workspace_id", None) or "")
    is_admin = bool(getattr(user, "is_admin", False))
    return user_id, tenant_id, workspace_id, is_admin


def _publish_permission(user_id: str, tenant_id: str, workspace_id: str, is_admin: bool, permission: str) -> bool:
    """发布权限：绑定空间时校验成员与角色能力（publish:write / publish:confirm）；未绑定空间放行（个人/历史口径）。"""
    if is_admin or not workspace_id:
        return True
    try:
        from services.workspace_service import get_workspace_service

        svc = get_workspace_service()
        if not svc.is_member(tenant_id, workspace_id, user_id):
            return False
        if not permission:
            return True
        return permission in svc.permissions_for(tenant_id, workspace_id, user_id, is_admin=is_admin)
    except Exception:
        logger.debug("发布权限校验异常（放行给后续解析）", exc_info=True)
    return True


def _publish_scope_headers():
    return {
        "X-User-Id": request.headers.get("X-User-Id"),
        "X-Department": request.headers.get("X-Department"),
        "X-Roles": request.headers.get("X-Roles"),
        "X-Tenant-Id": request.headers.get("X-Tenant-Id"),
        "X-Workspace-Id": request.headers.get("X-Workspace-Id"),
    }


def _publish_scope(data: dict) -> dict:
    """账号隔离作用域：租户/空间来自请求头或会话令牌（业务 payload 不作为身份来源）。"""
    user_id, token_tenant, token_ws, is_admin = _publish_actor()
    header_tenant = (request.headers.get("X-Tenant-Id") or "").strip()
    header_ws = (request.headers.get("X-Workspace-Id") or "").strip()
    tenant_id = header_tenant or token_tenant or "default"
    workspace_id = header_ws or token_ws or ""
    if is_admin and token_tenant and token_tenant != "default" and not header_tenant:
        tenant_id = token_tenant
    return {
        "user_id": user_id,
        "tenant_id": tenant_id or "default",
        "workspace_id": workspace_id,
        "is_admin": is_admin,
        "account_id": str((data or {}).get("account_id") or "default").strip() or "default",
    }


def _publish_bound_account_status(scope: dict, platform: str) -> dict:
    """按隔离作用域查询平台账号绑定状态。"""
    ref = pjs.resolve_account_ref(scope["tenant_id"], scope["workspace_id"], scope["user_id"], platform, scope["account_id"])
    try:
        return PublishAccountService().get_status(platform, scope["account_id"], account_ref=ref)
    except Exception:
        return {"platform": platform, "bound": False, "account_ref": ref, "account_id": scope["account_id"], "isolated": True}


def _publish_request_payload(data: dict, *, title: str, content: str, storage_state_path: str, default_headless: bool) -> dict:
    return {
        "platform": data.get("platform"),
        "cookies": data.get("cookies", []),
        "title": title,
        "content": content,
        "tags": data.get("tags"),
        "category": data.get("category"),
        "article_type": data.get("article_type", "original"),
        "pub_type": data.get("pub_type", "public"),
        "headless": data.get("headless", default_headless),
        "storage_state_path": storage_state_path,
    }


def _start_temporal_publish(job: dict, scope: dict, request_id: str = "") -> tuple[bool, dict]:
    """启动 Stagehand 发布 Workflow（job_id 幂等；启动结果未知先查再重试）；清理仅本次请求使用的临时登录态字段。"""
    from services.workflow_engine.client import WorkflowClientError

    payload = {
        "job_id": job["job_id"],
        "workflow_id": job.get("workflow_id") or f"publish-{job['job_id']}",
        "tenant_id": job.get("tenant_id") or "default",
        "workspace_id": job.get("workspace_id") or "",
        "user_id": job.get("owner_id") or "",
        "platform": job.get("platform") or "",
        "account_id": str((job.get("meta") or {}).get("account_id") or "default"),
        "title": job.get("title") or "",
        "content": job.get("content") or "",
        "tags": (job.get("meta") or {}).get("tags") or [],
        "category": (job.get("meta") or {}).get("category") or "",
        "article_type": (job.get("meta") or {}).get("article_type") or "original",
        "pub_type": (job.get("meta") or {}).get("pub_type") or "public",
        "history_id": job.get("history_id") or "",
        "approval_timeout_seconds": pjs.confirmation_timeout_seconds(),
        "max_attempts": pjs.max_publish_attempts(),
        "request_id": request_id,
    }
    from services.workflow_engine.client import WorkflowTsClient

    client = WorkflowTsClient()
    try:
        started = client.start_publish_workflow(payload)
        return True, started
    except WorkflowClientError as exc:
        try:
            info = client.describe_publish_workflow(payload["workflow_id"])
            if info and info.get("workflow"):
                return True, {"workflow_id": payload["workflow_id"], "already_exists": True}
        except WorkflowClientError:
            pass
        try:
            started = client.start_publish_workflow(payload)
            return True, started
        except WorkflowClientError as exc2:
            return False, {"error": str(exc2 or exc)[:300]}


def _legacy_publish_cleanup(data: dict) -> None:
    """同步回落路径沿用既有字段；Temporal 路径不把 Cookie 等凭据字段带入作业/响应。"""
    for key in _PUBLISH_LEGACY_FIELDS:
        data.pop(key, None)

publish_bp = Blueprint('publish', __name__)


def _get_bound_storage_state(platform: str) -> str | None:
    try:
        return PublishAccountService().get_state_path(platform)
    except Exception as exc:
        logger.warning("读取发布账号绑定状态失败: %s", exc)
        return None


def _record_publish_result(platform: str, title: str, result: dict, source: str = "", source_id: str = ""):
    """记录发布成功的文章，不记录 Cookie/登录态。"""
    if not result or not result.get("success"):
        return
    try:
        PublishedArticleService().record(
            platform=platform,
            platform_name=result.get("platform") or platform,
            title=title,
            url=result.get("url") or "",
            source=source,
            source_id=source_id,
            success=True,
            message=result.get("message") or "",
        )
    except Exception as exc:
        logger.warning("记录已发布文章失败: platform=%s error=%s", platform, exc)


async def _refresh_article_metrics(article: dict) -> dict:
    """用浏览器打开已发布文章页，尽力提取阅读/点赞等公开指标。"""
    from playwright.async_api import async_playwright

    url = article.get("url") or ""
    platform = article.get("platform") or ""
    if not url:
        return {"success": False, "error": "该文章没有 URL，无法刷新指标"}

    storage_state_path = _get_bound_storage_state(platform)
    async with async_playwright() as p:
        launch_options = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-setuid-sandbox"],
        }
        browser = await p.chromium.launch(**launch_options)
        context_options = {"viewport": {"width": 1440, "height": 960}}
        if storage_state_path:
            context_options["storage_state"] = storage_state_path
        ctx = await browser.new_context(**context_options)
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(2500)
            page_title = await page.title()
            text = await page.locator("body").inner_text(timeout=10000)
        finally:
            await browser.close()

    metrics = _extract_metrics_from_text(text)
    metrics["last_refreshed_at"] = PublishedArticleService().update_metrics(
        article["id"],
        {
            **metrics,
            "page_title": page_title,
        },
    )["updated_at"]
    return {"success": True, "metrics": metrics}


def _extract_metrics_from_text(text: str) -> dict:
    """从平台页面文本中做通用指标提取；平台页面结构变动时可能为空。"""
    text = re.sub(r"\s+", " ", text or "")

    def pick(patterns):
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                raw = match.group(1)
                return _parse_compact_number(raw)
        return None

    metrics = {
        "views": pick([
            r"(?:阅读|阅读量|浏览|浏览量|views?)\s*[:：]?\s*([0-9,.]+万?|[0-9,.]+k)",
            r"([0-9,.]+万?|[0-9,.]+k)\s*(?:阅读|浏览|views?)",
        ]),
        "likes": pick([
            r"(?:点赞|赞|likes?)\s*[:：]?\s*([0-9,.]+万?|[0-9,.]+k)",
            r"([0-9,.]+万?|[0-9,.]+k)\s*(?:点赞|赞|likes?)",
        ]),
        "comments": pick([
            r"(?:评论|comments?)\s*[:：]?\s*([0-9,.]+万?|[0-9,.]+k)",
            r"([0-9,.]+万?|[0-9,.]+k)\s*(?:评论|comments?)",
        ]),
        "favorites": pick([
            r"(?:收藏|favorites?)\s*[:：]?\s*([0-9,.]+万?|[0-9,.]+k)",
            r"([0-9,.]+万?|[0-9,.]+k)\s*(?:收藏|favorites?)",
        ]),
    }
    return {k: v for k, v in metrics.items() if v is not None}


def _parse_compact_number(raw: str) -> int:
    value = (raw or "").replace(",", "").strip().lower()
    multiplier = 1
    if value.endswith("万"):
        multiplier = 10000
        value = value[:-1]
    elif value.endswith("k"):
        multiplier = 1000
        value = value[:-1]
    try:
        return int(float(value) * multiplier)
    except ValueError:
        return 0


@publish_bp.route('/api/publish/accounts', methods=['GET'])
def list_publish_accounts():
    """查看各发布平台账号绑定状态（阶段 4：按 租户/空间/用户/账号 隔离作用域查询）。"""
    try:
        service = PublishAccountService()
        scope = _publish_scope({})
        platform = (request.args.get('platform') or '').strip()
        account_id = (request.args.get('account_id') or scope['account_id']).strip() or scope['account_id']
        if platform:
            ref = pjs.resolve_account_ref(scope['tenant_id'], scope['workspace_id'], scope['user_id'], platform, account_id)
            return jsonify({'success': True, 'account': service.get_status(platform, account_id, account_ref=ref)})
        refs = {
            p: pjs.resolve_account_ref(scope['tenant_id'], scope['workspace_id'], scope['user_id'], p, account_id)
            for p in service.publisher.get_supported_platforms()
        }
        accounts = [service.get_status(p, account_id, account_ref=refs[p]) for p in service.publisher.get_supported_platforms()]
        return jsonify({'success': True, 'accounts': accounts, 'scope': {'tenant_id': scope['tenant_id'], 'workspace_id': scope['workspace_id'], 'account_id': account_id}})
    except Exception as e:
        logger.error(f"获取发布账号绑定状态失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/accounts/bind', methods=['POST'])
def bind_publish_account():
    """打开可见浏览器，扫码/网页登录并保存平台账号登录态（写入当前作用域的隔离目录）。"""
    try:
        data = request.get_json() or {}
        platform = (data.get('platform') or '').strip()
        timeout_seconds = int(data.get('timeout_seconds') or 180)
        if not platform:
            return jsonify({'success': False, 'error': '请指定发布平台'}), 400
        scope = _publish_scope(data)
        if not _publish_permission(scope['user_id'], scope['tenant_id'], scope['workspace_id'], scope['is_admin'], 'publish:write'):
            return jsonify({'success': False, 'error': '无权绑定发布账号（需要 publish:write）'}), 403
        account_id = scope['account_id']
        ref = pjs.resolve_account_ref(scope['tenant_id'], scope['workspace_id'], scope['user_id'], platform, account_id)

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(
                PublishAccountService().bind(platform, account_id=account_id, timeout_seconds=timeout_seconds, account_ref=ref)
            )
        finally:
            loop.close()

        if result.get('success'):
            return jsonify(result)
        return jsonify(result), 408
    except Exception as e:
        logger.error(f"绑定发布账号失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/accounts/<platform>', methods=['DELETE'])
def unbind_publish_account(platform: str):
    """删除指定平台绑定账号登录态（仅当前作用域）。"""
    try:
        scope = _publish_scope({})
        account_id = (request.args.get('account_id') or scope['account_id']).strip() or scope['account_id']
        ref = pjs.resolve_account_ref(scope['tenant_id'], scope['workspace_id'], scope['user_id'], platform, account_id)
        removed = PublishAccountService().remove(platform, account_id=account_id, account_ref=ref)
        return jsonify({
            'success': True,
            'removed': removed,
            'message': '已解除绑定' if removed else '该平台尚未绑定'
        })
    except Exception as e:
        logger.error(f"解除发布账号绑定失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


# ══════════════════════════ 阶段 4：发布作业（确认 / 状态 / 取消 / 对账） ══════════════════════════


def _can_access_publish_job(job: dict, scope: dict, require_permission: str = "") -> bool:
    """发布作业可访问性（查看口径）：跨租户 404；管理员放行；所有者本人；或同空间 active 成员（权限由具体操作再校验）。"""
    if not job or str(job.get('tenant_id') or 'default') != scope['tenant_id']:
        return False
    if scope['is_admin']:
        return True
    if str(job.get('owner_id') or '') == scope['user_id']:
        return True
    job_ws = str(job.get('workspace_id') or '')
    if not job_ws or job_ws != scope['workspace_id']:
        return False
    if require_permission == '':
        # 查看：同空间 active 成员即可
        return _publish_permission(scope['user_id'], scope['tenant_id'], job_ws, False, '')
    return _publish_permission(scope['user_id'], scope['tenant_id'], job_ws, False, require_permission)



@publish_bp.route('/api/publish/jobs', methods=['GET'])
def list_publish_jobs():
    """当前作用域的发布作业（按状态/平台过滤）。"""
    try:
        scope = _publish_scope({})
        service = pjs.PublishJobService()
        jobs = service.list_jobs(
            tenant_id=scope['tenant_id'],
            workspace_id=scope['workspace_id'],
            owner_id=scope['user_id'] if not scope['is_admin'] else "",
            status=(request.args.get('status') or '').strip(),
            limit=int(request.args.get('limit') or 50),
        )
        return jsonify({'success': True, 'jobs': jobs})
    except Exception as e:
        logger.error(f"获取发布作业失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/jobs/<job_id>', methods=['GET'])
def get_publish_job(job_id: str):
    """发布作业详情（含确认状态、尝试记录与回执）。"""
    try:
        scope = _publish_scope({})
        service = pjs.PublishJobService()
        job = service.get_job(job_id)
        if not job or str(job.get('tenant_id') or 'default') != scope['tenant_id']:
            return jsonify({'success': False, 'error': '发布作业不存在'}), 404
        if not _can_access_publish_job(job, scope, require_permission=''):
            return jsonify({'success': False, 'error': '发布作业不存在'}), 404
        attempts = service.list_attempts(job_id)
        return jsonify({'success': True, 'job': job, 'attempts': attempts})
    except Exception as e:
        logger.error(f"获取发布作业失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _submit_publish_confirmation(job: dict, action: str, comment: str, scope: dict, request_id: str):
    """登记显式发布确认并投递 Signal（round + request_id 去重；旧轮次/终态拒绝）。"""
    from services.workflow_engine.client import WorkflowClientError

    service = pjs.PublishJobService()
    job_id = job['job_id']
    pending_round = int(job.get('pending_confirmation_round') or 0) or int(job.get('confirmation_round') or 0)
    existing = service.get_confirmation(job_id, pending_round, request_id) if pending_round > 0 else None
    if existing is not None:
        return 200, {'success': True, 'duplicate': True, 'delivered': True, 'round': pending_round, 'request_id': request_id, 'job': service.get_job(job_id), 'message': '发布确认已处理（幂等）'}
    if job.get('status') in pjs.JOB_TERMINAL_STATUSES:
        return 400, {'success': False, 'error': f"发布作业已处于终态: {job.get('status')}", 'job': job}
    pending_round = int(job.get('pending_confirmation_round') or 0)
    if job.get('status') != 'awaiting_confirmation' or pending_round <= 0:
        return 409, {'success': False, 'error': '发布作业当前不在待确认状态', 'job': job}
    round_no = pending_round
    if job.get('engine') == 'temporal' and job.get('workflow_id'):
        try:
            from services.workflow_engine.client import WorkflowTsClient

            WorkflowTsClient().signal_publish_confirmation(job['workflow_id'], {
                'job_id': job_id, 'round': round_no, 'request_id': request_id,
                'action': action, 'actor': scope['user_id'], 'comment': comment or '',
            })
        except WorkflowClientError as exc:
            if exc.status_code == 404:
                return 409, {'success': False, 'error': '发布工作流不存在（作业可能已过期），请重新创建发布任务', 'job': job}
            return 503, {'success': False, 'error': '发布确认已记录，但工作流服务暂不可用，请稍后重试', 'retryable': True, 'request_id': request_id}
    inserted, updated = service.record_confirmation(
        job_id, round_no=round_no, request_id=request_id, action=action,
        actor=scope['user_id'], comment=comment or '', platform=job.get('platform') or '', account_ref=job.get('account_ref') or '',
    )
    updated = updated or service.get_job(job_id)
    if action == 'approve' and job.get('engine') == 'python' and updated:
        pjs.start_python_job(job_id, request_id, updated.get('account_ref') or '')
    return (202 if inserted else 200), {
        'success': True, 'duplicate': not inserted, 'delivered': True, 'round': round_no,
        'request_id': request_id, 'job': updated, 'applied': action,
    }


@publish_bp.route('/api/publish/jobs/<job_id>/confirm', methods=['POST'])
def confirm_publish_job(job_id: str):
    """显式发布确认（需要 publish:confirm 权限；round + request_id 去重）。"""
    try:
        data = request.get_json(silent=True) or {}
        scope = _publish_scope(data)
        service = pjs.PublishJobService()
        job = service.get_job(job_id)
        if not _can_access_publish_job(job, scope):
            return jsonify({'success': False, 'error': '发布作业不存在'}), 404
        allowed = scope['is_admin'] or (
            _publish_permission(scope['user_id'], scope['tenant_id'], str(job.get('workspace_id') or ''), False, 'publish:confirm')
            if job.get('workspace_id') else str(job.get('owner_id') or '') == scope['user_id']
        )
        if not allowed:
            return jsonify({'success': False, 'error': '无权确认发布（需要 publish:confirm）'}), 403
        action = str(data.get('action') or 'approve').strip().lower()
        if action not in ('approve', 'reject'):
            return jsonify({'success': False, 'error': 'action 必须是 approve 或 reject'}), 400
        request_id = str(data.get('request_id') or request.headers.get('X-Request-Id') or f"confirm-{job_id}-{job.get('pending_confirmation_round') or 0}")
        status, body = _submit_publish_confirmation(job, action, str(data.get('comment') or ''), scope, request_id)
        return jsonify(body), status
    except Exception as e:
        logger.error(f"发布确认失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/jobs/<job_id>/cancel', methods=['POST'])
def cancel_publish_job(job_id: str):
    """取消发布作业（仅当前作用域所有者或具备 publish:confirm 的成员）。"""
    try:
        scope = _publish_scope({})
        service = pjs.PublishJobService()
        job = service.get_job(job_id)
        if not _can_access_publish_job(job, scope):
            return jsonify({'success': False, 'error': '发布作业不存在'}), 404
        if not scope['is_admin'] and str(job.get('owner_id') or '') != scope['user_id'] and not _publish_permission(scope['user_id'], scope['tenant_id'], str(job.get('workspace_id') or ''), False, 'publish:confirm'):
            return jsonify({'success': False, 'error': '无权取消该发布作业'}), 403
        if job.get('status') in pjs.JOB_TERMINAL_STATUSES:
            return jsonify({'success': False, 'error': f"发布作业已处于终态: {job.get('status')}"}), 400
        if job.get('status') == 'publishing':
            return jsonify({'success': False, 'error': '发布执行中无法取消（可等待结果或对账）', 'job': job}), 409
        if job.get('engine') == 'temporal' and job.get('workflow_id'):
            try:
                from services.workflow_engine.client import WorkflowClientError, WorkflowTsClient

                WorkflowTsClient().cancel_publish_workflow(job['workflow_id'], {'job_id': job_id, 'request_id': f'cancel-{job_id}'})
            except WorkflowClientError as exc:
                if exc.status_code != 404:
                    return jsonify({'success': False, 'error': '取消请求暂不可达，稍后重试', 'retryable': True}), 503
        result = pjs.record_outcome({'job_id': job_id, 'tenant_id': scope['tenant_id'], 'status': 'cancelled', 'attempts': int(job.get('attempts') or 0), 'detail': '用户取消发布'})
        latest = service.get_job(job_id) or job
        return jsonify({'success': True, 'recorded': result.get('recorded'), 'job': latest})
    except Exception as e:
        logger.error(f"取消发布作业失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/jobs/<job_id>/reconcile', methods=['POST'])
def reconcile_publish_job(job_id: str):
    """发布回执对账（人工/运营入口）：核对本地回执账本与远端探测，结果未知转人工。"""
    try:
        scope = _publish_scope({})
        service = pjs.PublishJobService()
        job = service.get_job(job_id)
        if not _can_access_publish_job(job, scope):
            return jsonify({'success': False, 'error': '发布作业不存在'}), 404
        latest_key = job.get('last_idempotency_key') or f"{job_id}:attempt:{max(1, int(job.get('attempts') or 1))}"
        result = pjs.reconcile_publish({
            'job_id': job_id, 'tenant_id': job.get('tenant_id') or 'default', 'platform': job.get('platform') or '',
            'title': job.get('title') or '', 'account_ref': job.get('account_ref') or '', 'idempotency_key': latest_key,
        })
        if result.get('status') == 'published' and job.get('status') != 'published':
            pjs.record_outcome({'job_id': job_id, 'tenant_id': job.get('tenant_id') or 'default', 'status': 'published',
                                'url': result.get('url') or '', 'remote_id': result.get('remote_id') or '',
                                'attempts': int(job.get('attempts') or 0), 'detail': result.get('detail') or '回执对账确认已发布'})
        return jsonify({'success': True, 'reconcile': result, 'job': service.get_job(job_id)})
    except Exception as e:
        logger.error(f"发布回执对账失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/articles', methods=['GET'])
def list_published_articles():
    """按平台查看通过 Vibe-Blog 发布过的文章。"""
    try:
        platform = (request.args.get('platform') or '').strip().lower()
        limit = int(request.args.get('limit') or 50)
        articles = PublishedArticleService().list(platform=platform, limit=limit)
        return jsonify({'success': True, 'articles': articles})
    except Exception as e:
        logger.error(f"获取已发布文章失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/articles/<article_id>/refresh-metrics', methods=['POST'])
def refresh_published_article_metrics(article_id: str):
    """刷新单篇文章的阅读/点赞等指标。"""
    try:
        service = PublishedArticleService()
        article = service.get(article_id)
        if not article:
            return jsonify({'success': False, 'error': '文章记录不存在'}), 404

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(_refresh_article_metrics(article))
        finally:
            loop.close()

        if result.get('success'):
            return jsonify(result)
        return jsonify(result), 400
    except Exception as e:
        logger.error(f"刷新文章指标失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/platforms', methods=['GET'])
def get_publish_platforms():
    """获取支持的发布平台列表"""
    try:
        publisher = Publisher()
        platforms = publisher.get_supported_platforms()
        return jsonify({
            'success': True,
            'platforms': platforms
        })
    except Exception as e:
        logger.error(f"获取发布平台列表失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


def _create_publish_job(data: dict, *, title: str, content: str, history_id: str) -> dict:
    """创建发布作业（阶段 4 入口）：解析隔离账号作用域 → 需显式确认 → Temporal 工作流执行。"""
    scope = _publish_scope(data)
    platform = str(data.get('platform') or '').strip().lower()
    resolved = pjs.resolve_publish_account(
        platform=platform, tenant_id=scope['tenant_id'], workspace_id=scope['workspace_id'],
        user_id=scope['user_id'], account_id=scope['account_id'],
    )
    if not resolved.get('ok'):
        code = resolved.get('code') or 'account_not_bound'
        if code == 'account_not_bound':
            message = '当前账号未绑定该平台发布账号，请先扫码绑定（发布账号按 租户/空间/用户 隔离，需显式确认后发布）'
        elif code == 'unsupported_platform':
            message = resolved.get('error') or '不支持的发布平台'
        else:
            message = resolved.get('error') or '发布账号不可用'
        return {'error': message, 'code': code, 'status': 400}
    engine = pjs.publish_engine()
    service = pjs.PublishJobService()
    job = service.create_job(
        platform=platform, title=title, content=content,
        tenant_id=scope['tenant_id'], workspace_id=scope['workspace_id'], owner_id=scope['user_id'],
        account_id=scope['account_id'], history_id=history_id,
        tags=data.get('tags'), category=data.get('category') or '',
        article_type=data.get('article_type', 'original'), pub_type=data.get('pub_type', 'public'),
        engine=engine,
    )
    job = service.update_job(
        job['job_id'], status='awaiting_confirmation', pending_confirmation_round=1,
        account_ref=resolved.get('account_ref') or job.get('account_ref'),
        event_type='awaiting_confirmation', event_detail='等待显式发布确认', event_actor=scope['user_id'],
    ) or job
    if engine == 'temporal':
        ok, started = _start_temporal_publish(job, scope)
        if not ok:
            job = service.update_job(job['job_id'], status='failed', error=(started or {}).get('error') or 'workflow unavailable',
                                     detail='发布工作流暂不可用', event_type='handoff_failed') or job
            return {'error': '发布工作流服务暂不可用，请稍后重试', 'code': 'workflow_unavailable', 'status': 503, 'job': job}
        if (started or {}).get('workflow_id'):
            job = service.update_job(job['job_id'], workflow_id=started['workflow_id']) or job
    return {'job': job, 'engine': engine, 'account': {'platform': platform, 'account_ref': resolved.get('account_ref'), 'isolated': resolved.get('isolated')}}


def _publish_job_response(job: dict, engine: str) -> dict:
    return {
        'success': False,
        'pending_confirmation': True,
        'confirmation_required': True,
        'job': job,
        'job_id': job['job_id'],
        'engine': engine,
        'confirm_url': f"/api/publish/jobs/{job['job_id']}/confirm",
        'status_url': f"/api/publish/jobs/{job['job_id']}",
        'message': '已创建发布任务，请显式确认后执行发布（未确认不会发布）',
    }


@publish_bp.route('/api/publish/stream', methods=['POST'])
def publish_article_stream():
    """SSE 流式发布文章到指定平台（阶段 4：创建发布作业并等待显式确认；旧路径保留为回落）"""
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

    platform = data.get('platform')
    cookies = data.get('cookies', [])
    title = data.get('title', '')
    content = data.get('content', '')

    if not platform:
        return jsonify({'success': False, 'error': '请指定发布平台'}), 400
    if not content:
        return jsonify({'success': False, 'error': '请提供文章内容'}), 400

    if pjs.publish_engine() == 'temporal':
        created = _create_publish_job(data, title=title, content=content, history_id=str(data.get('history_id') or data.get('source_id') or ''))
        if created.get('error'):
            return jsonify({'success': False, 'error': created['error'], 'code': created.get('code')}), created.get('status') or 400

        def generate_job():
            job = created['job']
            yield f"data: {json.dumps({'type': 'progress', 'step': '初始化', 'message': '已创建发布任务，等待显式确认'})}\n\n"
            yield f"data: {json.dumps({'type': 'result', **_publish_job_response(job, created['engine'])})}\n\n"

        return Response(generate_job(), mimetype='text/event-stream')

    scope = _publish_scope(data)
    reserved = pjs.resolve_publish_account(
        platform=str(platform).strip().lower(), tenant_id=scope['tenant_id'], workspace_id=scope['workspace_id'],
        user_id=scope['user_id'], account_id=scope['account_id'],
    )
    storage_state_path = reserved.get('storage_state_path') if reserved.get('ok') else _get_bound_storage_state(platform)
    if not cookies and not storage_state_path:
        return jsonify({'success': False, 'error': '请提供登录 Cookie，或先扫码绑定该平台账号'}), 400
    if not content:
        return jsonify({'success': False, 'error': '请提供文章内容'}), 400

    def generate():
        try:
            yield f"data: {json.dumps({'type': 'progress', 'step': '初始化', 'message': '正在启动浏览器...'})}\n\n"

            publisher = Publisher()

            from utils.async_runtime import run_coroutine_sync
            yield f"data: {json.dumps({'type': 'progress', 'step': '导航', 'message': '正在打开编辑器页面...'})}\n\n"

            result = run_coroutine_sync(publisher.publish(
                platform_id=platform,
                cookies=cookies,
                title=title,
                content=content,
                tags=data.get('tags'),
                category=data.get('category'),
                article_type=data.get('article_type', 'original'),
                pub_type=data.get('pub_type', 'public'),
                headless=data.get('headless', True),
                storage_state_path=storage_state_path
            ))

            yield f"data: {json.dumps({'type': 'result', **result})}\n\n"

        except Exception as e:
            logger.error(f"发布文章失败: {e}", exc_info=True)
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    return Response(generate(), mimetype='text/event-stream')


@publish_bp.route('/api/publish', methods=['POST'])
def publish_article():
    """发布文章到指定平台（阶段 4：创建发布作业 → 显式确认 → Temporal 执行；PUBLISH_WORKFLOW_ENGINE=python 同步回落）"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        platform = data.get('platform')
        cookies = data.get('cookies', [])
        title = data.get('title', '')
        content = data.get('content', '')
        history_id = (data.get('history_id') or data.get('source_id') or '').strip()

        if not platform:
            return jsonify({'success': False, 'error': '请指定发布平台'}), 400
        if not content:
            return jsonify({'success': False, 'error': '请提供文章内容'}), 400

        if pjs.publish_engine() == 'temporal':
            created = _create_publish_job(data, title=title, content=content, history_id=history_id)
            if created.get('error'):
                body = {'success': False, 'error': created['error'], 'code': created.get('code')}
                if created.get('job'):
                    body['job'] = created['job']
                return jsonify(body), created.get('status') or 400
            return jsonify(_publish_job_response(created['job'], created['engine'])), 202

        scope = _publish_scope(data)
        reserved = pjs.resolve_publish_account(
            platform=str(platform).strip().lower(), tenant_id=scope['tenant_id'], workspace_id=scope['workspace_id'],
            user_id=scope['user_id'], account_id=scope['account_id'],
        )
        storage_state_path = reserved.get('storage_state_path') if reserved.get('ok') else _get_bound_storage_state(platform)
        if not cookies and not storage_state_path:
            return jsonify({'success': False, 'error': '请提供登录 Cookie，或先扫码绑定该平台账号'}), 400

        publisher = Publisher()

        from utils.async_runtime import run_coroutine_sync
        result = run_coroutine_sync(publisher.publish(
            platform_id=platform,
            cookies=cookies,
            title=title,
            content=content,
            tags=data.get('tags'),
            category=data.get('category'),
            article_type=data.get('article_type', 'original'),
            pub_type=data.get('pub_type', 'public'),
            headless=data.get('headless', False),
            storage_state_path=storage_state_path
        ))

        if result.get('success'):
            if history_id:
                try:
                    get_db_service().update_publish_platforms(history_id, platform, {
                        "status": "published",
                        "url": result.get("url") or "",
                        "published_at": result.get("published_at") or datetime.now().isoformat(),
                        "message": result.get("message") or "",
                    })
                except Exception as exc:
                    logger.warning("更新历史发布平台失败: history_id=%s error=%s", history_id, exc)
            _record_publish_result(
                platform,
                title,
                result,
                source="history" if history_id else "direct",
                source_id=history_id,
            )
            return jsonify(result)
        else:
            return jsonify(result), 400

    except Exception as e:
        logger.error(f"发布文章失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/blog/<blog_id>', methods=['POST'])
def publish_blog_to_platform(blog_id: str):
    """发布已生成的博客到指定平台（阶段 4：创建发布作业 → 显式确认 → Temporal 执行；旧路径为回落）"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        platform = data.get('platform')
        cookies = data.get('cookies', [])

        if not platform:
            return jsonify({'success': False, 'error': '请指定发布平台'}), 400

        db_service = get_db_service()
        blog = db_service.get_history_by_id(blog_id)

        if not blog:
            return jsonify({'success': False, 'error': '博客不存在'}), 404

        title = blog.get('title', '')
        content = blog.get('markdown', '') or blog.get('content', '')

        if not content:
            return jsonify({'success': False, 'error': '博客内容为空'}), 400

        if pjs.publish_engine() == 'temporal':
            created = _create_publish_job(data, title=title, content=content, history_id=blog_id)
            if created.get('error'):
                body = {'success': False, 'error': created['error'], 'code': created.get('code')}
                if created.get('job'):
                    body['job'] = created['job']
                return jsonify(body), created.get('status') or 400
            return jsonify(_publish_job_response(created['job'], created['engine'])), 202

        scope = _publish_scope(data)
        reserved = pjs.resolve_publish_account(
            platform=str(platform).strip().lower(), tenant_id=scope['tenant_id'], workspace_id=scope['workspace_id'],
            user_id=scope['user_id'], account_id=scope['account_id'],
        )
        storage_state_path = reserved.get('storage_state_path') if reserved.get('ok') else _get_bound_storage_state(platform)
        if not cookies and not storage_state_path:
            return jsonify({'success': False, 'error': '请提供登录 Cookie，或先扫码绑定该平台账号'}), 400

        publisher = Publisher()

        from utils.async_runtime import run_coroutine_sync
        result = run_coroutine_sync(publisher.publish(
            platform_id=platform,
            cookies=cookies,
            title=title,
            content=content,
            tags=data.get('tags'),
            category=data.get('category'),
            article_type=data.get('article_type', 'original'),
            pub_type=data.get('pub_type', 'public'),
            headless=True,
            storage_state_path=storage_state_path
        ))

        if result.get('success'):
            try:
                get_db_service().update_publish_platforms(blog_id, platform, {
                    "status": "published",
                    "url": result.get("url") or "",
                    "published_at": result.get("published_at") or datetime.now().isoformat(),
                    "message": result.get("message") or "",
                })
            except Exception as exc:
                logger.warning("更新历史发布平台失败: history_id=%s error=%s", blog_id, exc)
            _record_publish_result(platform, title, result, source="history", source_id=blog_id)
            return jsonify(result)
        else:
            return jsonify(result), 400

    except Exception as e:
        logger.error(f"发布博客失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/history/<history_id>/to-xhs', methods=['POST'])
def convert_blog_to_xhs(history_id):
    """将博客转换为小红书系列"""
    try:
        data = request.get_json() or {}
        style = data.get('style', 'hand_drawn')
        count = data.get('count', 4)
        generate_video = data.get('generate_video', True)

        db_service = get_db_service()
        blog_record = db_service.get_history(history_id)

        if not blog_record:
            return jsonify({'success': False, 'error': '博客记录不存在'}), 404

        if blog_record.get('content_type') == 'xhs':
            return jsonify({'success': False, 'error': '该记录已经是小红书类型'}), 400

        from services.xhs_service import get_xhs_service
        xhs_service = get_xhs_service()

        if not xhs_service:
            return jsonify({'success': False, 'error': '小红书服务未初始化'}), 503

        topic = blog_record.get('topic', '')
        content = blog_record.get('markdown_content', '')
        outline = blog_record.get('outline', '')

        reference_content = outline if outline else content[:2000]

        logger.info(f"开始将博客转换为小红书: {history_id} -> {topic}")

        from utils.async_runtime import run_coroutine_sync
        result = run_coroutine_sync(xhs_service.generate_series(
            topic=topic,
            count=count,
            style=style,
            content=reference_content,
            generate_video=generate_video
        ))

        xhs_id = f"xhs_{uuid.uuid4().hex[:12]}"

        db_service.save_xhs_record(
            history_id=xhs_id,
            topic=topic,
            style=style,
            layout_type='auto',
            image_urls=result.image_urls,
            copy_text=result.copywriting,
            hashtags=result.tags,
            cover_image=result.image_urls[0] if result.image_urls else None,
            cover_video=result.video_url,
            source_id=history_id
        )

        logger.info(f"博客转小红书完成: {history_id} -> {xhs_id}")

        return jsonify({
            'success': True,
            'data': {
                'xhs_id': xhs_id,
                'source_id': history_id,
                'image_urls': result.image_urls,
                'video_url': result.video_url,
                'titles': result.titles,
                'copywriting': result.copywriting,
                'tags': result.tags
            }
        })

    except Exception as e:
        logger.error(f"博客转小红书失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/sync', methods=['POST'])
def sync_publish():
    """同步发布到多个平台"""
    try:
        data = request.get_json()
        record_id = data.get('record_id')
        blog_platforms = data.get('blog_platforms', [])
        xhs_enabled = data.get('xhs_enabled', False)
        xhs_options = data.get('xhs_options', {})
        cookies = data.get('cookies', {})

        if not record_id:
            return jsonify({'success': False, 'error': '请提供记录ID'}), 400

        db_service = get_db_service()
        record = db_service.get_history(record_id)

        if not record:
            return jsonify({'success': False, 'error': '记录不存在'}), 404

        results = {
            'blog': {},
            'xhs': None
        }

        from services.publishers.publisher import Publisher
        publisher = Publisher()

        for platform in blog_platforms:
            platform_cookies = cookies.get(platform, [])
            if not platform_cookies:
                results['blog'][platform] = {'success': False, 'error': '未提供Cookie'}
                continue

            try:
                from utils.async_runtime import run_coroutine_sync
                result = run_coroutine_sync(publisher.publish(
                    platform_id=platform,
                    cookies=platform_cookies,
                    title=record.get('topic', ''),
                    content=record.get('markdown_content', ''),
                    headless=True
                ))
                results['blog'][platform] = result

                if result.get('success'):
                    from datetime import datetime
                    db_service.update_publish_platforms(record_id, platform, {
                        'status': 'published',
                        'url': result.get('url', ''),
                        'published_at': datetime.now().isoformat()
                    })
            except Exception as e:
                results['blog'][platform] = {'success': False, 'error': str(e)}

        if xhs_enabled:
            xhs_cookies = cookies.get('xiaohongshu', [])

            from services.xhs_service import get_xhs_service
            xhs_service = get_xhs_service()

            if xhs_service:
                try:
                    style = xhs_options.get('style', 'hand_drawn')
                    count = xhs_options.get('count', 4)
                    generate_video = xhs_options.get('generate_video', True)

                    from utils.async_runtime import run_coroutine_sync
                    xhs_result = run_coroutine_sync(xhs_service.generate_series(
                        topic=record.get('topic', ''),
                        count=count,
                        style=style,
                        content=record.get('outline', '') or record.get('markdown_content', '')[:2000],
                        generate_video=generate_video
                    ))

                    xhs_id = f"xhs_{uuid.uuid4().hex[:12]}"
                    db_service.save_xhs_record(
                        history_id=xhs_id,
                        topic=record.get('topic', ''),
                        style=style,
                        image_urls=xhs_result.image_urls,
                        copy_text=xhs_result.copywriting,
                        hashtags=xhs_result.tags,
                        cover_image=xhs_result.image_urls[0] if xhs_result.image_urls else None,
                        cover_video=xhs_result.video_url,
                        source_id=record_id
                    )

                    results['xhs'] = {
                        'success': True,
                        'xhs_id': xhs_id,
                        'image_urls': xhs_result.image_urls,
                        'video_url': xhs_result.video_url,
                        'titles': xhs_result.titles,
                        'copywriting': xhs_result.copywriting,
                        'tags': xhs_result.tags
                    }

                    if xhs_cookies and xhs_result.image_urls:
                        try:
                            from utils.async_runtime import run_coroutine_sync
                            publish_result = run_coroutine_sync(publisher.publish(
                                platform_id='xiaohongshu',
                                cookies=xhs_cookies,
                                title=xhs_result.titles[0] if xhs_result.titles else record.get('topic', ''),
                                content=xhs_result.copywriting,
                                tags=xhs_result.tags,
                                images=xhs_result.image_urls,
                                headless=True
                            ))

                            if publish_result.get('success'):
                                results['xhs']['publish_url'] = publish_result.get('url', '')
                                db_service.update_xhs_publish_url(xhs_id, publish_result.get('url', ''))
                        except Exception as e:
                            results['xhs']['publish_error'] = str(e)

                except Exception as e:
                    results['xhs'] = {'success': False, 'error': str(e)}
            else:
                results['xhs'] = {'success': False, 'error': '小红书服务未初始化'}

        return jsonify({
            'success': True,
            'results': results
        })

    except Exception as e:
        logger.error(f"同步发布失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500
