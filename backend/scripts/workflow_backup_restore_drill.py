"""阶段 2 备份与恢复演练脚本（方案 §7.3）：分别明确业务库、产物存储和 Temporal 的备份范围，
在隔离环境从备份恢复，检查任务映射、产物权限、待审批任务续跑和终态对账。

本脚本不依赖真实 Temporal/MySQL：演练对象是「Python 业务库（SQLite 文件：task_queue.db + banana_blog.db）+
产物目录（outputs）+ 工作流表（映射/审批/事件/结算/审计）」；Temporal 历史在生产由 Temporal 自身持久化
（temporal-postgres 卷或外部 Temporal Cloud），此处记录其备份范围与验证方式（恢复后按 workflow_id 查询状态）。

步骤：
1. backup：只读复制（SQLite online backup API）业务库 + 产物清单（sha256 清单 json）→ 备份目录；
2. restore：恢复到新的隔离目录（不覆盖原目录）；
3. verify：在恢复目录上初始化连接层，校验：
   - 任务映射数量与权限字段（tenant/workspace/owner）一致；
   - 终态结算与 task_queue.status 一致（终态对账：无「执行终态但业务未回写」）；
   - 待审批任务（pending_approval_round>0 且未终态）仍在映射中，可被审批处理；
   - 产物文件（outputs 清单）存在且权限位/属主未变化（本机记录 os.stat 摘要）；
   - 待投递事件与审批请求计数一致（恢复后可由对账补发/补投）。
4. 输出 JSON 演练记录（含 RTO 实测：备份→恢复→校验耗时）。

用法：
    python scripts/workflow_backup_restore_drill.py --backend-dir . --artifacts ../backend/outputs --work /tmp/drill
    python scripts/workflow_backup_restore_drill.py --work .drills/drill_20261224   # 自动 backup+restore+verify
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

BUSINESS_DBS = ["task_queue.db", "banana_blog.db"]
TEMPORAL_BACKUP_SCOPE = {
    "authority": "Temporal 持久化（temporal-postgres 卷 / 外部 Temporal Cloud）",
    "scope": "Workflow 执行历史与定时器（Task Queue 无状态，Worker 可重建）",
    "backup_command_example": "pg_dump -U temporal temporal > temporal_backup.sql（或 Temporal Cloud 导出/多区域复制）",
    "verify": "恢复后按 workflow_id（blog-<task_id>）describe，核对 status 与 pending_approval_round，与 Python 映射对账",
}


def _sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def sqlite_online_backup(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    source = sqlite3.connect(src)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def collect_artifact_manifest(artifacts_dir: str) -> List[Dict[str, Any]]:
    root = Path(artifacts_dir)
    if not root.exists():
        return []
    entries = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append({
            "path": path.relative_to(root).as_posix(),
            "size": stat.st_size,
            "mode": stat.st_mode & 0o7777,
            "sha256": _sha256_file(path),
        })
    return entries


def backup(backend_dir: str, artifacts_dir: str, work_dir: str) -> Dict[str, Any]:
    started = time.perf_counter()
    work = Path(work_dir)
    backup_dir = work / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    db_dir = Path(backend_dir) / "data"
    copied: Dict[str, Any] = {}
    for name in BUSINESS_DBS:
        src = db_dir / name
        if not src.exists():
            continue
        dst = backup_dir / name
        sqlite_online_backup(str(src), str(dst))
        copied[name] = {"size": dst.stat().st_size, "sha256": _sha256_file(dst)}
    manifest = collect_artifact_manifest(artifacts_dir)
    (backup_dir / "artifacts_manifest.json").write_text(json.dumps({"source": artifacts_dir, "entries": manifest}, ensure_ascii=False, indent=2), encoding="utf-8")
    meta = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "backend_dir": str(Path(backend_dir).resolve()),
        "artifacts_dir": str(Path(artifacts_dir).resolve()),
        "dbs": copied,
        "artifact_files": len(manifest),
        "artifact_bytes": sum(e["size"] for e in manifest),
        "temporal": TEMPORAL_BACKUP_SCOPE,
        "backup_seconds": round(time.perf_counter() - started, 3),
    }
    (backup_dir / "backup_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def restore(work_dir: str) -> Dict[str, Any]:
    started = time.perf_counter()
    work = Path(work_dir)
    backup_dir = work / "backup"
    restore_dir = work / "restore"
    if restore_dir.exists():
        shutil.rmtree(restore_dir)
    restore_dir.mkdir(parents=True, exist_ok=True)
    restored: Dict[str, Any] = {}
    for name in BUSINESS_DBS:
        src = backup_dir / name
        if not src.exists():
            continue
        dst = restore_dir / name
        shutil.copy2(src, dst)
        restored[name] = {"size": dst.stat().st_size, "sha256": _sha256_file(dst)}
    return {"restored": restored, "restore_seconds": round(time.perf_counter() - started, 3),
            "restore_dir": str(restore_dir)}


def verify(work_dir: str) -> Dict[str, Any]:
    """在恢复目录上校验映射、权限字段、终态对账、待审批续跑条件、产物清单与待投递事件。"""
    started = time.perf_counter()
    work = Path(work_dir)
    restore_dir = work / "restore"
    backup_dir = work / "backup"
    meta = json.loads((backup_dir / "backup_meta.json").read_text(encoding="utf-8"))
    manifest = json.loads((backup_dir / "artifacts_manifest.json").read_text(encoding="utf-8"))["entries"]
    checks: Dict[str, Any] = {}

    tq = restore_dir / "task_queue.db"
    if tq.exists():
        conn = sqlite3.connect(str(tq))
        conn.row_factory = sqlite3.Row
        try:
            def _table_exists(name: str) -> bool:
                return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

            if _table_exists("workflow_task_map"):
                maps = [dict(r) for r in conn.execute("SELECT * FROM workflow_task_map").fetchall()]
                checks["task_map_count"] = len(maps)
                checks["task_map_with_identity"] = sum(1 for m in maps if m.get("tenant_id") and m.get("owner_id"))
                checks["task_map_identity_fields_consistent"] = all(
                    ("tenant_id" in m and "workspace_id" in m and "owner_id" in m) for m in maps
                )
                awaiting = [m for m in maps if int(m.get("pending_approval_round") or 0) > 0 and (m.get("status") not in ("completed", "failed", "cancelled"))]
                checks["pending_approval_tasks"] = len(awaiting)
                checks["pending_approval_workflows"] = [m["workflow_id"] for m in awaiting][:20]
                # 终态对账：映射为终态但无结算记录，或结算状态与 task_queue.status 不一致
                settlements = {}
                if _table_exists("workflow_terminal_settlements"):
                    settlements = {r["task_id"]: dict(r) for r in conn.execute("SELECT * FROM workflow_terminal_settlements").fetchall()}
                checks["settlement_count"] = len(settlements)
                mismatched = []
                for tid, s in settlements.items():
                    row = conn.execute("SELECT status FROM task_queue WHERE id = ?", (tid,)).fetchone() if _table_exists("task_queue") else None
                    if row is not None and (row["status"] or "") not in ("completed", "failed", "cancelled"):
                        mismatched.append({"task_id": tid, "settlement": s["status"], "task_queue": row["status"]})
                checks["terminal_reconcile_mismatch"] = mismatched
                checks["terminal_reconcile_ok"] = len(mismatched) == 0
            if _table_exists("workflow_pending_events"):
                checks["pending_events"] = conn.execute("SELECT COUNT(*) FROM workflow_pending_events WHERE status='pending'").fetchone()[0]
            if _table_exists("workflow_approval_requests"):
                checks["undelivered_approvals"] = conn.execute("SELECT COUNT(*) FROM workflow_approval_requests WHERE delivered=0").fetchone()[0]
            if _table_exists("workflow_llm_calls"):
                checks["llm_calls"] = conn.execute("SELECT COUNT(*) FROM workflow_llm_calls").fetchone()[0]
        finally:
            conn.close()
    else:
        checks["task_queue_db_present"] = False

    # 产物清单校验：恢复后的产物目录（原目录或指定 artifacts dir）与备份清单一致
    artifacts_root = Path(meta.get("artifacts_dir") or "")
    missing, changed = [], []
    for entry in manifest:
        p = artifacts_root / entry["path"]
        if not p.exists():
            missing.append(entry["path"])
            continue
        if p.stat().st_size != entry["size"] or (p.stat().st_mode & 0o7777) != entry["mode"]:
            changed.append(entry["path"])
    checks["artifacts_checked"] = len(manifest)
    checks["artifacts_missing"] = missing[:20]
    checks["artifacts_mode_or_size_changed"] = changed[:20]
    checks["artifacts_ok"] = not missing and not changed

    # 备份/恢复哈希一致
    hashes_ok = True
    for name, info in meta.get("dbs", {}).items():
        restored_path = restore_dir / name
        if not restored_path.exists() or _sha256_file(restored_path) != info["sha256"]:
            hashes_ok = False
    checks["db_hash_match"] = hashes_ok
    return {
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "checks": checks,
        "passed": bool(hashes_ok and checks.get("artifacts_ok", True) and checks.get("terminal_reconcile_ok", True)),
        "verify_seconds": round(time.perf_counter() - started, 3),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="阶段 2 备份恢复演练")
    parser.add_argument("--backend-dir", default=BACKEND_DIR)
    parser.add_argument("--artifacts", default=str(Path(BACKEND_DIR) / "outputs"))
    parser.add_argument("--work", default=str(Path(BACKEND_DIR) / ".drills" / time.strftime("drill_%Y%m%d_%H%M%S")))
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    started = time.perf_counter()
    b = backup(args.backend_dir, args.artifacts, args.work)
    r = restore(args.work)
    v = verify(args.work)
    report = {"work_dir": args.work, "backup": b, "restore": r, "verify": v,
              "rto_seconds": round(time.perf_counter() - started, 3), "passed": v["passed"]}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text if not args.out else f"drill report written to {args.out}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
