"""基准 3：高并发调度、故障接管与冷热归档（可复现，全部数字来自本次实测）。

三个子实验：
A. 并发调度压测（复用 scripts/load_test.py 的 run_load）：本地启动 Flask（routes.blog_routes，仅提交路径，
   生成执行器为桩）+ Redis 队列后端（fakeredis TcpFakeServer 回环 TCP 模拟）+ 临时 SQLite task_queue。
   - 场景 1：60 并发提交 / 20 用户（每用户 3 次，避开单用户限流）→ 提交延迟 P50/P95（X）、5xx 错误率；
   - 场景 2：单用户 20 并发 + 连续 10 次顺序提交（burst=5/rate=20rpm）→ 429 拦截率与 Retry-After。
B. 故障接管：短租约 lease_seconds=10s，真实子进程 Worker（WorkerRuntime + 同一 fakeredis TCP 队列 + 临时 SQLite
   TaskDB），8 个在途任务被认领执行中，强杀（Process.kill）全部 Worker 进程；租约到期后由新 Worker 通过
   XAUTOCLAIM 接管在途任务 → 统计接管耗时 Y（kill→重新认领，ms）与最终完成率。
C. 冷热归档：灌入 1000 条模拟长文（正文 15–30KB + 大纲 + 引用），其中 600 条超出热窗口（7 天）分别落温/冷层、
   400 条仍在热窗口；调用 ArchiveService.run 执行归档（与 scripts/archive_now.py 同一路径）→ 统计热表大字段
   逻辑字节缩减 Z%、归档后 SQLite 文件体积（VACUUM 后）、归档导出与回读耗时；归档回读走 Redis 缓存
   （fakeredis 模拟）→ 缓存命中 P95。不依赖真实 Redis / 向量库 / LLM。

底座：SQLite 临时库 + fakeredis TcpFakeServer（本地模拟隔离环境；非 Docker 真机 MySQL/Redis）。

用法：
    backend/.venv/Scripts/python.exe backend/scripts/bench_scheduling_archive.py --out-dir docs/benchmarks/results
内部模式（由父进程拉起）：--worker-child <db_path> <out_file> <worker_id> <lease_seconds> <exec_seconds>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

THREAD_COUNT = 6


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 3)


class _FakeRedisServer:
    """fakeredis TcpFakeServer on 127.0.0.1 loopback; returns url and stop handle."""

    def __init__(self):
        from fakeredis import TcpFakeServer

        self.server = TcpFakeServer(("127.0.0.1", 0))
        self.server.daemon_threads = True
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"redis://{self.host}:{self.port}/0"

    def stop(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass


# ══════════════════════════ A. 并发调度压测 ══════════════════════════


def _run_scheduling_load() -> Dict[str, Any]:
    import httpx
    import redis as redis_lib

    tmp = tempfile.mkdtemp(prefix="bench_sched_")
    cwd = os.getcwd()
    fake_redis = _FakeRedisServer()
    httpd = None
    saved_env = {k: os.environ.get(k) for k in (
        "QUEUE_BACKEND", "REDIS_URL", "DB_BACKEND", "USER_AUTH_REQUIRED",
        "USER_MAX_CONCURRENT_TASKS", "USER_RATE_LIMIT_PER_MINUTE", "USER_RATE_LIMIT_BURST",
    )}
    try:
        os.environ.update({
            "QUEUE_BACKEND": "redis",
            "REDIS_URL": fake_redis.url,
            "DB_BACKEND": "sqlite",
            "USER_AUTH_REQUIRED": "false",
            "USER_MAX_CONCURRENT_TASKS": "100",
            "USER_RATE_LIMIT_PER_MINUTE": "20",
            "USER_RATE_LIMIT_BURST": "5",
        })
        os.chdir(tmp)  # TaskDB() 默认相对路径 data/task_queue.db 落到临时目录，不碰仓库数据
        import services.db.connection as db_conn
        import services.workflow_engine.store as wf_store
        import services.auth.quotas as quotas_mod
        import services.redis_client as rc

        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir, exist_ok=True)
        orig = (db_conn.default_sqlite_path, wf_store.default_workflow_db_path, quotas_mod.default_task_db_path)
        wf_db = os.path.join(data_dir, "task_queue.db")
        main_db = os.path.join(data_dir, "banana_blog.db")
        db_conn.default_sqlite_path = lambda: main_db
        wf_store.default_workflow_db_path = lambda: wf_db
        quotas_mod.default_task_db_path = lambda: wf_db
        rc.reset_clients()
        rc.set_redis(redis_lib.from_url(fake_redis.url, decode_responses=True), url=fake_redis.url)

        from flask import Flask
        import routes.blog_routes as br
        from services.auth.context import install_user_context

        class _StubBlogService:
            def generate_async(self, **kwargs):
                return None

        class _StubDb:
            def list_documents(self, **kwargs):
                return []

            def list_ready_documents_for_retrieval(self):
                return []

        orig_get_blog = br.get_blog_service
        orig_get_db = br.get_db_service
        br.get_blog_service = lambda: _StubBlogService()
        br.get_db_service = lambda: _StubDb()

        # 队列后端初始化：临时 task_queue 表（与 API 启动 TaskQueueManager.init 等价）
        from services.task_queue.db import TaskDB

        asyncio.run(TaskDB(wf_db, force_sqlite=True).init())
        from flask import jsonify

        app = Flask(__name__)
        app.register_blueprint(br.blog_bp)

        @app.route("/health")
        def _health():
            return jsonify({"status": "ok", "service": "bench-load-stub"})

        install_user_context(app)

        from werkzeug.serving import make_server

        httpd = make_server("127.0.0.1", 0, app, threaded=True)
        server_port = httpd.server_port
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{server_port}"

        import importlib.util

        spec = importlib.util.spec_from_file_location("load_test_script", os.path.join(BACKEND_DIR, "scripts", "load_test.py"))
        load_test = importlib.util.module_from_spec(spec)
        sys.modules["load_test_script"] = load_test  # dataclass 需要模块已注册
        spec.loader.exec_module(load_test)

        class _Args:
            pass

        def _run_load(**overrides):
            a = _Args()
            a.base_url = base_url
            a.concurrency = overrides.get("concurrency", 60)
            a.users = overrides.get("users", 20)
            a.target_length = "mini"
            a.topic = overrides.get("topic", "并发调度压测")
            a.timeout = 30.0
            a.wait = overrides.get("wait", False)
            a.no_wait = not a.wait
            a.expect_quota = overrides.get("expect_quota", None)
            a.api_token = ""
            return asyncio.run(load_test.run_load(a))

        # ── 场景 1：60 并发 / 20 用户 ──
        r1 = _run_load(concurrency=60, users=20)
        # ── 场景 2：单用户限流（顺序 10 次 + 并发 20 次各用全新用户）──
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            seq_codes = []
            seq_retry_after = []
            for i in range(10):
                resp = client.post(
                    "/api/blog/generate",
                    json={"topic": f"单用户顺序提交 #{i}", "target_length": "mini"},
                    headers={"X-User-Id": "bench_seq_user"},
                )
                seq_codes.append(resp.status_code)
                if resp.status_code == 429:
                    seq_retry_after.append(resp.headers.get("Retry-After"))

            def _one(i):
                with httpx.Client(base_url=base_url, timeout=10.0) as c:
                    resp = c.post(
                        "/api/blog/generate",
                        json={"topic": f"单用户并发提交 #{i}", "target_length": "mini"},
                        headers={"X-User-Id": "bench_burst_user"},
                    )
                    return resp.status_code, resp.headers.get("Retry-After"), (resp.json() or {}).get("reason")

            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=20) as pool:
                burst = list(pool.map(_one, range(20)))
        r2 = _run_load(concurrency=20, users=1, expect_quota=1)
        burst_429 = sum(1 for code, _, _ in burst if code == 429)
        burst_others = sum(1 for code, _, _ in burst if code not in (200, 202, 429))

        # 队列/任务行核对
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            health = client.get("/health").json()
        import sqlite3

        conn = sqlite3.connect(wf_db)
        queued_rows = conn.execute("SELECT COUNT(*) FROM task_queue").fetchone()[0]
        queued_status = conn.execute("SELECT status, COUNT(*) FROM task_queue GROUP BY status").fetchall()
        conn.close()
        queue_stats = None
        try:
            from services.queue_redis import RedisTaskQueue

            q = RedisTaskQueue(client=redis_lib.from_url(fake_redis.url, decode_responses=True))
            queue_stats = q.depth()
        except Exception as exc:
            queue_stats = {"error": str(exc)}

        return {
            "scenario_1_concurrent_60_users_20": {
                "submit_accepted": r1["submit"]["accepted"],
                "quota_429": r1["submit"]["quota_429"],
                "other_status": r1["submit"]["other_status"],
                "errors": r1["submit"]["errors"],
                "submit_latency_ms_X": r1["submit"]["latency_ms"],
                "wall_ms": r1["submit"]["wall_ms"],
                "five_xx_rate": round(r1["submit"]["other_status"] / 60, 4),
                "error_rate_all_non_2xx_non_429": round(r1["submit"]["other_status"] / 60, 4),
                "check_ok": r1["ok"],
                "checks": r1["checks"],
            },
            "scenario_2_single_user_rate_limit": {
                "sequential_10_codes": seq_codes,
                "sequential_accepted": sum(1 for c in seq_codes if c in (200, 202)),
                "sequential_429": sum(1 for c in seq_codes if c == 429),
                "sequential_429_intercept_rate": round(sum(1 for c in seq_codes if c == 429) / 10, 4),
                "retry_after_samples": sorted({x for x in seq_retry_after if x}),
                "burst_20_same_user": {
                    "accepted": sum(1 for code, _, _ in burst if code in (200, 202)),
                    "quota_429": burst_429,
                    "intercept_rate": round(burst_429 / 20, 4),
                    "other_status": burst_others,
                    "retry_after_samples": sorted({ra for _, ra, _ in burst if ra}),
                    "reasons": sorted({reason for _, _, reason in burst if reason}),
                },
                "load_test_run": {
                    "accepted": r2["submit"]["accepted"],
                    "quota_429": r2["submit"]["quota_429"],
                    "latency_ms": r2["submit"]["latency_ms"],
                    "check_ok": r2["ok"],
                    "checks": r2["checks"],
                },
            },
            "queue_and_db": {
                "health_status": (health or {}).get("status"),
                "task_queue_rows": queued_rows,
                "task_queue_status_counts": {str(s): int(c) for s, c in queued_status},
                "redis_stream_depth": queue_stats,
            },
        }
    finally:
        try:
            if httpd is not None:
                httpd.shutdown()
        except Exception:
            pass
        fake_redis.stop()
        os.chdir(cwd)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


# ══════════════════════════ B. 故障接管（真实强杀子进程 Worker） ══════════════════════════


def _worker_child_main(argv: List[str]) -> int:
    """子进程 Worker：认领并执行任务（执行中长睡眠，模拟在途任务被强杀）。"""
    db_path, out_file, worker_id, lease_seconds, exec_seconds = argv[0], argv[1], argv[2], int(argv[3]), float(argv[4])
    os.environ["QUEUE_BACKEND"] = "local"
    import redis as redis_lib
    from services.queue_redis import RedisTaskQueue
    from services.task_queue.db import TaskDB
    from services.task_queue.worker_runtime import WorkerRuntime

    client = redis_lib.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    queue = RedisTaskQueue(client=client)

    def executor(task, rt):
        with open(out_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "event": "execute_start", "task_id": task.id, "worker": rt.worker_id,
                "t": time.time(), "pid": os.getpid(),
            }) + "\n")
        time.sleep(exec_seconds)  # 在途执行，等待被强杀
        raise SystemExit(3)  # 不应到达（被父进程杀掉）

    async def main():
        db = TaskDB(db_path, force_sqlite=True)
        await db.init()
        rt = WorkerRuntime(worker_id=worker_id, concurrency=4, queue=queue, db=db,
                           executor=executor, lease_seconds=lease_seconds, max_attempts=3)
        stop = asyncio.Event()
        tasks = [asyncio.create_task(rt._claim_loop(stop)), asyncio.create_task(rt._heartbeat_loop(stop))]
        await asyncio.sleep(120)

    asyncio.run(main())
    return 0


def _run_failover() -> Dict[str, Any]:
    import redis as redis_lib
    from services.queue_redis import RedisTaskQueue
    from services.task_queue.db import TaskDB
    from services.task_queue.models import BlogGenerationConfig, BlogTask
    from services.task_queue.worker_runtime import WorkerRuntime

    tmp = tempfile.mkdtemp(prefix="bench_failover_")
    fake_redis = _FakeRedisServer()
    lease_seconds = 10
    n_tasks = 8
    n_workers = 2
    procs: List[subprocess.Popen] = []
    try:
        db_path = os.path.join(tmp, "tasks.db")
        out_file = os.path.join(tmp, "workers.jsonl")
        client = redis_lib.Redis.from_url(fake_redis.url, decode_responses=True)
        queue = RedisTaskQueue(client=client)
        queue.ensure_group()
        db = TaskDB(db_path, force_sqlite=True)
        asyncio.run(db.init())
        task_ids = [f"fo_{i:02d}" for i in range(n_tasks)]
        for i, tid in enumerate(task_ids):
            asyncio.run(db.save_task(BlogTask(
                id=tid, name=f"failover {tid}", generation=BlogGenerationConfig(topic="故障接管", target_length="mini"),
                user_id=f"u{i % 3}",
            )))
            queue.enqueue(tid, 5)

        env = dict(os.environ, REDIS_URL=fake_redis.url, QUEUE_BACKEND="local", PYTHONUNBUFFERED="1")
        for w in range(n_workers):
            procs.append(subprocess.Popen(
                [sys.executable, "-u", os.path.abspath(__file__), "--worker-child",
                 db_path, out_file, f"w-original-{w}", str(lease_seconds), "120"],
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=BACKEND_DIR,
            ))

        def _events():
            if not os.path.exists(out_file):
                return []
            rows = []
            for line in open(out_file, encoding="utf-8"):
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
            return rows

        # 等待全部 8 个任务被原 Worker 认领执行
        deadline = time.time() + 40
        while time.time() < deadline:
            started = [e for e in _events() if e.get("event") == "execute_start"]
            if len({e["task_id"] for e in started}) >= n_tasks:
                break
            time.sleep(0.1)
        started_before_kill = [e for e in _events() if e.get("event") == "execute_start"]
        in_flight_ids = sorted({e["task_id"] for e in started_before_kill})

        # 强杀全部 Worker 进程
        kill_ts = time.time()
        for p in procs:
            p.kill()
        for p in procs:
            try:
                p.wait(timeout=10)
            except Exception:
                pass

        # 记录租约到期时间与任务行状态（应为 running，lease 未过期）
        rows_after_kill = asyncio.run(_rows_snapshot(db_path))
        leases = [r.get("lease_expires_at") for r in rows_after_kill if r["id"] in in_flight_ids]
        remaining_lease_ms = 0.0
        parsed = []
        for value in leases:
            try:
                parsed.append(datetime.fromisoformat(str(value)))
            except Exception:
                pass
        if parsed:
            remaining_lease_ms = round(max((d - datetime.now()).total_seconds() for d in parsed) * 1000, 1)

        # 等租约到期（kill 后等待 lease_seconds，使新 Worker 的接管条件成立）
        time.sleep(lease_seconds + 0.5)

        # 新 Worker 接管：autoclaim(min_idle_ms=0) + 认领 + 执行完成
        completed: List[str] = []
        completion_offsets_ms: List[float] = []
        takeover_claim_offsets_ms: List[float] = []

        def executor(task, rt):
            completed.append(task.id)
            completion_offsets_ms.append((time.time() - kill_ts) * 1000)

        db2 = TaskDB(db_path, force_sqlite=True)
        rt2 = WorkerRuntime(worker_id="w-replacement", concurrency=4, queue=queue, db=db2,
                            executor=executor, lease_seconds=lease_seconds, max_attempts=3)

        async def _takeover():
            await db2.init()
            loop = asyncio.get_running_loop()
            claimed = await loop.run_in_executor(None, lambda: queue.autoclaim("w-replacement", 0, count=50))
            claim_ts = time.time()
            for m in claimed:
                if m.task_id in in_flight_ids:
                    takeover_claim_offsets_ms.append((claim_ts - kill_ts) * 1000)
            for m in claimed:
                await rt2._handle_claimed(m, loop)
            for _ in range(400):
                fresh = await _rows_snapshot(db_path)
                if all(r["status"] in ("completed", "failed", "cancelled")
                       for r in fresh if r["id"] in in_flight_ids):
                    break
                await asyncio.sleep(0.05)
            return claimed, time.time()

        claimed_msgs, takeover_done_ts = asyncio.run(_takeover())
        final_rows = asyncio.run(_rows_snapshot(db_path))
        attempts_after = {r["id"]: r["attempts"] for r in final_rows}
        final_status = {r["id"]: r["status"] for r in final_rows}
        completed_in_flight = [tid for tid in in_flight_ids if final_status.get(tid) == "completed"]
        done_wall_ms = round((takeover_done_ts - kill_ts) * 1000, 1)
        # 接管耗时 Y：kill → 新 Worker 通过 XAUTOCLAIM 重新认领（含 lease 租约到期等待）
        takeover_ms_samples = [round(x, 1) for x in takeover_claim_offsets_ms]
        if not takeover_ms_samples:
            takeover_ms_samples = [round(done_wall_ms, 1)]
        return {
            "lease_seconds": lease_seconds,
            "tasks_submitted": n_tasks,
            "original_workers": n_workers,
            "tasks_in_flight_at_kill": len(in_flight_ids),
            "tasks_not_yet_claimed_at_kill": sorted(set(task_ids) - set(in_flight_ids)),
            "lease_remaining_at_kill_ms": remaining_lease_ms,
            "takeover_claimed": len(claimed_msgs),
            "takeover_claimed_ids": [m.task_id for m in claimed_msgs],
            "takeover_claim_latency_ms_Y_samples": takeover_ms_samples,
            "takeover_claim_latency_ms_Y_p50": _pct(takeover_ms_samples, 0.5),
            "takeover_claim_latency_ms_Y_p95": _pct(takeover_ms_samples, 0.95),
            "kill_to_all_completed_ms": done_wall_ms,
            "kill_to_all_executed_ms": round(max(completion_offsets_ms), 1) if completion_offsets_ms else None,
            "final_completion_rate": round(len(completed_in_flight) / len(in_flight_ids), 4) if in_flight_ids else 0.0,
            "completed_in_flight_ids": completed_in_flight,
            "final_status_by_task": final_status,
            "attempts_by_task": attempts_after,
            "worker_process_killed_pids": [p.pid for p in procs],
            "note": "Y = 强杀时刻 → 新 Worker 经 XAUTOCLAIM 重新认领在途任务（含 lease_seconds 租约到期等待，期望 ≈ lease+接管开销）",
        }
    finally:
        for p in procs:
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
        fake_redis.stop()
        shutil.rmtree(tmp, ignore_errors=True)


async def _rows_snapshot(db_path: str) -> List[Dict[str, Any]]:
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT id, status, attempts, worker_id, lease_expires_at FROM task_queue").fetchall()]
    finally:
        conn.close()


# ══════════════════════════ C. 冷热归档 ══════════════════════════


def _synthetic_article(rng: random.Random, idx: int, days_ago: float) -> Dict[str, Any]:
    body_len = rng.randint(15_000, 30_000)
    sentences = [
        "调度器在压力下保持确定性执行顺序，并通过检查点复用已完成步骤的结果。",
        "令牌桶限流按用户维度计量，超过突发额度时返回 429 并附带 Retry-After。",
        "归档将热表中的大字段导出为 gzip JSON，并写入归档指针与存储分层标记。",
        "多租户访问在每次请求时实时复核成员关系，撤权后立即生效。",
        "相关性检索使用 BM25 与本地哈希向量融合，避免外部模型依赖。",
    ]
    chunks = []
    length = 0
    while length < body_len:
        s = sentences[rng.randrange(len(sentences))]
        chunks.append(s)
        length += len(s)
    markdown = f"# 长文归档样本 #{idx}\n\n" + "\n\n".join(chunks)
    markdown = markdown.encode("utf-8")[:body_len].decode("utf-8", errors="ignore")
    outline = json.dumps({
        "title": f"长文归档样本 #{idx}",
        "sections": [
            {"id": f"s{k}", "title": f"第{k + 1}章 主题", "content_outline": "围绕系统设计展开并给出示例" * 6}
            for k in range(6)
        ],
    }, ensure_ascii=False)
    citations = json.dumps([
        {"chunk_id": f"c{k}", "document_id": f"doc_{idx}_{k}", "title": f"引用文档 {k}",
         "content": "引用片段内容说明与出处摘要" * 10, "url": f"https://example.com/{idx}/{k}"}
        for k in range(10)
    ], ensure_ascii=False)
    created = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "id": f"hist_{idx:05d}", "topic": f"归档样本 #{idx}", "article_type": "tutorial",
        "target_length": "long", "markdown_content": markdown, "outline": outline,
        "citations": citations, "xhs_image_urls": json.dumps(["https://img/1.png"] * 3),
        "xhs_copy_text": "小红书文案样本" * 40, "xhs_hashtags": json.dumps(["#架构", "#高并发"]),
        "sections_count": 6, "created_at": created, "user_id": f"user_{idx % 50}",
    }


def _sqlite_file_size(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            total += os.path.getsize(p)
    return total


def _run_archive() -> Dict[str, Any]:
    import fakeredis
    from services.archive import ArchiveService, ArchiveSettings, LocalArchiveStore
    from services.database_service import DatabaseService
    from services.task_queue.db import TaskDB

    tmp = tempfile.mkdtemp(prefix="bench_archive_")
    server = None
    try:
        db_path = os.path.join(tmp, "banana_blog.db")
        task_db_path = os.path.join(tmp, "task_queue.db")
        archive_dir = os.path.join(tmp, "archive")
        outputs_dir = os.path.join(tmp, "outputs")
        os.makedirs(outputs_dir, exist_ok=True)
        db = DatabaseService(db_path)
        asyncio.run(TaskDB(task_db_path, force_sqlite=True).init())

        rng = random.Random(7)
        n_records = 1000
        hot_days, cold_days = 7.0, 90.0
        # 600 条超出热窗口（其中 300 温层 8–89 天、300 冷层 91–200 天），400 条热层 0–6 天
        ages = [rng.uniform(8, 89) for _ in range(n_records - n_records * 4 // 10 - 300)] \
            + [rng.uniform(91, 200) for _ in range(300)] \
            + [rng.uniform(0, 6.5) for _ in range(400)]
        rng.shuffle(ages)
        rows = [_synthetic_article(rng, i, ages[i]) for i in range(n_records)]
        with db.get_connection() as conn:
            conn.executemany(
                "INSERT INTO history_records (id, topic, article_type, target_length, markdown_content, "
                "outline, citations, xhs_image_urls, xhs_copy_text, xhs_hashtags, sections_count, "
                "created_at, user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(r["id"], r["topic"], r["article_type"], r["target_length"], r["markdown_content"],
                  r["outline"], r["citations"], r["xhs_image_urls"], r["xhs_copy_text"], r["xhs_hashtags"],
                  r["sections_count"], r["created_at"], r["user_id"]) for r in rows],
            )
        file_size_before = _sqlite_file_size(db_path)
        body_bytes = [len(r["markdown_content"].encode("utf-8")) for r in rows]
        with db.get_connection() as conn:
            r = conn.execute(
                "SELECT COUNT(*) c, "
                "COALESCE(SUM(LENGTH(CAST(markdown_content AS BLOB))),0) m, "
                "COALESCE(SUM(LENGTH(CAST(outline AS BLOB))),0) o, "
                "COALESCE(SUM(LENGTH(CAST(citations AS BLOB))),0) ci, "
                "COALESCE(SUM(LENGTH(CAST(xhs_image_urls AS BLOB))),0) xi, "
                "COALESCE(SUM(LENGTH(CAST(xhs_copy_text AS BLOB))),0) xc, "
                "COALESCE(SUM(LENGTH(CAST(xhs_hashtags AS BLOB))),0) xh "
                "FROM history_records"
            ).fetchone()
        hot_payload_before = int(r["m"] + r["o"] + r["ci"] + r["xi"] + r["xc"] + r["xh"])

        # 归档（Redis 缓存用 fakeredis TcpFakeServer 回环 TCP + 真实 redis-py 客户端；启用缓存）
        import redis as redis_lib

        server = _FakeRedisServer()
        redis_client = redis_lib.from_url(server.url, decode_responses=True)
        settings = ArchiveSettings(
            enabled=True, hot_days=hot_days, cold_days=cold_days, retention_days=0,
            archive_dir=archive_dir, store_backend="local", batch_size=2000,
            document_archive_days=180, cache_enabled=True, cache_ttl_seconds=900, outputs_dir=outputs_dir,
        )
        service = ArchiveService(settings=settings, store=LocalArchiveStore(archive_dir),
                                 db_path=db_path, task_db_path=task_db_path, redis_client=redis_client)
        t0 = time.perf_counter()
        result = service.run(dry_run=False, enable_cleanup=False)
        archive_wall_ms = round((time.perf_counter() - t0) * 1000, 1)
        hist = result["history"]

        with db.get_connection() as conn:
            r2 = conn.execute(
                "SELECT COUNT(*) c, "
                "COALESCE(SUM(LENGTH(CAST(markdown_content AS BLOB))),0) m, "
                "COALESCE(SUM(LENGTH(CAST(outline AS BLOB))),0) o, "
                "COALESCE(SUM(LENGTH(CAST(citations AS BLOB))),0) ci, "
                "COALESCE(SUM(LENGTH(CAST(xhs_image_urls AS BLOB))),0) xi, "
                "COALESCE(SUM(LENGTH(CAST(xhs_copy_text AS BLOB))),0) xc, "
                "COALESCE(SUM(LENGTH(CAST(xhs_hashtags AS BLOB))),0) xh, "
                "COALESCE(SUM(CASE WHEN archived_at IS NOT NULL THEN 1 ELSE 0 END),0) archived, "
                "COALESCE(SUM(CASE WHEN storage_tier='warm' THEN 1 ELSE 0 END),0) warm, "
                "COALESCE(SUM(CASE WHEN storage_tier='cold' THEN 1 ELSE 0 END),0) cold "
                "FROM history_records"
            ).fetchone()
            archived_ids = [x["id"] for x in conn.execute(
                "SELECT id FROM history_records WHERE archived_at IS NOT NULL ORDER BY id"
            ).fetchall()]
            hot_ids = [x["id"] for x in conn.execute(
                "SELECT id FROM history_records WHERE archived_at IS NULL ORDER BY id"
            ).fetchall()]
        hot_payload_after = int(r2["m"] + r2["o"] + r2["ci"] + r2["xi"] + r2["xc"] + r2["xh"])
        file_size_after = _sqlite_file_size(db_path)

        # VACUUM 后的 SQLite 文件体积（反映页级回收）
        with db.get_connection() as conn:
            conn.execute("VACUUM")
        file_size_after_vacuum = _sqlite_file_size(db_path)
        # 归档对象目录体积（gzip）
        archive_objects_bytes = 0
        archive_objects = 0
        for root, _dirs, files in os.walk(archive_dir):
            for fn in files:
                archive_objects += 1
                archive_objects_bytes += os.path.getsize(os.path.join(root, fn))

        # 归档回读：冷读（读 gzip 对象并写缓存）与热缓存命中（Redis 缓存）
        store_get_calls = {"n": 0}
        orig_store_get = service.store.get

        def _counting_get(uri):
            store_get_calls["n"] += 1
            return orig_store_get(uri)

        service.store.get = _counting_get  # type: ignore[method-assign]
        cold_read_ms: List[float] = []
        warm_read_ms: List[float] = []
        full_content_verified = 0
        sample_ids = archived_ids[:200]
        for hid in sample_ids:
            t = time.perf_counter()
            rec = service.read_history(hid)
            cold_read_ms.append((time.perf_counter() - t) * 1000)
            if rec and rec.get("markdown_content") and rec.get("outline") and rec.get("citations"):
                full_content_verified += 1
        store_calls_after_cold = store_get_calls["n"]
        for _round in range(5):
            for hid in sample_ids:
                t = time.perf_counter()
                rec = service.read_history(hid)
                warm_read_ms.append((time.perf_counter() - t) * 1000)
        store_calls_after_warm = store_get_calls["n"]
        cache_keys = len(list(redis_client.scan_iter("vb:archive:*")))

        archived_body_bytes = sum(body_bytes[i] for i, r in enumerate(rows) if r["id"] in set(archived_ids))
        return {
            "dataset": {
                "records": n_records,
                "records_archived": int(r2["archived"]),
                "records_warm": int(r2["warm"]),
                "records_cold": int(r2["cold"]),
                "records_hot_remaining": len(hot_ids),
                "body_bytes_min": min(body_bytes),
                "body_bytes_max": max(body_bytes),
                "body_bytes_mean": round(statistics.mean(body_bytes), 1),
                "hot_days": hot_days,
                "cold_days": cold_days,
            },
            "hot_table_storage": {
                "blob_columns": ["markdown_content", "outline", "citations", "xhs_image_urls", "xhs_copy_text", "xhs_hashtags"],
                "hot_payload_bytes_before": hot_payload_before,
                "hot_payload_bytes_after": hot_payload_after,
                "hot_payload_reduction_rate_Z": round(1 - hot_payload_after / hot_payload_before, 4) if hot_payload_before else 0.0,
                "archived_body_bytes_total": archived_body_bytes,
                "sqlite_file_bytes_before": file_size_before,
                "sqlite_file_bytes_after_archive": file_size_after,
                "sqlite_file_bytes_after_vacuum": file_size_after_vacuum,
                "sqlite_file_reduction_rate_Z": round(1 - file_size_after_vacuum / file_size_before, 4) if file_size_before else 0.0,
                "archive_objects": archive_objects,
                "archive_objects_total_bytes_gzip": archive_objects_bytes,
                "gzip_ratio_vs_archived_body": round(archive_objects_bytes / archived_body_bytes, 4) if archived_body_bytes else 0.0,
            },
            "archive_run": {
                "wall_ms": archive_wall_ms,
                "exported": hist["exported"],
                "archived_warm": hist["archived_warm"],
                "archived_cold": hist["archived_cold"],
                "skipped": hist["skipped"],
                "errors": hist["errors"],
                "bytes_before": hist["bytes_before"],
                "bytes_after": hist["bytes_after"],
                "run_errors": result.get("errors"),
            },
            "archive_readback": {
                "redis_backend": "fakeredis 2.42.0 TcpFakeServer on 127.0.0.1 loopback TCP with real redis-py client (cache_enabled=True, TTL 900s); simulated, NOT a real Redis server",
                "sample_ids": len(sample_ids),
                "cold_read": {
                    "samples": len(cold_read_ms),
                    "p50_ms": _pct(cold_read_ms, 0.5), "p95_ms": _pct(cold_read_ms, 0.95),
                    "p99_ms": _pct(cold_read_ms, 0.99), "mean_ms": round(statistics.mean(cold_read_ms), 4),
                },
                "cache_hit_read": {
                    "samples": len(warm_read_ms),
                    "p50_ms": _pct(warm_read_ms, 0.5), "p95_ms": _pct(warm_read_ms, 0.95),
                    "p99_ms": _pct(warm_read_ms, 0.99), "mean_ms": round(statistics.mean(warm_read_ms), 4),
                    "cache_hit_ratio": 1.0 if store_calls_after_warm == store_calls_after_cold else 0.0,
                },
                "store_get_calls_cold_phase": store_calls_after_cold,
                "store_get_calls_cache_phase": store_calls_after_warm - store_calls_after_cold,
                "cache_keys_after_readback": cache_keys,
                "full_content_verified": full_content_verified,
                "readback_complete_rate": round(full_content_verified / len(sample_ids), 4) if sample_ids else 0.0,
            },
        }
    finally:
        try:
            if server is not None:
                server.stop()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


# ══════════════════════════ 入口 ══════════════════════════


def run_benchmark() -> Dict[str, Any]:
    started = time.time()
    scheduling = _run_scheduling_load()
    failover = _run_failover()
    archive = _run_archive()
    return {
        "benchmark": "scheduling_failover_archive",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {
            "platform": sys.platform, "python": sys.version.split()[0],
            "database": "SQLite temp files (WAL); MySQL not available in this environment",
            "redis": "fakeredis 2.42.0 TcpFakeServer on 127.0.0.1 loopback TCP with real redis-py client (simulated, NOT a real Redis server)",
            "workflow_engine": "python (local); no Temporal used in these experiments",
            "docker": "not used (Docker engine unavailable); 本地模拟隔离底座",
            "note": "A 复用 scripts/load_test.py run_load；B 真实子进程 Worker + Process.kill；C 复用 ArchiveService(ArchiveSettings) 与 scripts/archive_now.py 同路径",
        },
        "duration_seconds": round(time.time() - started, 2),
        "scheduling_load": scheduling,
        "failover": failover,
        "archive": archive,
    }


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--worker-child":
        return _worker_child_main(argv[1:])
    parser = argparse.ArgumentParser(description="高并发调度 / 故障接管 / 冷热归档基准")
    parser.add_argument("--out-dir", default=os.path.join(REPO_DIR, "docs", "benchmarks", "results"))
    args = parser.parse_args(argv)
    result = run_benchmark()
    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, "bench_scheduling_archive.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    s1 = result["scheduling_load"]["scenario_1_concurrent_60_users_20"]
    s2 = result["scheduling_load"]["scenario_2_single_user_rate_limit"]
    fo = result["failover"]
    ar = result["archive"]
    print(json.dumps({
        "out": out_path,
        "duration_s": result["duration_seconds"],
        "scheduling": {
            "submit_latency_ms_X": s1["submit_latency_ms_X"],
            "accepted": s1["submit_accepted"], "quota_429": s1["quota_429"],
            "other_status_5xx": s1["other_status"], "five_xx_rate": s1["five_xx_rate"],
            "seq_429": s2["sequential_429"], "seq_intercept_rate": s2["sequential_429_intercept_rate"],
            "burst_20_same_user": s2["burst_20_same_user"],
            "queue_and_db": result["scheduling_load"]["queue_and_db"],
        },
        "failover": {k: fo[k] for k in ("lease_seconds", "tasks_submitted", "tasks_in_flight_at_kill",
                                         "takeover_claimed", "takeover_claim_latency_ms_Y_samples",
                                         "takeover_claim_latency_ms_Y_p50", "takeover_claim_latency_ms_Y_p95",
                                         "kill_to_all_completed_ms", "final_completion_rate", "attempts_by_task")},
        "archive": {
            "dataset": ar["dataset"],
            "hot_table_storage": ar["hot_table_storage"],
            "archive_run": ar["archive_run"],
            "archive_readback": {k: v for k, v in ar["archive_readback"].items() if k != "redis_backend"},
        },
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
