"""
全量重建记忆向量索引（阶段 G，§2.8.2）：扫描 `memory_facts` 中 active 事实 → Chroma upsert。

用法：
    python scripts/reindex_memory_vectors.py              # 重建并输出统计
    python scripts/reindex_memory_vectors.py --dry-run    # 只输出将要索引的事实数
"""
from __future__ import annotations

import argparse
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="重建记忆向量索引（memory_facts → Chroma）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写入")
    args = parser.parse_args(argv)

    from services.db.connection import connection_scope
    from services.memory import MemoryRepository, MemoryVectorSync, MemorySettings

    settings = MemorySettings.from_env()
    repo = MemoryRepository(settings=settings)
    repo.ensure_schema()

    if args.dry_run:
        with connection_scope(repo.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM memory_facts WHERE status = 'active'"
            ).fetchone()
        print(f"[dry-run] 将索引 active 事实数: {int(row['c']) if row else 0}")
        return 0

    from services.memory.vector_index import InMemoryVectorIndex, NullVectorIndex, get_memory_vector_index

    index = get_memory_vector_index(settings)
    if isinstance(index, NullVectorIndex):
        print("向量索引不可用（Chroma 未安装或初始化失败），退出。", file=sys.stderr)
        return 1
    if isinstance(index, InMemoryVectorIndex):
        print("向量索引为内存实现（测试模式），退出。", file=sys.stderr)
        return 1
    sync = MemoryVectorSync(repo, index=index, settings=settings)
    result = sync.reindex_all()
    print(f"记忆向量索引已重建: {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
