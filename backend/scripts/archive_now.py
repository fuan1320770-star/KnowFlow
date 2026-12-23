"""
手动触发会话归档（阶段 E，§2.10）。

默认 dry-run 只统计候选；`--apply` 才真正导出并置空大字段（并写 archive_runs 审计）。
可选 `--now 2026-01-01T00:00:00` 用于测试时间窗；`--no-cleanup` 跳过长尾表清理。

用法：
    python scripts/archive_now.py
    python scripts/archive_now.py --apply
    python scripts/archive_now.py --apply --now 2026-06-01T00:00:00 --no-cleanup
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="会话归档（热→温→冷）")
    parser.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    parser.add_argument("--now", default=None, help="覆盖当前时间（ISO 格式，测试用）")
    parser.add_argument("--no-cleanup", action="store_true", help="跳过 tool_calls/execution_history/task_queue/outputs 清理")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 结果")
    args = parser.parse_args(argv)

    from services.archive import ArchiveService, ArchiveSettings

    now = datetime.fromisoformat(args.now) if args.now else datetime.now()
    service = ArchiveService(settings=ArchiveSettings.from_env())
    result = service.run(dry_run=not args.apply, now=now, enable_cleanup=not args.no_cleanup)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        hist = result["history"]
        mode = "apply" if args.apply else "dry-run"
        print(f"[{mode}] run_id={result['run_id']} now={result['now']}")
        print(
            f"  历史记录: warm候选={hist['warm_candidates']} cold候选={hist['cold_candidates']} "
            f"已导出={hist['exported']} 温={hist['archived_warm']} 冷={hist['archived_cold']} "
            f"跳过={hist['skipped']} 错误={hist['errors']}"
        )
        print(f"  大字段字节: {hist['bytes_before']} → {hist['bytes_after']}")
        for table, info in (result.get("cleanup") or {}).items():
            print(f"  清理 {table}: {info}")
        print(f"  文档 embedding: {result.get('documents')}")
        print(f"  outputs: {result.get('outputs')}")
        if result.get("errors"):
            print("  错误:", "; ".join(result["errors"][:5]))
        if not args.apply:
            print("dry-run：加 --apply 才会真正导出并置空大字段")
    return 0 if not result.get("errors") else 1


if __name__ == "__main__":
    sys.exit(main())
