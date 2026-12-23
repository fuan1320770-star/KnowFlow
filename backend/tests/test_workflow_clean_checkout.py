"""QA 回归：全新检出 backend/data/ 不存在时，显式 SQLite 路径也必须能建库（否则审批/取消路由 503）。"""
from __future__ import annotations

import pytest


class TestCleanCheckoutDbPath:
    """QA 回归：全新检出 backend/data/ 不存在时，显式 SQLite 路径也必须能建库（否则审批/取消路由 503）。"""

    def test_explicit_sqlite_path_creates_missing_parent_dirs(self, tmp_path):
        from services.db.connection import connection_scope

        target = tmp_path / "clean" / "checkout" / "data" / "task_queue.db"
        assert not target.parent.exists()
        with connection_scope(str(target)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER)")
            conn.execute("INSERT INTO t VALUES (1)")
        assert target.exists()
