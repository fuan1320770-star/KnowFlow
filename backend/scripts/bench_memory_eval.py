"""基准 2：长短期记忆召回与缓存（可复现，全部数字来自本次实测）。

数据规模：
- 50 名模拟用户（bench_u00..bench_u49），每人 12 条初始记忆事实（写作偏好 / 风格 / 主题 / 团队规范干扰项 /
  历史过时事实 / 全局写作偏好），再注入 6 条更新候选（冲突覆盖×2 + 新事实×2 + 精确重复×2），
  处理后每用户 active=14 条 → 合计 700 条 active 事实（含 superseded 共 800 条事实行）。
- 100 条测试查询（50 用户 × 2 条，轮换 5 类：讲解方式 / 语气 / 篇幅 / 主题专注方向 / 全局写作偏好）。

指标：
- M1 Memory Recall@5：目标事实（冲突覆盖后新事实 / 合并后新事实）是否出现在 recall(user, query, top_k=5) 结果中；
  同时统计过时事实（superseded / 历史过时）混入 top-5 的次数。
- 事实去重合并率：更新批次 300 条候选里，精确重复（content_hash 去重）与同 subject 语义合并（旧事实 superseded）占比。
- Redis 热缓存命中延迟 P95：MemoryRecall 的 recall 缓存（key `vb:mem:vec:<sha1[:24]>`，TTL 60s）命中路径耗时；
  Redis 用 fakeredis 2.42.0 的 TcpFakeServer 在 127.0.0.1 回环 TCP 上模拟（非真实 Redis 服务），
  向量索引用 InMemoryVectorIndex + 本地哈希 embedding（chromadb 未安装）。

底座：SQLite 临时库 + 进程内线程；不依赖 MySQL / Chroma / 真实 Redis / LLM。

用法：
    backend/.venv/Scripts/python.exe backend/scripts/bench_memory_eval.py --out docs/benchmarks/results/bench_memory_eval.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(BACKEND_DIR)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

TOPIC_BASES = [
    "Kubernetes 调度", "Redis 缓存", "分布式事务", "消息队列", "数据库索引", "微服务网关",
    "容器网络", "可观测性", "MySQL 调优", "Kafka 流处理", "服务网格", "CI/CD 流水线",
    "对象存储", "向量检索", "权限系统", "工作流引擎", "日志采集", "前端状态管理",
    "Python 异步编程", "Go 并发模型",
]
TOPIC_SUFFIXES = ["", "（进阶）", "（实战）"]

GLOBAL_FACTS = [
    ("模板偏好", "用户偏好“背景-原理-示例-总结”四段式结构", "preference", 0.88),
    ("标题排版", "用户要求文章标题层级使用三级标题，正文段落不超过4行", "style", 0.82),
    ("引用规范", "用户要求引用文献时保留原文标题与链接", "preference", 0.80),
    ("代码语言", "用户要求示例代码统一使用 Python 3.11", "preference", 0.85),
    ("表达禁忌", "用户避免使用“显而易见”“众所周知”这类口头禅", "style", 0.78),
    ("配图节奏", "用户要求每2个章节配一张架构示意图", "preference", 0.80),
]
GLOBAL_QUERIES = [
    ("用户的文章结构偏好是什么？", 0),
    ("用户对标题层级和段落长度有什么要求？", 1),
    ("用户对引用文献的方式有什么要求？", 2),
    ("用户要求示例代码使用什么编程语言？", 3),
    ("用户不喜欢哪些口头禅？", 4),
    ("用户对文章配图数量有什么要求？", 5),
]

QUERY_TEMPLATES: Dict[str, List[str]] = {
    "explain": [
        "写{t}相关文章时，用户喜欢什么样的讲解方式？",
        "{t}文章要怎么讲才合他意？",
        "用户在{t}上的讲解习惯是什么？",
    ],
    "tone": [
        "{t}文章的语气偏好是什么？",
        "写{t}时用户喜欢什么口吻？",
        "{t}文章的语言风格有什么要求？",
    ],
    "length": [
        "用户通常偏好多长的{t}文章？",
        "{t}稿件一般写多少字？",
        "用户对{t}文章的篇幅有什么要求？",
    ],
    "focus": [
        "用户近期主要关注{t}的哪些方向？",
        "用户最近在钻研{t}哪方面？",
        "{t}目前是用户关注的重点吗，侧重什么？",
    ],
}


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 4)


def _initial_candidates(topic: str) -> List[Dict[str, Any]]:
    cands = [
        {"subject": "讲解方式", "content": f"用户偏好用可运行代码示例讲解{topic}原理", "category": "preference", "confidence": 0.92},
        {"subject": "语气", "content": f"用户偏好{topic}文章使用正式严谨的书面语", "category": "style", "confidence": 0.90},
        {"subject": "篇幅", "content": f"用户偏好约2000字的{topic}文章，语言简洁明快", "category": "preference", "confidence": 0.86},
        {"subject": "主题方向", "content": f"用户常写{topic}入门教程，关注基础概念", "category": "topic", "confidence": 0.84},
        {"subject": "团队规范", "content": f"用户所在团队要求统一使用可运行代码示例讲解{topic}原理", "category": "behavior", "confidence": 0.80},
        {"subject": "历史阶段", "content": f"用户早期只关注{topic}的基础语法，不涉及生产实践", "category": "behavior", "confidence": 0.75},
    ]
    for subject, content, category, confidence in GLOBAL_FACTS:
        cands.append({"subject": subject, "content": content, "category": category, "confidence": confidence})
    return cands


def _update_candidates(topic: str) -> List[Dict[str, Any]]:
    """更新批次：冲突覆盖（相似度高→合并，旧事实 superseded）+ 新事实 + 精确重复。"""
    return [
        {"subject": "篇幅", "content": f"用户偏好约3000字的{topic}文章，语言简洁明快", "category": "preference", "confidence": 0.93},
        {"subject": "语气", "content": f"用户偏好{topic}文章使用正式严谨的书面语风格", "category": "style", "confidence": 0.91},
        {"subject": "主题方向", "content": f"用户目前专注{topic}的生产环境实践与性能优化", "category": "topic", "confidence": 0.90},
        {"subject": "篇幅", "content": f"用户偏好约3000字的{topic}文章，语言简洁明快", "category": "preference", "confidence": 0.93},
        {"subject": "讲解方式", "content": f"用户偏好用可运行代码示例讲解{topic}原理", "category": "preference", "confidence": 0.92},
        {"subject": "新兴趣", "content": f"用户最近开始学习{topic}的可观测性监控方案", "category": "topic", "confidence": 0.78},
    ]


def run_benchmark(users: int = 50, queries_total: int = 100, cache_samples_per_query: int = 20) -> dict:
    started = time.time()
    try:
        import fakeredis
        from fakeredis import TcpFakeServer
        from services.memory import (
            InMemoryVectorIndex,
            MemoryExtractor,
            MemoryRecall,
            MemoryRepository,
            MemorySettings,
            MemoryVectorSync,
        )
    except Exception as exc:  # pragma: no cover
        return {"benchmark": "memory_eval", "error": f"missing dependency: {exc}"}

    rng = random.Random(42)
    all_topics = [base + suffix for base in TOPIC_BASES for suffix in TOPIC_SUFFIXES]  # 60
    rng.shuffle(all_topics)
    user_ids = [f"bench_u{i:02d}" for i in range(users)]
    topic_of = {uid: all_topics[i % len(all_topics)] for i, uid in enumerate(user_ids)}

    tmp = tempfile.mkdtemp(prefix="bench_memory_")
    server = None
    try:
        settings = MemorySettings(
            enabled=True, cache_enabled=True, recall_top_k=5, vector_top_k=20, keyword_top_k=20,
            vector_min_similarity=0.15, merge_similarity=0.92, candidate_min_confidence=0.5, min_confidence=0.7,
            recall_cache_ttl_seconds=60,
        )
        repo = MemoryRepository(db_path=os.path.join(tmp, "memory.db"), settings=settings)
        repo.ensure_schema()
        index = InMemoryVectorIndex()
        sync = MemoryVectorSync(repo, index=index, settings=settings)
        extractor = MemoryExtractor(repo, settings=settings)

        # 模拟 Redis：fakeredis TcpFakeServer 在回环 TCP 上监听，使用真实 redis-py 客户端
        server = TcpFakeServer(("127.0.0.1", 0))
        server.daemon_threads = True
        host, port = server.server_address[:2]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        import redis as redis_lib

        redis_client = redis_lib.Redis(host=host, port=port, decode_responses=True)

        targets: Dict[str, Dict[str, str]] = {}
        initial_stats = {"candidates": 0, "accepted": 0, "merged": 0, "rejected": 0}
        update_stats = {"candidates": 0, "accepted": 0, "merged": 0, "rejected": 0}
        for uid in user_ids:
            topic = topic_of[uid]
            r1 = extractor.apply_candidates(uid, _initial_candidates(topic), source_task_id=f"init_{uid}")
            initial_stats["candidates"] += len(_initial_candidates(topic))
            for k in ("accepted", "merged", "rejected"):
                initial_stats[k] += r1[k]
            assert r1["accepted"] == 12 and r1["merged"] == 0 and r1["rejected"] == 0, r1
            fact_ids = r1["fact_ids"]
            r2 = extractor.apply_candidates(uid, _update_candidates(topic), source_task_id=f"upd_{uid}")
            update_stats["candidates"] += len(_update_candidates(topic))
            for k in ("accepted", "merged", "rejected"):
                update_stats[k] += r2[k]
            targets[uid] = {
                "explain": fact_ids[0],
                "tone_old": fact_ids[1],
                "length_old": fact_ids[2],
                "topic_old": fact_ids[3],
                "team_distractor": fact_ids[4],
                "stale_history": fact_ids[5],
                "length_new": r2["fact_ids"][0],
                "tone_new": r2["fact_ids"][1],
                "topic_new": r2["fact_ids"][2],
                "global": {str(g): fact_ids[6 + g] for g in range(len(GLOBAL_FACTS))},
            }

        # outbox → 向量索引同步（与 Worker 周期任务同路径）
        sync_rounds = 0
        while True:
            processed = sync.process_once(limit=200)
            if processed <= 0:
                break
            sync_rounds += 1
            if sync_rounds > 100:
                break

        active_total = sum(repo.count_active(uid) for uid in user_ids)
        from services.db.connection import connection_scope

        with connection_scope(repo.db_path) as conn:
            status_rows = conn.execute("SELECT status, COUNT(*) AS c FROM memory_facts GROUP BY status").fetchall()
        fact_status_counts = {str(r["status"]): int(r["c"]) for r in status_rows}
        superseded_total = fact_status_counts.get("superseded", 0)

        # ── 构建查询集（默认 50 用户 × 2 条 = 100 条；5 类轮转：explain/tone/length/focus/global）──
        query_types = ["explain", "tone", "length", "focus", "global"]
        queries: List[Dict[str, Any]] = []
        per_user_types = query_types
        idx = 0
        for ui, uid in enumerate(user_ids):
            topic = topic_of[uid]
            want = max(1, queries_total // max(1, users))
            for offset in range(want):
                t_idx = (ui % 5 + offset * 2) % 5
                qtype = per_user_types[t_idx]
                if qtype == "global":
                    template, gidx = GLOBAL_QUERIES[(ui + offset) % len(GLOBAL_QUERIES)]
                    text, target_id, target_kind = template, targets[uid]["global"][str(gidx)], f"global:{GLOBAL_FACTS[gidx][0]}"
                else:
                    templates = QUERY_TEMPLATES[qtype]
                    text = templates[(ui + offset) % len(templates)].format(t=topic)
                    if qtype == "explain":
                        target_id, target_kind = targets[uid]["explain"], "preference:讲解方式"
                    elif qtype == "tone":
                        target_id, target_kind = targets[uid]["tone_new"], "merged:语气"
                    elif qtype == "length":
                        target_id, target_kind = targets[uid]["length_new"], "conflict_overwrite:篇幅"
                    else:
                        target_id, target_kind = targets[uid]["topic_new"], "new_fact:主题方向"
                queries.append({
                    "index": idx, "user_id": uid, "type": qtype, "text": text,
                    "target_fact_id": target_id, "target_kind": target_kind, "topic": topic,
                })
                idx += 1
        queries = queries[:queries_total]

        vector_query_calls = {"n": 0}
        orig_index_query = index.query

        def _counting_query(*args, **kwargs):
            vector_query_calls["n"] += 1
            return orig_index_query(*args, **kwargs)

        index.query = _counting_query  # type: ignore[method-assign]

        recall = MemoryRecall(repo, vector_index=index, settings=settings, redis_client=redis_client)

        # ── 冷查询（首次，cache miss）：统计 Recall@5 与冷延迟 ──
        hits = 0
        stale_leak_queries = 0
        stale_entries = 0
        results_detail: List[Dict[str, Any]] = []
        cold_latencies: List[float] = []
        per_type = {t: {"queries": 0, "hits": 0} for t in query_types}
        vector_calls_after_cold = 0
        for q in queries:
            t0 = time.perf_counter()
            res = recall.recall(q["user_id"], q["text"], top_k=5)
            cold_latencies.append((time.perf_counter() - t0) * 1000)
            ids = [r["id"] for r in res]
            hit = q["target_fact_id"] in ids
            hits += int(hit)
            per_type[q["type"]]["queries"] += 1
            per_type[q["type"]]["hits"] += int(hit)
            tset = targets[q["user_id"]]
            stale_ids = {tset["tone_old"], tset["length_old"], tset["stale_history"]}
            leaked = [sid for sid in stale_ids if sid in ids]
            if leaked:
                stale_leak_queries += 1
                stale_entries += len(leaked)
            results_detail.append({
                "index": q["index"], "user_id": q["user_id"], "type": q["type"], "query": q["text"],
                "target_kind": q["target_kind"], "hit": bool(hit),
                "rank": (ids.index(q["target_fact_id"]) + 1) if hit else None,
                "returned": len(ids),
            })
        vector_calls_after_cold = vector_query_calls["n"]

        # ── Redis 热缓存命中延迟：重复相同 query（应命中 vb:mem:vec:*，不再查询向量索引） ──
        warm_latencies: List[float] = []
        cache_id_match = 0
        for _round in range(cache_samples_per_query):
            for q in queries:
                t0 = time.perf_counter()
                res = recall.recall(q["user_id"], q["text"], top_k=5)
                warm_latencies.append((time.perf_counter() - t0) * 1000)
                if res and res[0]["id"] == q["target_fact_id"]:
                    cache_id_match += 1
        vector_calls_after_warm = vector_query_calls["n"]
        cache_keys = [k for k in redis_client.scan_iter("vb:mem:vec:*")]
        sample_ttl = redis_client.ttl(cache_keys[0]) if cache_keys else -1

        update_total = update_stats["candidates"]
        dedupe_merge_rate = round((update_stats["merged"] + update_stats["rejected"]) / update_total, 4) if update_total else 0.0
        merge_rate = round(update_stats["merged"] / update_total, 4) if update_total else 0.0
        exact_dedupe_rate = round(update_stats["rejected"] / update_total, 4) if update_total else 0.0

        summary = {
            "dataset": {
                "users": users,
                "topic_pool": len(all_topics),
                "initial_candidates_per_user": 12,
                "update_candidates_per_user": 6,
                "initial_processed": initial_stats,
                "update_processed": update_stats,
                "active_facts_total": active_total,
                "fact_status_counts": fact_status_counts,
                "superseded_facts_total": superseded_total,
                "vector_index_count": index.count(),
                "sync_rounds": sync_rounds,
                "queries": len(queries),
                "query_types": per_type,
                "query_templates": {k: v for k, v in QUERY_TEMPLATES.items()},
                "global_queries": [g[0] for g in GLOBAL_QUERIES],
            },
            "M1_memory_recall_at_5": {
                "hits": hits,
                "queries": len(queries),
                "recall_at_5": round(hits / len(queries), 4) if queries else 0.0,
                "per_type": {
                    t: {**v, "recall_at_5": round(v["hits"] / v["queries"], 4) if v["queries"] else 0.0}
                    for t, v in per_type.items()
                },
                "stale_fact_leak_queries": stale_leak_queries,
                "stale_fact_leak_entries": stale_entries,
            },
            "dedupe_merge": {
                "update_candidates": update_total,
                "merged_into_new_fact": update_stats["merged"],
                "exact_duplicates_rejected": update_stats["rejected"],
                "new_facts_accepted": update_stats["accepted"],
                "merge_rate": merge_rate,
                "exact_dedupe_rate": exact_dedupe_rate,
                "dedupe_merge_rate": dedupe_merge_rate,
                "superseded_old_facts": superseded_total,
            },
            "redis_hot_cache": {
                "backend": "fakeredis 2.42.0 TcpFakeServer over 127.0.0.1 loopback TCP (real redis-py client); NOT a real Redis server",
                "cache_key_prefix": "vb:mem:vec:",
                "cache_keys_after_warmup": len(cache_keys),
                "sample_key_ttl_seconds": int(sample_ttl),
                "cache_ttl_configured_seconds": settings.recall_cache_ttl_seconds,
                "cold_samples": len(cold_latencies),
                "cold_ms": {
                    "p50": _pct(cold_latencies, 0.5),
                    "p95": _pct(cold_latencies, 0.95),
                    "p99": _pct(cold_latencies, 0.99),
                    "mean": round(statistics.mean(cold_latencies), 4) if cold_latencies else 0.0,
                },
                "warm_hit_samples": len(warm_latencies),
                "warm_hit_ms": {
                    "p50": _pct(warm_latencies, 0.5),
                    "p95": _pct(warm_latencies, 0.95),
                    "p99": _pct(warm_latencies, 0.99),
                    "mean": round(statistics.mean(warm_latencies), 4) if warm_latencies else 0.0,
                },
                "warm_top1_matches_target": cache_id_match,
                "vector_queries_cold_phase": vector_calls_after_cold,
                "vector_queries_warm_phase": vector_calls_after_warm - vector_calls_after_cold,
                "cache_hit_verified": vector_calls_after_warm == vector_calls_after_cold,
                "cache_hit_ratio": 1.0 if vector_calls_after_warm == vector_calls_after_cold else 0.0,
            },
        }
        return {
            "benchmark": "memory_eval",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "environment": {
                "platform": sys.platform,
                "python": sys.version.split()[0],
                "database": "SQLite temp file (services.memory.repository.MemoryRepository)",
                "vector_index": "InMemoryVectorIndex + _embed_text local hash embedding (no chromadb)",
                "redis": "fakeredis TcpFakeServer loopback TCP (simulated)",
                "llm": "not used (candidates injected via MemoryExtractor.apply_candidates)",
                "note": "本地模拟隔离环境；非 Docker 真机 MySQL/Redis",
            },
            "settings": {
                "recall_top_k": settings.recall_top_k, "vector_top_k": settings.vector_top_k,
                "keyword_top_k": settings.keyword_top_k, "merge_similarity": settings.merge_similarity,
                "recall_cache_ttl_seconds": settings.recall_cache_ttl_seconds, "cache_enabled": settings.cache_enabled,
            },
            "duration_seconds": round(time.time() - started, 2),
            "summary": summary,
            "queries_detail": results_detail,
        }
    finally:
        try:
            if server is not None:
                server.shutdown()
                server.server_close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="长期记忆召回与缓存基准")
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--queries", type=int, default=100)
    parser.add_argument("--cache-samples-per-query", type=int, default=20)
    parser.add_argument("--out", default=os.path.join(REPO_DIR, "docs", "benchmarks", "results", "bench_memory_eval.json"))
    args = parser.parse_args(argv)
    result = run_benchmark(users=args.users, queries_total=args.queries, cache_samples_per_query=args.cache_samples_per_query)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    s = result.get("summary") or {}
    print(json.dumps({
        "out": args.out,
        "duration_s": result.get("duration_seconds"),
        "error": result.get("error"),
        "dataset": {k: s["dataset"][k] for k in ("users", "active_facts_total", "fact_status_counts", "queries")} if s else None,
        "M1": s.get("M1_memory_recall_at_5"),
        "dedupe_merge": s.get("dedupe_merge"),
        "redis_hot_cache": {k: v for k, v in (s.get("redis_hot_cache") or {}).items() if k != "backend"} if s else None,
    }, ensure_ascii=False, indent=2))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    sys.exit(main())
