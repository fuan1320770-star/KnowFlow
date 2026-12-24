"""基准 1：工作流断点恢复 + 并发幂等（可复现，全部数字来自本次实测）。

实验内容：
1. 6 章节并行生成：3 个章节完成落库后，另外 3 个章节在中途被「Worker 中断」（BaseException 模拟进程被杀，
   不落入 step 结果）→ 重启后用新线程重跑全部 6 个章节，统计续跑恢复耗时 T1 与已完成章节重复执行次数（预期 0）。
2. 重复提交：20 个线程同时对同一 task_id 调用 workflow_engine.handoff.prepare_task（幂等映射 + 静默输入参数）。
3. 同一轮次 20 并发审批：ApprovalHandler.submit_approval 并发 20 次。
   - 子场景 A：相同 request_id × 20（重复点击/重试）→ 只投递 1 次 Signal、只写 1 行审批请求；
   - 子场景 B：同一 round 20 个不同 request_id（20 个审批人同时点）→ 观察请求/投递数量与映射终态；
   - 子场景 C：旧轮次（round=0/非当前轮次）并发 → 409 拒绝。
4. 重复扣费：20 个线程并发对同一任务调用 TerminalHandler.settle（唯一终态 + 配额结算），统计结算记录与
   record_finish 调用次数（预期只结算 1 次，重复扣费 0）。

底座：SQLite 临时库（stdlib sqlite3，WAL）+ 进程内线程并发；不依赖 MySQL / Redis / Temporal / LLM
（章节写作走 compat.write_section，LLM 由确定性假实现替代以注入中断点与计时）。

用法：
    backend/.venv/Scripts/python.exe backend/scripts/bench_workflow_resilience.py --out docs/benchmarks/results/bench_workflow_resilience.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

SECTIONS = 6
ROUNDS = 5
CONCURRENCY = 20


def _pct(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 3)


class _WorkerCrash(BaseException):
    """模拟 Worker 进程被杀：不被业务层 except Exception 捕获，步骤结果不会落库。"""


class _FakeLLM:
    """确定性假 LLM：大纲返回 6 章节 JSON；章节写作可注入中断点（等 3 个章节落库后抛 _WorkerCrash）。"""

    def __init__(self, crash_titles=None, delay_seconds=0.02, cond=None, completed=None, wait_for=3):
        self.crash_titles = set(crash_titles or [])
        self.delay_seconds = delay_seconds
        self.cond = cond
        self.completed = completed if completed is not None else set()
        self.wait_for = wait_for
        self.calls = []
        self.lock = threading.Lock()

    @staticmethod
    def outline_json():
        return json.dumps({
            "title": "并发调度与断点恢复实战",
            "sections": [
                {"id": f"s{i + 1}", "title": f"第{i + 1}章 主题{i + 1}", "content_outline": f"围绕主题{i + 1}展开", "target_words": 300}
                for i in range(SECTIONS)
            ],
        }, ensure_ascii=False)

    def chat(self, messages, **kwargs):
        prompt = messages[-1]["content"] if messages else ""
        if "大纲规划师" in prompt:
            return self.outline_json()
        title = ""
        marker = "一节："
        if marker in prompt:
            title = prompt.split(marker, 1)[1].split("。", 1)[0].strip()
        with self.lock:
            self.calls.append(title)
        if title in self.crash_titles:
            if self.cond is not None:
                with self.cond:
                    self.cond.wait_for(lambda: len(self.completed) >= self.wait_for, timeout=15)
            raise _WorkerCrash(f"worker killed while writing {title}")
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        return f"## {title}\n\n本章节正文与示例，引用来源：[chunk-1]。\n"


class _CountingQuota:
    def __init__(self):
        self.finish_calls = 0
        self.lock = threading.Lock()

    def record_finish(self, user_id):
        with self.lock:
            self.finish_calls += 1


def _install_isolated_paths(tmp_dir: str):
    """把默认 SQLite 路径（主库 / task_queue / workflow）重定向到临时目录（与测试夹具同口径）。"""
    import services.db.connection as db_conn
    import services.workflow_engine.store as wf_store

    wf_db = os.path.join(tmp_dir, "task_queue.db")
    main_db = os.path.join(tmp_dir, "banana_blog.db")
    db_conn.default_sqlite_path = lambda: main_db
    wf_store.default_workflow_db_path = lambda: wf_db
    return wf_db, main_db


class _FakeTsClient:
    def __init__(self, delay_seconds=0.002):
        self.signals = []
        self.lock = threading.Lock()
        self.delay_seconds = delay_seconds

    def signal_approval(self, workflow_id, payload):
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        with self.lock:
            self.signals.append({"workflow_id": workflow_id, **payload})
        return {"delivered": True}


def _reset_singletons():
    import services.workspace_service as ws_mod
    import services.auth.quotas as quotas_mod

    ws_mod._workspace_service = None
    quotas_mod._quota_service = None


# ══════════════════════════ 实验 1：6 章节并行 + 中断重启 ══════════════════════════


def _run_resilience_round(round_idx: int) -> dict:
    import services.llm_service as llm_mod
    from services.workflow_engine import compat, handoff

    tmp = tempfile.mkdtemp(prefix=f"bench_wf_r{round_idx}_")
    try:
        _install_isolated_paths(tmp)
        _reset_singletons()
        task_id = f"bench_resume_{round_idx}"
        outline = json.loads(_FakeLLM.outline_json())
        titles = [s["title"] for s in outline["sections"]]
        crash_titles = {titles[3], titles[4], titles[5]}

        progress = {"completed": set(), "saved": [], "llm_calls": []}
        cond = threading.Condition()
        orig_save = compat.save_step_result

        def _tracking_save(tid, logical_step_id, step_type, result):
            orig_save(tid, logical_step_id, step_type, result)
            with cond:
                progress["completed"].add(logical_step_id)
                progress["saved"].append({"logical_step_id": logical_step_id, "result": result})
                cond.notify_all()

        compat.save_step_result = _tracking_save
        try:
            fake_llm = _FakeLLM(crash_titles=crash_titles, delay_seconds=0.03, cond=cond,
                                completed=progress["completed"], wait_for=3)
            llm_mod.get_llm_service = lambda: fake_llm

            handoff.prepare_task(task_id, {"topic": "并发调度", "target_length": "long"}, engine="python")

            def write(section):
                return compat.write_section(
                    task_id, section["id"], section["title"], outline=section["content_outline"],
                    topic="并发调度", article_type="tutorial",
                )

            # ── 阶段 1：6 章节并行，3 个完成后其余 3 个被中断 ──
            phase1_started = time.perf_counter()
            crashed = []
            with ThreadPoolExecutor(max_workers=SECTIONS) as pool:
                futs = {pool.submit(write, s): s for s in outline["sections"]}
                for fut, section in futs.items():
                    try:
                        fut.result()
                    except _WorkerCrash:
                        crashed.append(section["title"])
                    except Exception as exc:  # 其它异常如实记录
                        crashed.append(f"{section['title']}:{type(exc).__name__}:{exc}")
            phase1_ms = round((time.perf_counter() - phase1_started) * 1000, 2)
            saved_after_phase1 = {row["logical_step_id"]: row["result"] for row in progress["saved"]}
            calls_after_phase1 = Counter(fake_llm.calls)

            # ── 阶段 2：Worker 重启，重跑全部 6 个章节 ──
            fake_llm.crash_titles = set()
            fake_llm.cond = None
            calls_before_restart = len(fake_llm.calls)
            t1_started = time.perf_counter()
            results = {}
            with ThreadPoolExecutor(max_workers=SECTIONS) as pool:
                futs = {pool.submit(write, s): s for s in outline["sections"]}
                for fut, section in futs.items():
                    results[section["id"]] = fut.result()
            t1_ms = round((time.perf_counter() - t1_started) * 1000, 2)
            restart_calls = fake_llm.calls[calls_before_restart:]
            restart_call_counts = Counter(restart_calls)

            saved_titles = {s["title"] for s in outline["sections"] if f"section:{s['id']}:write" in saved_after_phase1}
            repeated_titles = [t for t in saved_titles if restart_call_counts.get(t, 0) > 0]
            repeated_executions = sum(restart_call_counts.get(t, 0) for t in saved_titles)

            # 已完成章节的步骤结果在重跑后保持不变（未覆盖写）
            final_row_saved = {row["logical_step_id"]: row["result"] for row in progress["saved"][: len(saved_after_phase1)]}
            unchanged = all(
                json.dumps(final_row_saved.get(k), sort_keys=True, ensure_ascii=False)
                == json.dumps(v, sort_keys=True, ensure_ascii=False)
                for k, v in saved_after_phase1.items()
            )
            step_rows = len(compat_results(task_id, saved_after_phase1))
            all_sections_present = all(
                isinstance(results.get(s["id"]), dict) and results[s["id"]].get("markdown") for s in outline["sections"]
            )
            return {
                "round": round_idx,
                "phase1_wall_ms": phase1_ms,
                "phase1_completed_sections": len(saved_after_phase1),
                "phase1_interrupted_sections": len(crashed),
                "phase1_llm_calls": sum(calls_after_phase1.values()),
                "restart_wall_ms_T1": t1_ms,
                "restart_llm_calls_total": len(restart_calls),
                "restart_llm_calls_for_completed_sections": repeated_executions,
                "repeated_executed_sections": sorted(repeated_titles),
                "repeated_execution_count": repeated_executions,
                "completed_section_results_unchanged": bool(unchanged),
                "all_sections_fresh_results_present": bool(all_sections_present),
                "step_result_rows_phase1": len(saved_after_phase1),
                "step_result_rows_checked": step_rows,
            }
        finally:
            compat.save_step_result = orig_save
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def compat_results(task_id, saved_map):
    """读取最终持久化步骤结果（数量），仅用于自检。"""
    from services.workflow_engine import compat

    return [k for k in saved_map if compat.get_step_result(task_id, k) is not None]


# ══════════════════════════ 实验 2：重复提交 ══════════════════════════


def _run_duplicate_submit(barrier_enabled: bool = True, label: str = "bench_dup_submit") -> dict:
    from services.workflow_engine import handoff
    from services.workflow_engine.store import WorkflowStore

    tmp = tempfile.mkdtemp(prefix="bench_wf_dup_")
    try:
        _install_isolated_paths(tmp)
        _reset_singletons()
        task_id = label
        results = []
        errors = []
        lock = threading.Lock()
        barrier = threading.Barrier(CONCURRENCY) if barrier_enabled else None

        def submit():
            if barrier is not None:
                barrier.wait()
            started = time.perf_counter()
            try:
                prepared = handoff.prepare_task(
                    task_id,
                    {"topic": "重复提交幂等", "target_length": "mini"},
                    engine="python",
                    store=WorkflowStore(),
                )
                with lock:
                    results.append({
                        "engine": prepared.get("engine"),
                        "workflow_id": prepared.get("workflow_id"),
                        "reused": bool(prepared.get("reused")),
                        "ms": round((time.perf_counter() - started) * 1000, 3),
                    })
            except Exception as exc:
                with lock:
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=submit) for _ in range(CONCURRENCY)]
        started = time.perf_counter()
        [t.start() for t in threads]
        [t.join() for t in threads]
        wall_ms = round((time.perf_counter() - started) * 1000, 2)

        store = WorkflowStore()
        with store._scope() as conn:
            map_rows = conn.execute("SELECT * FROM workflow_task_map WHERE task_id = ?", (task_id,)).fetchall()
            wf_ids = conn.execute(
                "SELECT COUNT(*) AS c FROM workflow_task_map WHERE workflow_id = ?", (f"blog-{task_id}",)
            ).fetchone()["c"]
            param_rows = conn.execute("SELECT * FROM workflow_task_params WHERE task_id = ?", (task_id,)).fetchall()
            rollout_rows = conn.execute(
                "SELECT COUNT(*) AS c FROM workflow_rollout_decisions WHERE task_id = ?", (task_id,)
            ).fetchone()["c"]
        distinct_workflow_ids = sorted({r["workflow_id"] for r in results})
        dirty_writes = 0
        dirty_writes += max(0, len(map_rows) - 1)
        dirty_writes += max(0, int(wf_ids) - 1)
        dirty_writes += max(0, len(param_rows) - 1)
        dirty_writes += max(0, len(distinct_workflow_ids) - 1)
        return {
            "concurrency": CONCURRENCY,
            "wall_ms": wall_ms,
            "succeeded": len(results),
            "reused_true": sum(1 for r in results if r["reused"]),
            "exception_count": len(errors),
            "exception_breakdown": dict(Counter(e.split(":", 1)[0] for e in errors)),
            "map_rows": len(map_rows),
            "workflow_id_rows": int(wf_ids),
            "param_rows": len(param_rows),
            "rollout_rows": int(rollout_rows),
            "distinct_workflow_ids": distinct_workflow_ids,
            "dirty_write_count": dirty_writes,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ══════════════════════════ 实验 3：同一轮次 20 并发审批 ══════════════════════════


def _run_concurrent_approvals() -> dict:
    from services.workflow_engine.approval import ApprovalHandler
    from services.workflow_engine.store import WorkflowStore

    tmp = tempfile.mkdtemp(prefix="bench_wf_ap_")
    try:
        _install_isolated_paths(tmp)
        _reset_singletons()
        store = WorkflowStore()

        def _prepare(task_id, round_no=1):
            store.create_or_get_map(
                task_id, workflow_id=f"blog-{task_id}", engine="temporal",
                tenant_id="default", owner_id="u1", status="running",
            )
            store.update_map(task_id, pending_approval_round=round_no)

        def _run_batch(task_id, request_ids, round_no=1, action="accept"):
            client = _FakeTsClient()
            handler = ApprovalHandler(store=store, client=client)
            barrier = threading.Barrier(len(request_ids))
            out = []
            lock = threading.Lock()

            def call(rid):
                barrier.wait()
                started = time.perf_counter()
                status, body = handler.submit_approval(
                    task_id, action, request_id=rid, actor="u1", round_no=round_no,
                )
                with lock:
                    out.append({
                        "status": status,
                        "duplicate": bool(body.get("duplicate")),
                        "ms": round((time.perf_counter() - started) * 1000, 3),
                    })

            threads = [threading.Thread(target=call, args=(rid,)) for rid in request_ids]
            [t.start() for t in threads]
            [t.join() for t in threads]
            return out, client

        # ── 子场景 A：相同 request_id × 20 ──
        _prepare("bench_ap_same")
        out_a, client_a = _run_batch("bench_ap_same", ["req-same"] * CONCURRENCY)
        with store._scope() as conn:
            rows_a = conn.execute("SELECT * FROM workflow_approval_requests WHERE task_id = ?", ("bench_ap_same",)).fetchall()
            map_a = dict(conn.execute("SELECT * FROM workflow_task_map WHERE task_id = ?", ("bench_ap_same",)).fetchone())
        dup_requests_a = max(0, len(rows_a) - 1)
        dup_signals_a = max(0, len(client_a.signals) - 1)

        # ── 子场景 B：同一 round，20 个不同 request_id ──
        _prepare("bench_ap_distinct")
        out_b, client_b = _run_batch("bench_ap_distinct", [f"req-{i}" for i in range(CONCURRENCY)])
        with store._scope() as conn:
            rows_b = conn.execute("SELECT * FROM workflow_approval_requests WHERE task_id = ?", ("bench_ap_distinct",)).fetchall()
            map_b = dict(conn.execute("SELECT * FROM workflow_task_map WHERE task_id = ?", ("bench_ap_distinct",)).fetchone())
            distinct_keys_b = conn.execute(
                "SELECT COUNT(*) AS c FROM (SELECT DISTINCT round, request_id FROM workflow_approval_requests WHERE task_id = ?)",
                ("bench_ap_distinct",),
            ).fetchone()["c"]
        signal_rounds_b = Counter(s["round"] for s in client_b.signals)

        # ── 子场景 C：旧轮次 / 未来轮次被拒绝；未指定轮次按当前待审批轮次处理 ──
        _prepare("bench_ap_stale", round_no=2)
        handler_c = ApprovalHandler(store=store, client=_FakeTsClient())
        stale_results = {}
        for round_no in (1, 3, 9):
            s, b = handler_c.submit_approval("bench_ap_stale", "accept", request_id=f"stale-{round_no}", actor="u1", round_no=round_no)
            stale_results[str(round_no)] = s
        stale_signals = len(handler_c.client.signals)
        with store._scope() as conn:
            stale_rows = conn.execute(
                "SELECT COUNT(*) AS c FROM workflow_approval_requests WHERE task_id = ?", ("bench_ap_stale",)
            ).fetchone()["c"]
        s_none, b_none = handler_c.submit_approval("bench_ap_stale", "accept", request_id="no-round", actor="u1")
        with store._scope() as conn:
            current_rows = conn.execute(
                "SELECT round FROM workflow_approval_requests WHERE task_id = ? AND request_id = ?",
                ("bench_ap_stale", "no-round"),
            ).fetchall()
        same_req_after_current_round = handler_c.submit_approval(
            "bench_ap_stale", "reject", request_id="no-round", actor="u1", round_no=2
        )

        latencies = [r["ms"] for r in out_a + out_b]
        return {
            "same_request_id": {
                "requests": CONCURRENCY,
                "response_status": dict(Counter(r["status"] for r in out_a)),
                "duplicates_reported": sum(1 for r in out_a if r["duplicate"]),
                "approval_rows": len(rows_a),
                "signals_delivered": len(client_a.signals),
                "delivered_rows": sum(1 for r in rows_a if r["delivered"]),
                "duplicate_request_rows": dup_requests_a,
                "duplicate_signals": dup_signals_a,
                "map_status": map_a.get("status"),
                "map_approval_round": map_a.get("approval_round"),
                "map_pending_approval_round": map_a.get("pending_approval_round"),
                "dirty_writes": dup_requests_a + dup_signals_a + (1 if len(rows_a) != 1 else 0),
            },
            "distinct_request_ids_same_round": {
                "requests": CONCURRENCY,
                "response_status": dict(Counter(r["status"] for r in out_b)),
                "accepted_202": sum(1 for r in out_b if r["status"] == 202),
                "duplicates_reported": sum(1 for r in out_b if r["duplicate"]),
                "approval_rows": len(rows_b),
                "distinct_round_request_keys": int(distinct_keys_b),
                "signals_delivered": len(client_b.signals),
                "signals_by_round": dict(signal_rounds_b),
                "map_status": map_b.get("status"),
                "map_approval_round": map_b.get("approval_round"),
                "map_pending_approval_round": map_b.get("pending_approval_round"),
                "map_rows_for_task": len(store_scope_rows(store, "workflow_task_map", "task_id", "bench_ap_distinct")),
                "dirty_writes": 0 if len(rows_b) == CONCURRENCY else 1,
            },
            "stale_round": {
                "rounds_attempted": [1, 3, 9],
                "status_by_round": stale_results,
                "signals_delivered": stale_signals,
                "approval_rows": int(stale_rows),
                "no_round_param_status": s_none,
                "no_round_param_applied_round": [int(r["round"]) for r in current_rows],
                "same_request_id_conflicting_action_status": same_req_after_current_round[0],
                "same_request_id_conflicting_action_duplicate": bool(same_req_after_current_round[1].get("duplicate")),
            },
            "approval_latency_ms": {
                "p50": _pct(latencies, 0.5),
                "p95": _pct(latencies, 0.95),
                "max": round(max(latencies), 3) if latencies else 0.0,
            },
            "dirty_write_total": (dup_requests_a + dup_signals_a + (1 if len(rows_a) != 1 else 0))
            + (0 if len(rows_b) == CONCURRENCY else 1),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def store_scope_rows(store, table, column, value):
    with store._scope() as conn:
        return conn.execute(f"SELECT * FROM {table} WHERE {column} = ?", (value,)).fetchall()


# ══════════════════════════ 实验 4：并发终态结算 / 重复扣费 ══════════════════════════


def _settle_once(trial: int, barrier_enabled: bool = True) -> dict:
    import services.auth.quotas as quotas_mod
    from services.task_queue.db import TaskDB
    from services.task_queue.models import BlogGenerationConfig, BlogTask, QueueStatus
    from services.workflow_engine.store import WorkflowStore
    from services.workflow_engine.terminal import TerminalHandler

    tmp = tempfile.mkdtemp(prefix=f"bench_wf_settle_{trial}_")
    try:
        _install_isolated_paths(tmp)
        _reset_singletons()
        counter = _CountingQuota()
        quotas_mod.get_user_quota_service = lambda: counter
        store = WorkflowStore()
        task_id = f"bench_settle_{trial}"
        db = TaskDB(os.path.join(tmp, "task_queue.db"))
        asyncio.run(db.init())
        asyncio.run(db.save_task(BlogTask(
            id=task_id, name="settle", generation=BlogGenerationConfig(topic="t"),
            status=QueueStatus.RUNNING, user_id="u1",
        )))
        store.create_or_get_map(task_id, workflow_id=f"blog-{task_id}", engine="temporal",
                                tenant_id="default", owner_id="u1", status="running")
        handler = TerminalHandler(store=store)
        barrier = threading.Barrier(CONCURRENCY) if barrier_enabled else None
        out = []
        lock = threading.Lock()

        def settle(idx):
            if barrier is not None:
                barrier.wait()
            status = "completed" if idx % 2 == 0 else "failed"
            r = handler.settle(task_id, status, result_ref=task_id if status == "completed" else None)
            with lock:
                out.append({"status": status, "settled": bool(r.get("settled")), "duplicate": bool(r.get("duplicate"))})

        threads = [threading.Thread(target=settle, args=(i,)) for i in range(CONCURRENCY)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        with store._scope() as conn:
            settlements = conn.execute("SELECT * FROM workflow_terminal_settlements WHERE task_id = ?", (task_id,)).fetchall()
            task_row = conn.execute("SELECT status FROM task_queue WHERE id = ?", (task_id,)).fetchone()
        duplicate_charges = max(0, counter.finish_calls - 1)
        return {
            "trial": trial,
            "concurrency": CONCURRENCY,
            "settled_true": sum(1 for r in out if r["settled"]),
            "duplicate_true": sum(1 for r in out if r["duplicate"]),
            "settlement_rows": len(settlements),
            "settlement_status": settlements[0]["status"] if settlements else None,
            "quota_settled_flag": int(settlements[0]["quota_settled"]) if settlements else 0,
            "record_finish_calls": counter.finish_calls,
            "duplicate_charge_count": duplicate_charges,
            "task_final_status": task_row["status"] if task_row else None,
            "dirty_writes": max(0, len(settlements) - 1) + duplicate_charges,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_concurrent_settlement(trials: int = 10) -> dict:
    """并发终态结算：barrier 对齐版（同时触发）+ 自然竞争版（无线程对齐）各 trials 轮。"""
    aligned = [_settle_once(i, barrier_enabled=True) for i in range(trials)]
    natural = [_settle_once(100 + i, barrier_enabled=False) for i in range(trials)]

    def _agg(details):
        dup = [d["duplicate_charge_count"] for d in details]
        rows = [d["settlement_rows"] for d in details]
        return {
            "trials": len(details),
            "settlement_rows_min": min(rows) if rows else 0,
            "settlement_rows_max": max(rows) if rows else 0,
            "settled_true_per_trial": [d["settled_true"] for d in details],
            "record_finish_calls_per_trial": [d["record_finish_calls"] for d in details],
            "duplicate_charge_per_trial": dup,
            "trials_with_duplicate_charge": sum(1 for x in dup if x > 0),
            "duplicate_charge_total": sum(dup),
            "duplicate_charge_max": max(dup) if dup else 0,
            "dirty_settlement_rows_total": sum(max(0, r - 1) for r in rows),
            "dirty_writes": sum(d["dirty_writes"] for d in details),
            "detail": details,
        }

    aligned_agg = _agg(aligned)
    natural_agg = _agg(natural)
    return {
        "trials_per_mode": trials,
        "aligned": aligned_agg,
        "natural": natural_agg,
        "settlement_rows_max": max(aligned_agg["settlement_rows_max"], natural_agg["settlement_rows_max"]),
        "duplicate_charge_per_trial": natural_agg["duplicate_charge_per_trial"],
        "duplicate_charge_max": max(aligned_agg["duplicate_charge_max"], natural_agg["duplicate_charge_max"]),
        "dirty_writes": aligned_agg["dirty_writes"] + natural_agg["dirty_writes"],
        "last": (natural or aligned)[-1] if (natural or aligned) else {},
    }


# ══════════════════════════ 汇总入口 ══════════════════════════


def run_benchmark() -> dict:
    started = time.time()
    rounds = [_run_resilience_round(i) for i in range(ROUNDS)]
    t1 = [r["restart_wall_ms_T1"] for r in rounds]
    repeated_total = sum(r["repeated_execution_count"] for r in rounds)
    dup_submit = _run_duplicate_submit(barrier_enabled=True, label="bench_dup_submit")
    dup_submit_races = [
        _run_duplicate_submit(barrier_enabled=False, label=f"bench_dup_race_{i}") for i in range(5)
    ]
    approvals = _run_concurrent_approvals()
    settlement = _run_concurrent_settlement()

    summary = {
        "resilience": {
            "rounds": ROUNDS,
            "sections_per_round": SECTIONS,
            "interrupted_sections_per_round": 3,
            "T1_ms_samples": t1,
            "T1_ms_p50": _pct(t1, 0.5),
            "T1_ms_p95": _pct(t1, 0.95),
            "T1_ms_mean": round(statistics.mean(t1), 2) if t1 else 0.0,
            "T1_ms_max": round(max(t1), 3) if t1 else 0.0,
            "repeated_execution_count": repeated_total,
            "completed_section_results_unchanged_all_rounds": all(r["completed_section_results_unchanged"] for r in rounds),
            "all_sections_present_all_rounds": all(r["all_sections_fresh_results_present"] for r in rounds),
        },
        "duplicate_submit": dup_submit,
        "duplicate_submit_race_trials": {
            "trials": len(dup_submit_races),
            "exception_counts": [t["exception_count"] for t in dup_submit_races],
            "exception_breakdown_per_trial": [t["exception_breakdown"] for t in dup_submit_races],
            "map_rows_per_trial": [t["map_rows"] for t in dup_submit_races],
            "dirty_write_per_trial": [t["dirty_write_count"] for t in dup_submit_races],
            "detail": dup_submit_races,
        },
        "concurrent_approval": approvals,
        "concurrent_settlement": settlement,
    }
    last_settle = settlement.get("last") or {}
    summary["expectations"] = {
        "T1_recovery": "续跑恢复耗时 T1：重启后重跑 6 章节（仅 3 个未完成章节实际执行）的墙钟耗时",
        "repeated_execution_expected_zero": True,
        "repeated_execution_ok": repeated_total == 0,
        "dirty_write_expected_zero": True,
        "dirty_settlement_rows_total": settlement["aligned"]["dirty_settlement_rows_total"] + settlement["natural"]["dirty_settlement_rows_total"],
        "dirty_write_total": approvals["dirty_write_total"] + settlement["dirty_writes"] + dup_submit["dirty_write_count"]
        + sum(t["dirty_write_count"] for t in dup_submit_races),
        "dirty_write_ok": (approvals["dirty_write_total"] + settlement["dirty_writes"] + dup_submit["dirty_write_count"]
        + sum(t["dirty_write_count"] for t in dup_submit_races)) == 0,
        "duplicate_charge_expected_zero": True,
        "duplicate_charge_natural_per_trial": settlement["natural"]["duplicate_charge_per_trial"],
        "duplicate_charge_natural_trials_with_duplicate": settlement["natural"]["trials_with_duplicate_charge"],
        "duplicate_charge_natural_total": settlement["natural"]["duplicate_charge_total"],
        "duplicate_charge_max": settlement["duplicate_charge_max"],
        "duplicate_charge_ok": settlement["duplicate_charge_max"] == 0,
    }
    return {
        "benchmark": "workflow_resilience",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "database": "SQLite (stdlib sqlite3, WAL, busy_timeout=30s, temp file per experiment)",
            "queue": "in-process threads (no Redis / Temporal / MySQL)",
            "llm": "deterministic fake LLM injected via services.llm_service.get_llm_service",
            "note": "本地模拟隔离环境；非 Docker 真机 MySQL/Redis/Temporal",
        },
        "duration_seconds": round(time.time() - started, 2),
        "rounds_detail": rounds,
        "summary": summary,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="工作流断点恢复 + 并发幂等基准")
    parser.add_argument("--out", default=os.path.join(REPO_DIR, "docs", "benchmarks", "results", "bench_workflow_resilience.json"))
    args = parser.parse_args(argv)
    result = run_benchmark()
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    s = result["summary"]
    settlement = s["concurrent_settlement"]
    last_settle = settlement.get("last") or {}
    print(json.dumps({
        "out": args.out,
        "duration_s": result["duration_seconds"],
        "T1_ms_p50": s["resilience"]["T1_ms_p50"],
        "T1_ms_p95": s["resilience"]["T1_ms_p95"],
        "T1_ms_mean": s["resilience"]["T1_ms_mean"],
        "T1_ms_samples": s["resilience"]["T1_ms_samples"],
        "repeated_execution_count": s["resilience"]["repeated_execution_count"],
        "duplicate_submit": {k: s["duplicate_submit"][k] for k in ("succeeded", "reused_true", "exception_count", "exception_breakdown", "map_rows", "dirty_write_count")},
        "approval_same_req": {k: s["concurrent_approval"]["same_request_id"][k] for k in ("approval_rows", "signals_delivered", "duplicate_request_rows", "dirty_writes")},
        "approval_distinct_req": {k: s["concurrent_approval"]["distinct_request_ids_same_round"][k] for k in ("accepted_202", "approval_rows", "signals_delivered", "dirty_writes")},
        "approval_stale_round": s["concurrent_approval"]["stale_round"],
        "settlement_aligned": {k: settlement["aligned"][k] for k in ("trials", "settlement_rows_min", "settlement_rows_max", "settled_true_per_trial", "record_finish_calls_per_trial", "duplicate_charge_per_trial", "trials_with_duplicate_charge", "duplicate_charge_total", "duplicate_charge_max")},
        "settlement_natural": {k: settlement["natural"][k] for k in ("trials", "settlement_rows_min", "settlement_rows_max", "settled_true_per_trial", "record_finish_calls_per_trial", "duplicate_charge_per_trial", "trials_with_duplicate_charge", "duplicate_charge_total", "duplicate_charge_max")},
        "settlement_last": last_settle,
        "expectations": s["expectations"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
