"""
已发布文章记录服务。

记录通过 Vibe-Blog 发布成功的文章，供前端按平台查看、打开原文、
并缓存平台阅读/点赞等指标。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class PublishedArticleService:
    def __init__(self, db_path: Optional[str] = None):
        root = Path(__file__).resolve().parents[1]
        self.db_path = Path(db_path or root / "data" / "published_articles.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._create_table()

    def _create_table(self):
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS published_articles (
                id TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                platform_name TEXT DEFAULT '',
                title TEXT NOT NULL,
                url TEXT DEFAULT '',
                source TEXT DEFAULT '',
                source_id TEXT DEFAULT '',
                success INTEGER DEFAULT 1,
                message TEXT DEFAULT '',
                metrics TEXT,
                published_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        self._conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_published_articles_platform_time
            ON published_articles(platform, published_at DESC)
        """)
        self._conn.commit()

    def record(
        self,
        *,
        platform: str,
        title: str,
        url: str = "",
        platform_name: str = "",
        source: str = "",
        source_id: str = "",
        success: bool = True,
        message: str = "",
        metrics: Optional[dict] = None,
    ) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        article_id = f"pa_{uuid.uuid4().hex[:12]}"
        self._conn.execute(
            """
            INSERT INTO published_articles
            (id, platform, platform_name, title, url, source, source_id, success, message, metrics, published_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                article_id,
                platform,
                platform_name,
                title,
                url or "",
                source,
                source_id,
                1 if success else 0,
                message,
                json.dumps(metrics or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        self._conn.commit()
        return self.get(article_id) or {}

    def get(self, article_id: str) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT * FROM published_articles WHERE id = ?",
            (article_id,),
        ).fetchone()
        return self._row_to_dict(row) if row else None

    def list(self, platform: str = "", limit: int = 50, offset: int = 0) -> list[dict]:
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        if platform:
            variants = self._platform_variants(platform)
            placeholders = ", ".join(["?"] * len(variants))
            rows = self._conn.execute(
                f"""
                SELECT * FROM published_articles
                WHERE lower(platform) IN ({placeholders})
                   OR lower(platform_name) IN ({placeholders})
                ORDER BY published_at DESC
                LIMIT ? OFFSET ?
                """,
                (*variants, *variants, limit, offset),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM published_articles
                ORDER BY published_at DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def list_by_source_ids(self, source_ids: list[str]) -> dict[str, list[dict]]:
        if not source_ids:
            return {}
        unique_ids = [str(item) for item in dict.fromkeys(source_ids) if str(item)]
        placeholders = ", ".join(["?"] * len(unique_ids))
        rows = self._conn.execute(
            f"""
            SELECT * FROM published_articles
            WHERE source_id IN ({placeholders})
            ORDER BY published_at DESC
            """,
            unique_ids,
        ).fetchall()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            item = self._row_to_dict(row)
            grouped.setdefault(item.get("source_id") or "", []).append(item)
        return grouped

    def update_metrics(self, article_id: str, metrics: dict) -> Optional[dict]:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            UPDATE published_articles
            SET metrics = ?, updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(metrics or {}, ensure_ascii=False), now, article_id),
        )
        self._conn.commit()
        return self.get(article_id)

    def _row_to_dict(self, row: sqlite3.Row) -> dict:
        data = dict(row)
        try:
            data["metrics"] = json.loads(data.get("metrics") or "{}")
        except json.JSONDecodeError:
            data["metrics"] = {}
        data["success"] = bool(data.get("success"))
        return data

    def _platform_variants(self, platform: str) -> list[str]:
        raw = (platform or "").strip().lower()
        alias_map = {
            "csdn": ["csdn", "CSDN"],
            "zhihu": ["zhihu", "知乎"],
            "juejin": ["juejin", "掘金"],
            "xiaohongshu": ["xiaohongshu", "小红书", "xhs"],
            "xhs": ["xiaohongshu", "小红书", "xhs"],
        }
        variants = alias_map.get(raw, [raw])
        return [item.lower() for item in variants]
