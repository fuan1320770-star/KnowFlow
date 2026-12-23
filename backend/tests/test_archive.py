"""
会话归档测试（阶段 E，§2.10 验收 6）：
- 热→温→冷：20 天前的记录置温（大字段置空 + archive_uri + storage_tier），100 天前的置冷；
- 归档后 history_records 大字段为空、archive_uri 有值、archive_runs 有记录；
- get_history 回读完整正文（含 markdown/outline/citations），缓存命中不重复读对象存储；
- list_history_by_type 轻列（不含 markdown_content）且带 storage_tier；
- 重复跑归档不重复导出（archived_at IS NULL 过滤 + 乐观锁）；
- book_chapters 引用不悬空（chapter 仍可解析，回读正文）；
- 大字段体积前后对比（bytes_before → bytes_after）；
- 长尾清理：tool_calls / execution_history / task_queue 终态；
- dry-run 无任何写操作；
- 删除历史记录时清理归档对象；
- 归档定时任务 ARCHIVE_CRON 匹配与 ArchiveJob.run_if_due 防重入。
"""
from __future__ import annotations

import gzip
import json
import os
from datetime import datetime, timedelta

import pytest

from services.archive import (
    ArchiveService,
    ArchiveSettings,
    ArchiveStoreError,
    LocalArchiveStore,
    set_archive_service,
)
from services.archive.job import ArchiveJob, cron_matches
from services.database_service import DatabaseService


def _ts(days_ago: float) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def env(tmp_path):
    """临时主库 + task_queue 库 + 归档目录 + ArchiveService。"""
    db_path = str(tmp_path / "blog.db")
    task_db_path = str(tmp_path / "task_queue.db")
    archive_dir = str(tmp_path / "archive")
    outputs_dir = str(tmp_path / "outputs")
    os.makedirs(outputs_dir, exist_ok=True)

    db = DatabaseService(db_path)
    # task_queue 库：用 TaskDB 初始化 schema
    from services.task_queue.db import TaskDB

    import asyncio

    asyncio.run(TaskDB(task_db_path, force_sqlite=True).init())

    settings = ArchiveSettings(
        enabled=True,
        hot_days=7,
        cold_days=90,
        retention_days=365,
        cron="30 3 * * *",
        archive_dir=archive_dir,
        store_backend="local",
        batch_size=50,
        document_archive_days=180,
        cache_enabled=False,
        outputs_dir=outputs_dir,
    )
    service = ArchiveService(
        settings=settings,
        store=LocalArchiveStore(archive_dir),
        db_path=db_path,
        task_db_path=task_db_path,
    )
    yield {
        "db": db, "db_path": db_path, "task_db_path": task_db_path,
        "archive_dir": archive_dir, "outputs_dir": outputs_dir,
        "settings": settings, "service": service,
    }
    set_archive_service(None)


def _insert_history(db: DatabaseService, hid: str, topic: str, days_ago: float,
                    user_id: str = "default", markdown: str = None) -> None:
    md = markdown or ("# " + topic + "\n\n" + ("正文内容 " * 50))
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO history_records (id, topic, article_type, target_length, markdown_content, "
            "outline, citations, xhs_image_urls, xhs_copy_text, xhs_hashtags, sections_count, "
            "created_at, user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                hid, topic, "tutorial", "medium", md,
                json.dumps({"title": topic, "sections": ["a", "b"]}, ensure_ascii=False),
                json.dumps([{"url": "https://example.com", "title": "ref"}], ensure_ascii=False),
                json.dumps(["https://img/1.png"]), "小红书文案", json.dumps(["tag1"]),
                3, _ts(days_ago), user_id,
            ),
        )


def _row(db: DatabaseService, hid: str):
    with db.get_connection() as conn:
        r = conn.execute("SELECT * FROM history_records WHERE id = ?", (hid,)).fetchone()
        return dict(r) if r else None


class TestHotWarmCold:
    def test_warm_record_archived(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        before = _row(db, "h_warm")
        assert before["markdown_content"]

        result = svc.run(dry_run=False)
        hist = result["history"]
        assert hist["warm_candidates"] == 1 and hist["cold_candidates"] == 0
        assert hist["exported"] == 1 and hist["archived_warm"] == 1
        assert hist["errors"] == 0
        assert hist["bytes_before"] > hist["bytes_after"]
        assert hist["bytes_after"] == 0

        after = _row(db, "h_warm")
        for col in ("markdown_content", "outline", "citations", "xhs_image_urls", "xhs_copy_text", "xhs_hashtags"):
            assert after[col] is None, col
        assert after["archived_at"]
        assert after["archive_uri"].startswith("file://")
        assert after["storage_tier"] == "warm"
        assert os.path.exists(after["archive_uri"][len("file://"):])

        # archive_runs 审计
        with db.get_connection() as conn:
            run = dict(conn.execute(
                "SELECT * FROM archive_runs WHERE run_id = ?", (result["run_id"],)
            ).fetchone())
        assert run["status"] == "completed"
        assert run["exported_count"] == 1
        assert run["finished_at"]

    def test_cold_record_archived_with_related_tables(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_cold", "冷记录", days_ago=100)
        # 关联 task_queue / execution_history / tool_calls / notification_outbox / book_chapters
        import sqlite3

        conn = sqlite3.connect(env["task_db_path"])
        conn.execute(
            "INSERT INTO task_queue (id, name, generation_config, status, created_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("h_cold", "冷任务", "{}", "completed", _ts(100), _ts(100)),
        )
        conn.execute(
            "INSERT INTO execution_history (id, task_id, task_name, status, started_at) VALUES (?, ?, ?, ?, ?)",
            ("eh1", "h_cold", "冷任务", "completed", _ts(100)),
        )
        conn.commit()
        conn.close()
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO tool_calls (id, task_id, tool, args_json, args_hash, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("tc1", "h_cold", "web_search", "{}", "h1", "success", _ts(100)),
            )
            conn.execute(
                "INSERT INTO notification_outbox (id, kind, target, dedupe_key, status, task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("no1", "feishu_card", "chat", "dk1", "sent", "h_cold", _ts(100)),
            )
            conn.execute(
                "INSERT INTO books (id, title, user_id) VALUES (?, ?, ?)", ("book1", "书", "alice")
            )
            conn.execute(
                "INSERT INTO book_chapters (id, book_id, chapter_index, chapter_title, blog_id, has_content, word_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("ch1", "book1", 0, "第一章", "h_cold", 1, 100),
            )

        result = svc.run(dry_run=False)
        hist = result["history"]
        assert hist["cold_candidates"] == 1 and hist["archived_cold"] == 1

        after = _row(db, "h_cold")
        assert after["storage_tier"] == "cold"
        assert after["markdown_content"] is None

        blob = svc.store.get(after["archive_uri"])
        doc = json.loads(gzip.decompress(blob).decode("utf-8"))
        assert doc["schema"] == "vibe-blog.history-archive.v1"
        assert doc["tier"] == "cold"
        assert doc["record"]["markdown_content"].startswith("# 冷记录")
        assert doc["task_queue"]["id"] == "h_cold"
        assert doc["execution_history"][0]["id"] == "eh1"
        assert doc["tool_calls"][0]["id"] == "tc1"
        assert doc["notification_outbox"][0]["id"] == "no1"
        assert doc["book_chapters"][0]["id"] == "ch1"

    def test_hot_record_untouched(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_hot", "热记录", days_ago=1)
        result = svc.run(dry_run=False)
        assert result["history"]["exported"] == 0
        row = _row(db, "h_hot")
        assert row["markdown_content"] and row["archived_at"] is None

    def test_rerun_is_idempotent(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        first = svc.run(dry_run=False, now=datetime.now())
        assert first["history"]["exported"] == 1
        uri1 = _row(db, "h_warm")["archive_uri"]

        second = svc.run(dry_run=False, now=datetime.now())
        assert second["history"]["warm_candidates"] == 0
        assert second["history"]["exported"] == 0
        assert _row(db, "h_warm")["archive_uri"] == uri1
        # 归档目录里只有一个对象（没有重复导出）
        files = []
        for root, _dirs, names in os.walk(env["archive_dir"]):
            files.extend(names)
        assert len(files) == 1

    def test_dry_run_makes_no_changes(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        result = svc.run(dry_run=True)
        assert result["dry_run"] is True
        assert result["history"]["warm_candidates"] == 1
        assert result["history"]["exported"] == 0
        row = _row(db, "h_warm")
        assert row["markdown_content"] and row["archived_at"] is None
        files = []
        for root, _dirs, names in os.walk(env["archive_dir"]) if os.path.isdir(env["archive_dir"]) else []:
            files.extend(names)
        assert files == []


class TestReadback:
    def test_get_history_hydrates_archived_record(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        original = _row(db, "h_warm")
        svc.run(dry_run=False)
        set_archive_service(svc)

        full = db.get_history("h_warm")
        assert full["topic"] == "温记录"
        assert full["markdown_content"] == original["markdown_content"]
        assert full["outline"] == original["outline"]
        assert full["citations"] == original["citations"]
        assert full["xhs_image_urls"] == original["xhs_image_urls"]

    def test_list_history_excludes_big_fields_and_shows_tier(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        svc.run(dry_run=False)
        set_archive_service(svc)

        rows = db.list_history_by_type("blog", limit=10, user_id="default")
        assert len(rows) == 1
        row = rows[0]
        assert "markdown_content" not in row
        assert row["storage_tier"] == "warm"
        assert row["archived_at"]

    def test_readback_uses_cache(self, env):
        fakeredis = pytest.importorskip("fakeredis")
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        svc.run(dry_run=False)
        client = fakeredis.FakeRedis(decode_responses=True)
        svc.settings.cache_enabled = True
        svc._redis = client

        calls = {"n": 0}
        real_get = svc.store.get

        def counting_get(uri):
            calls["n"] += 1
            return real_get(uri)

        svc.store.get = counting_get
        set_archive_service(svc)

        first = db.get_history("h_warm")
        assert first["markdown_content"]
        assert calls["n"] == 1
        assert client.get("vb:archive:h_warm")
        second = db.get_history("h_warm")
        assert second["markdown_content"] == first["markdown_content"]
        assert calls["n"] == 1  # 第二次命中 Redis 缓存，不再读对象存储

    def test_missing_archive_object_degrades_to_light_row(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        svc.run(dry_run=False)
        uri = _row(db, "h_warm")["archive_uri"]
        os.remove(uri[len("file://"):])
        set_archive_service(svc)
        row = db.get_history("h_warm")
        assert row["topic"] == "温记录"
        assert row["markdown_content"] is None  # 回读失败降级返回轻列

    def test_book_chapter_still_resolves_after_archive(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_cold", "冷记录", days_ago=100)
        with db.get_connection() as conn:
            conn.execute("INSERT INTO books (id, title, user_id) VALUES (?, ?, ?)", ("book1", "书", "alice"))
            conn.execute(
                "INSERT INTO book_chapters (id, book_id, chapter_index, chapter_title, blog_id, has_content, word_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("ch1", "book1", 0, "第一章", "h_cold", 1, 100),
            )
        svc.run(dry_run=False)
        set_archive_service(svc)

        chapter = db.get_chapter_with_content("book1", "ch1")
        assert chapter is not None
        assert chapter["blog_topic"] == "冷记录"
        assert chapter["markdown_content"].startswith("# 冷记录")

        # 章节引用本身不被归档任务删除
        chapters = db.get_book_chapters("book1")
        assert chapters[0]["blog_id"] == "h_cold"

    def test_delete_history_removes_archive_object(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        svc.run(dry_run=False)
        uri = _row(db, "h_warm")["archive_uri"]
        full = uri[len("file://"):]
        assert os.path.exists(full)
        set_archive_service(svc)
        assert db.delete_history("h_warm")
        assert _row(db, "h_warm") is None
        assert not os.path.exists(full)

    def test_archived_readback_respects_user_isolation(self, env):
        db, svc = env["db"], env["service"]
        _insert_history(db, "h_alice", "Alice 文章", days_ago=20, user_id="alice")
        svc.run(dry_run=False)
        set_archive_service(svc)
        from services.auth.context import install_user_context
        from flask import Flask

        app = Flask(__name__)
        install_user_context(app)
        with app.test_request_context(headers={"X-User-Id": "bob"}):
            assert db.get_history("h_alice") is None
        with app.test_request_context(headers={"X-User-Id": "alice"}):
            rec = db.get_history("h_alice")
            assert rec and rec["markdown_content"].startswith("# Alice 文章")


class TestCleanup:
    def test_long_tail_cleanup(self, env):
        db, svc = env["db"], env["service"]
        # tool_calls：1 条 100 天前、1 条 1 天前
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO tool_calls (id, task_id, tool, args_json, args_hash, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", ("tc_old", "t1", "web", "{}", "a", "success", _ts(100))
            )
            conn.execute(
                "INSERT INTO tool_calls (id, task_id, tool, args_json, args_hash, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", ("tc_new", "t2", "web", "{}", "b", "success", _ts(1))
            )
        import sqlite3

        conn = sqlite3.connect(env["task_db_path"])
        conn.execute(
            "INSERT INTO execution_history (id, task_id, task_name, status, started_at) VALUES (?, ?, ?, ?, ?)",
            ("eh_old", "t1", "旧", "completed", _ts(200)),
        )
        conn.execute(
            "INSERT INTO execution_history (id, task_id, task_name, status, started_at) VALUES (?, ?, ?, ?, ?)",
            ("eh_new", "t2", "新", "completed", _ts(1)),
        )
        conn.execute(
            "INSERT INTO task_queue (id, name, generation_config, status, created_at, completed_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("tq_done_old", "旧任务", "{}", "completed", _ts(100), _ts(100)),
        )
        conn.execute(
            "INSERT INTO task_queue (id, name, generation_config, status, created_at, completed_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("tq_running_old", "老的在跑", "{}", "running", _ts(100), None),
        )
        conn.commit()
        conn.close()

        # outputs：1 个 100 天前文件（mtime 旧）+ 1 个新文件
        images_dir = os.path.join(env["outputs_dir"], "images")
        os.makedirs(images_dir, exist_ok=True)
        old_file = os.path.join(images_dir, "old.png")
        new_file = os.path.join(images_dir, "new.png")
        for f in (old_file, new_file):
            with open(f, "wb") as fh:
                fh.write(b"x")
        old_ts = (datetime.now() - timedelta(days=100)).timestamp()
        os.utime(old_file, (old_ts, old_ts))

        result = svc.run(dry_run=False)
        cleanup = result["cleanup"]
        assert cleanup["tool_calls"]["deleted"] == 1
        assert cleanup["execution_history"]["deleted"] == 1
        assert cleanup["task_queue"]["deleted"] == 1
        assert cleanup["task_queue"]["archived"] == 1
        assert result["outputs"]["deleted"] == 1

        with db.get_connection() as conn:
            ids = {r[0] for r in conn.execute("SELECT id FROM tool_calls").fetchall()}
            assert ids == {"tc_new"}
        conn = sqlite3.connect(env["task_db_path"])
        eh = {r[0] for r in conn.execute("SELECT id FROM execution_history").fetchall()}
        tq = {r[0] for r in conn.execute("SELECT id FROM task_queue").fetchall()}
        conn.close()
        assert eh == {"eh_new"}
        assert tq == {"tq_running_old"}  # 非终态不删
        assert not os.path.exists(old_file) and os.path.exists(new_file)
        # task_queue 删除前已归档
        task_archives = []
        for root, _dirs, names in os.walk(env["archive_dir"]):
            if os.sep + "tasks" + os.sep in root + os.sep:
                task_archives.extend(names)
        assert len(task_archives) == 1

    def test_document_embedding_archive(self, env):
        db, svc = env["db"], env["service"]
        doc = db.create_document("doc_old", "old.pdf", "/tmp/old.pdf", 10, "pdf", user_id="alice")
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE documents SET embedding = ?, embedding_model = ?, embedding_dim = ?, "
                "created_at = ?, updated_at = ? WHERE id = ?",
                ("[0.1,0.2]", "m", 2, _ts(200), _ts(200), "doc_old"),
            )
            conn.execute(
                "INSERT INTO knowledge_chunks (id, document_id, chunk_index, content, embedding) "
                "VALUES (?, ?, ?, ?, ?)", ("c1", "doc_old", 0, "text", "[0.1,0.2]")
            )
            conn.execute(
                "INSERT INTO knowledge_chunks (id, document_id, chunk_index, content, embedding) "
                "VALUES (?, ?, ?, ?, ?)", ("c2", "doc_old", 1, "text2", "[0.3,0.4]")
            )
        result = svc.run(dry_run=False)
        assert result["documents"]["archived"] == 1
        with db.get_connection() as conn:
            d = dict(conn.execute("SELECT * FROM documents WHERE id = 'doc_old'").fetchone())
            emb = [r[0] for r in conn.execute("SELECT embedding FROM knowledge_chunks WHERE document_id = 'doc_old'").fetchall()]
        assert d["embedding"] is None and d["vector_archived"] == 1
        assert all(e is None for e in emb)


class TestArchiveJob:
    def test_cron_match(self):
        assert cron_matches("30 3 * * *", datetime(2026, 1, 1, 3, 30)) is True
        assert cron_matches("30 3 * * *", datetime(2026, 1, 1, 3, 31)) is False

    def test_disabled_job_noop(self, env):
        settings = ArchiveSettings(enabled=False, archive_dir=env["archive_dir"])
        job = ArchiveJob(settings=settings)
        assert job.run_if_due(datetime(2026, 1, 1, 3, 30)) is None
        assert job.run_once(dry_run=True)["history"]["exported"] == 0

    def test_run_if_due_once_per_minute(self, env):
        db = env["db"]
        _insert_history(db, "h_warm", "温记录", days_ago=20)
        job = ArchiveJob(settings=env["settings"], service=env["service"])
        due = datetime.now().replace(hour=3, minute=30, second=0, microsecond=0)
        first = job.run_if_due(due)
        assert first is not None and first["history"]["exported"] == 1
        # 同一分钟再次调用 → 防重入
        assert job.run_if_due(due) is None

    def test_job_leader_lock_blocks_non_leader(self, env):
        class _DenyLock:
            def try_acquire(self):
                return False

            def renew(self):
                return False

        _insert_history(env["db"], "h_warm", "温记录", days_ago=20)
        job = ArchiveJob(settings=env["settings"], service=env["service"], lock=_DenyLock())
        due = datetime.now().replace(hour=3, minute=30, second=0, microsecond=0)
        assert job.run_if_due(due) is None
        assert _row(env["db"], "h_warm")["archived_at"] is None


class TestStore:
    def test_local_store_rejects_traversal(self, tmp_path):
        store = LocalArchiveStore(str(tmp_path / "a"))
        with pytest.raises(ArchiveStoreError):
            store.put("../evil.txt", b"x")
        with pytest.raises(ArchiveStoreError):
            store.get("file:///etc/passwd")

    def test_put_get_delete_exists_roundtrip(self, tmp_path):
        store = LocalArchiveStore(str(tmp_path / "a"))
        uri = store.put("history/2026/2026-01/x.json.gz", b"abc")
        assert store.exists(uri)
        assert store.get(uri) == b"abc"
        assert store.delete(uri) is True
        assert store.exists(uri) is False
        assert store.delete(uri) is False

    def test_oss_store_with_fake_service(self, tmp_path):
        from services.archive.store import OSSArchiveStore

        class _FakeBucket:
            def __init__(self):
                self.data = {}

            def put_object(self, key, data, headers=None):
                self.data[key] = data

                class _R:
                    status = 200

                return _R()

            def get_object(self, key):
                import io

                return io.BytesIO(self.data[key])

        class _FakeOSS:
            is_available = True

            def __init__(self):
                self._bucket = _FakeBucket()

            def upload_bytes(self, data, remote, content_type=None):
                self._bucket.put_object(remote, data)
                return {"success": True}

            def delete_file(self, remote):
                return self._bucket.data.pop(remote, None) is not None

            def file_exists(self, remote):
                return remote in self._bucket.data

        store = OSSArchiveStore(_FakeOSS(), prefix="archive/")
        uri = store.put("history/2026/x.json.gz", b"hello")
        assert uri == "oss://archive/history/2026/x.json.gz"
        assert store.exists(uri)
        assert store.get(uri) == b"hello"
        assert store.delete(uri) is True
        assert not store.exists(uri)
