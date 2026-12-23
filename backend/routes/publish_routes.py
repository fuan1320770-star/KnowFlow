"""
多平台发布路由
/api/publish/..., /api/history/<id>/to-xhs, /api/publish/sync
"""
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

logger = logging.getLogger(__name__)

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
    """查看各发布平台账号绑定状态。"""
    try:
        service = PublishAccountService()
        platform = (request.args.get('platform') or '').strip()
        if platform:
            return jsonify({'success': True, 'account': service.get_status(platform)})
        return jsonify({'success': True, 'accounts': service.list_status()})
    except Exception as e:
        logger.error(f"获取发布账号绑定状态失败: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@publish_bp.route('/api/publish/accounts/bind', methods=['POST'])
def bind_publish_account():
    """打开可见浏览器，扫码/网页登录并保存平台账号登录态。"""
    try:
        data = request.get_json() or {}
        platform = (data.get('platform') or '').strip()
        timeout_seconds = int(data.get('timeout_seconds') or 180)
        if not platform:
            return jsonify({'success': False, 'error': '请指定发布平台'}), 400

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(
                PublishAccountService().bind(platform, timeout_seconds=timeout_seconds)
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
    """删除指定平台绑定账号登录态。"""
    try:
        removed = PublishAccountService().remove(platform)
        return jsonify({
            'success': True,
            'removed': removed,
            'message': '已解除绑定' if removed else '该平台尚未绑定'
        })
    except Exception as e:
        logger.error(f"解除发布账号绑定失败: {e}", exc_info=True)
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


@publish_bp.route('/api/publish/stream', methods=['POST'])
def publish_article_stream():
    """SSE 流式发布文章到指定平台"""
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

    platform = data.get('platform')
    cookies = data.get('cookies', [])
    title = data.get('title', '')
    content = data.get('content', '')

    if not platform:
        return jsonify({'success': False, 'error': '请指定发布平台'}), 400
    storage_state_path = _get_bound_storage_state(platform)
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
    """发布文章到指定平台（非流式）"""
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
        storage_state_path = _get_bound_storage_state(platform)
        if not cookies and not storage_state_path:
            return jsonify({'success': False, 'error': '请提供登录 Cookie，或先扫码绑定该平台账号'}), 400
        if not content:
            return jsonify({'success': False, 'error': '请提供文章内容'}), 400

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
    """发布已生成的博客到指定平台"""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'error': '请提供 JSON 数据'}), 400

        platform = data.get('platform')
        cookies = data.get('cookies', [])

        if not platform:
            return jsonify({'success': False, 'error': '请指定发布平台'}), 400
        storage_state_path = _get_bound_storage_state(platform)
        if not cookies and not storage_state_path:
            return jsonify({'success': False, 'error': '请提供登录 Cookie，或先扫码绑定该平台账号'}), 400

        db_service = get_db_service()
        blog = db_service.get_history_by_id(blog_id)

        if not blog:
            return jsonify({'success': False, 'error': '博客不存在'}), 404

        title = blog.get('title', '')
        content = blog.get('markdown', '') or blog.get('content', '')

        if not content:
            return jsonify({'success': False, 'error': '博客内容为空'}), 400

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
