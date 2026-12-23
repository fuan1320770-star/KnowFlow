"""
归档定时任务（阶段 E，§2.10）：按 `ARCHIVE_CRON`（默认 `30 3 * * *` 每日 03:30）
在 Worker 内触发 `ArchiveService.run()`。

Cron 选主（`CronLeaderRunner`）与 Worker 不是同一进程在同一处；为保证多 Worker
部署时只有持锁者执行，这里复用 `RedisCronLock`（选主键 `vb:cron:leader`）：
拿不到租约的 Worker 跳过本轮。SQLite/本地模式（无 Redis）直接执行。

`croniter.match(expr, dt)` 精确到分钟；`last_run_key` 防止同一分钟内重复执行。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Optional

from .config import ArchiveSettings
from .service import ArchiveService

logger = logging.getLogger(__name__)


def cron_matches(expr: str, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now()
    try:
        from croniter import croniter

        return bool(croniter.match(expr, now))
    except Exception as exc:
        logger.debug("解析 ARCHIVE_CRON 失败 %r: %s", expr, exc)
        return False


class ArchiveJob:
    """归档调度封装：判断是否到点 + 防重入 + 单实例保护（可选 Redis 租约）。"""

    def __init__(
        self,
        settings: Optional[ArchiveSettings] = None,
        service: Optional[ArchiveService] = None,
        lock=None,
    ):
        self.settings = settings or ArchiveSettings.from_env()
        self.service = service
        self._lock = lock
        self._last_minute: Optional[str] = None
        self._run_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.enabled)

    def _get_service(self) -> ArchiveService:
        if self.service is None:
            self.service = ArchiveService(settings=self.settings)
        return self.service

    def _is_leader(self) -> bool:
        """多 Worker 部署时只让持有 `vb:cron:leader` 租约的实例跑归档；无 Redis 则直接放行。"""
        if self._lock is None:
            return True
        try:
            if self._lock.try_acquire() or self._lock.renew():
                return True
        except Exception as exc:
            logger.debug("归档选主检查失败（放行）: %s", exc)
            return True
        return False

    def run_if_due(self, now: Optional[datetime] = None) -> Optional[dict]:
        if not self.enabled:
            return None
        now = now or datetime.now()
        minute_key = now.strftime("%Y%m%d%H%M")
        if self._last_minute == minute_key:
            return None
        if not cron_matches(self.settings.cron, now):
            return None
        self._last_minute = minute_key
        if not self._is_leader():
            logger.info("归档任务到点但本实例未持有 Cron 租约，跳过")
            return None
        return self.run_once(now=now)

    def run_once(self, now: Optional[datetime] = None, dry_run: bool = False) -> dict:
        with self._run_lock:
            service = self._get_service()
            logger.info("开始会话归档（dry_run=%s）", dry_run)
            result = service.run(dry_run=dry_run, now=now)
            hist = result.get("history", {})
            logger.info(
                "会话归档完成: run_id=%s exported=%s warm=%s cold=%s errors=%s",
                result.get("run_id"), hist.get("exported"), hist.get("archived_warm"),
                hist.get("archived_cold"), len(result.get("errors", [])),
            )
            return result
