"""
离线补抽历史完成的文章 → 记忆事实（阶段 G，§2.8.3 冷启动）。

从 `history_records` 取最近 N 条没有抽取记录的任务，构造 task_info 调用 MemoryExtractor。
默认 dry-run 只列候选；`--apply` 才真正写库（并写 memory_extract_runs 审计）。

用法：
    python scripts/extract_memory_backfill.py --user-id default --limit 50
    python scripts/extract_memory_backfill.py --user-id default --limit 50 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def _discover_history(limit: int):
    from services.database_service import get_db_service

    db = get_db_service()
    with db.get_connection() as conn:
        try:
            rows = conn.execute(
                "SELECT id, topic, article_type, target_length, outline, review_score, created_at "
                "FROM history_records ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        except Exception:
            return []
    out = []
    for row in rows:
        d = dict(row)
        outline = {}
        try:
            outline = json.loads(d.get("outline") or "{}") if d.get("outline") else {}
        except (TypeError, ValueError):
            outline = {}
        out.append({
            "task_id": d.get("id"),
            "topic": d.get("topic", ""),
            "article_type": d.get("article_type", "tutorial"),
            "target_length": d.get("target_length", "medium"),
            "outline": outline,
            "review_score": d.get("review_score", 0),
        })
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线补抽历史任务记忆")
    parser.add_argument("--user-id", default="default")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    args = parser.parse_args(argv)

    from services.memory import MemoryExtractor, MemoryRepository, MemorySettings

    settings = MemorySettings.from_env()
    repo = MemoryRepository(settings=settings)
    repo.ensure_schema()
    items = _discover_history(args.limit)
    print(f"发现历史记录 {len(items)} 条 (user={args.user_id})")
    if not args.apply:
        for it in items[:20]:
            print(f"[dry-run] {it['task_id']}: {it['topic']} ({it['article_type']}/{it['target_length']})")
        print("[dry-run] 加 --apply 才会调用 LLM 抽取并写库")
        return 0

    extractor = MemoryExtractor(repo, settings=settings)
    total = {"candidates": 0, "accepted": 0, "merged": 0, "rejected": 0, "errors": 0}
    for it in items:
        existing = repo.list_extract_runs(task_id=it["task_id"], limit=1)
        if existing:
            continue
        result = extractor.extract_from_task(it["task_id"], args.user_id, it)
        total["candidates"] += result.candidates
        total["accepted"] += result.accepted
        total["merged"] += result.merged
        total["rejected"] += result.rejected
        if result.error:
            total["errors"] += 1
        print(
            f"  {it['task_id']}: candidates={result.candidates} accepted={result.accepted} "
            f"merged={result.merged} rejected={result.rejected}"
            + (f" error={result.error}" if result.error else "")
        )
    print(f"完成: {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
