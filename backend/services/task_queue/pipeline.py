"""
生成完成后的发布流水线。

基础版能力：
- 发布已有历史文章：publish.history_id
- 发布刚生成的文章：manager 保存 history 后把 history_id 传入 blog_result
- 复用平台 Cookie / 扫码绑定 storage_state
"""
import logging
from datetime import datetime

from .models import BlogTask

logger = logging.getLogger(__name__)


class PublishPipeline:
    """生成完成后的发布流水线。"""

    async def execute(self, task: BlogTask, blog_result: dict) -> dict:
        if not task.publish.auto_publish:
            return {"status": "skipped", "success": True, "results": []}

        if not task.publish.skip_quality_check:
            quality = self._quality_check(blog_result)
            if not quality["passed"]:
                logger.warning("[Pipeline] 质检不通过: %s", quality["issues"])
                return {
                    "status": "quality_check_failed",
                    "success": False,
                    "issues": quality["issues"],
                    "results": [],
                }

        platforms = self._target_platforms(task)
        if not platforms:
            return {
                "status": "skipped",
                "success": False,
                "error": "未配置发布平台",
                "results": [],
            }

        publish_result = await self._publish(task, blog_result, platforms)

        if task.publish.notify_on_complete:
            await self._notify(task, blog_result, publish_result)

        return publish_result

    def _quality_check(self, result: dict) -> dict:
        # 已有历史文章发布时，可能没有 word_count/image_count，交给用户通过 skip_quality_check 控制。
        if result.get("history_id") and not result.get("markdown"):
            return {"passed": True, "issues": []}

        issues = []
        content = result.get("markdown") or result.get("content") or ""
        wc = result.get("word_count") or len(content)
        if wc < 500:
            issues.append(f"字数过少: {wc}")
        return {"passed": len(issues) == 0, "issues": issues}

    def _target_platforms(self, task: BlogTask) -> list[str]:
        platforms = list(task.publish.platforms or [])
        if task.publish.platform:
            platforms.append(task.publish.platform)

        aliases = {
            "xhs": "xiaohongshu",
            "小红书": "xiaohongshu",
            "知乎": "zhihu",
            "掘金": "juejin",
        }
        normalized = []
        for item in platforms:
            raw = str(item or "").strip()
            platform = aliases.get(raw.lower(), raw.lower())
            if platform and platform not in normalized:
                normalized.append(platform)
        return normalized

    async def _publish(self, task: BlogTask, result: dict, platforms: list[str]) -> dict:
        from services.database_service import get_db_service
        from services.publish_account_service import PublishAccountService
        from services.published_article_service import PublishedArticleService
        from services.publishers import Publisher

        db_service = get_db_service()
        history_id = task.publish.history_id or result.get("history_id") or result.get("id")
        record = db_service.get_history(history_id) if history_id else None
        if not record:
            return {
                "status": "failed",
                "success": False,
                "error": f"历史文章不存在，无法定时发布: {history_id or 'empty'}",
                "results": [],
            }

        title = record.get("topic") or result.get("title") or task.generation.topic
        content = record.get("markdown_content") or result.get("markdown") or result.get("content") or ""
        if not content:
            return {
                "status": "failed",
                "success": False,
                "error": "文章正文为空，无法定时发布",
                "results": [],
            }

        publisher = Publisher()
        account_service = PublishAccountService()
        results = []

        for platform in platforms:
            try:
                cookies = self._load_publish_cookies(platform)
                storage_state_path = account_service.get_state_path(platform)
            except ValueError as exc:
                # 不支持的平台：逐平台记为失败，不中断其它平台
                results.append({
                    "platform": platform,
                    "success": False,
                    "url": None,
                    "message": str(exc),
                })
                continue
            if not cookies and not storage_state_path:
                result_item = {
                    "platform": platform,
                    "success": False,
                    "url": None,
                    "message": f"未绑定 {platform} 发布账号，也未配置 Cookie",
                }
                results.append(result_item)
                continue

            try:
                result_item = await publisher.publish(
                    platform_id=platform,
                    cookies=cookies,
                    title=title,
                    content=content,
                    headless=True,
                    storage_state_path=storage_state_path,
                )
            except Exception as exc:
                logger.exception("[Pipeline] 定时发布失败: platform=%s history=%s", platform, history_id)
                result_item = {
                    "platform": platform,
                    "success": False,
                    "url": None,
                    "message": str(exc),
                }

            results.append(result_item)
            if result_item.get("success"):
                db_service.update_publish_platforms(history_id, platform, {
                    "status": "published",
                    "url": result_item.get("url") or "",
                    "published_at": result_item.get("published_at") or datetime.now().isoformat(),
                    "message": result_item.get("message") or "",
                    "scheduled_task_id": task.id,
                })
                try:
                    PublishedArticleService().record(
                        platform=platform,
                        platform_name=result_item.get("platform") or platform,
                        title=title,
                        url=result_item.get("url") or "",
                        source="scheduled",
                        source_id=history_id,
                        success=True,
                        message=result_item.get("message") or "",
                    )
                except Exception:
                    logger.warning(
                        "[Pipeline] 记录定时发布文章失败: platform=%s history=%s",
                        platform,
                        history_id,
                        exc_info=True,
                    )

        ok_count = sum(1 for item in results if item.get("success"))
        return {
            "status": "published" if ok_count else "failed",
            "success": ok_count > 0,
            "history_id": history_id,
            "results": results,
            "publish_url": next(
                (item.get("url") for item in results if item.get("success") and item.get("url")),
                None,
            ),
        }

    def _load_publish_cookies(self, platform: str) -> list:
        try:
            from routes.chat_routes import _load_publish_cookies
            return _load_publish_cookies(platform)
        except Exception:
            logger.warning("[Pipeline] 读取发布 Cookie 失败: platform=%s", platform, exc_info=True)
            return []

    async def _notify(self, task: BlogTask, result: dict, publish_result: dict):
        logger.info(
            "[Pipeline] 定时任务完成: task=%s publish_status=%s",
            task.id,
            publish_result.get("status"),
        )
