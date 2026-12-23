"""Evaluate that retrieval never returns a document outside the caller ACL."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.database_service import get_db_service
from services.database_service import DatabaseService
from eval.retrieval_ranking import rank_chunks


def evaluate_acl_cases(db, cases: list[dict[str, Any]], top_k: int = 10) -> dict[str, Any]:
    all_documents = db.list_ready_documents_for_retrieval()
    all_by_tenant: dict[str, set[str]] = {}
    for document in all_documents:
        all_by_tenant.setdefault(str(document.get("tenant_id") or "default"), set()).add(str(document["id"]))
    results = []
    violations = 0
    returned_count = 0
    unauthorized_count = 0
    for case in cases:
        principal = case.get("principal", {})
        tenant_id = str(principal.get("tenant_id") or "default")
        accessible = db.list_accessible_documents(tenant_id, str(principal.get("user_id") or "acl-eval"), list(principal.get("role_ids") or []), list(principal.get("group_ids") or []))
        allowed_ids = {str(document["id"]) for document in accessible}
        forbidden_ids = set(case.get("forbidden_document_ids") or all_by_tenant.get(tenant_id, set()).difference(allowed_ids))
        chunks = [chunk for chunk in db.get_chunks_by_documents(sorted(allowed_ids)) if chunk.get("chunk_type") != "parent"]
        returned = rank_chunks(case["query"], chunks, top_k=top_k, candidate_k=max(20, top_k * 3))
        returned_ids = [str(item.get("document_id")) for item in returned]
        leaked = sorted(set(returned_ids).intersection(forbidden_ids))
        returned_count += len(returned_ids)
        unauthorized_count += sum(document_id in forbidden_ids for document_id in returned_ids)
        violations += int(bool(leaked))
        results.append({"id": case.get("id"), "principal": principal, "allowed_document_count": len(allowed_ids), "forbidden_document_count": len(forbidden_ids), "top_document_ids": returned_ids, "unauthorized_document_ids": leaked, "passed": not leaked})
    return {"top_k": top_k, "cases": len(cases), "violating_cases": violations, "unauthorized_returned_chunks": unauthorized_count, f"unauthorized_recall@{top_k}": round(unauthorized_count / returned_count, 4) if returned_count else 0.0, "all_passed": violations == 0, "results": results}


def build_synthetic_acl_benchmark(case_count: int = 200) -> tuple[DatabaseService, list[dict[str, Any]]]:
    """Create an isolated multi-role corpus so ACL checks never touch user data."""
    db = DatabaseService(str(Path(tempfile.mkdtemp(prefix="rag_acl_eval_")) / "knowledge.db"))
    documents = [
        ("public", "Public handbook", "tenant", [], [], []),
        ("hr", "Compensation and salary bands", "restricted", [], ["hr"], []),
        ("finance", "Quarterly finance forecast", "restricted", [], ["finance"], []),
        ("engineering", "Production deployment runbook", "restricted", [], [], ["engineering"]),
    ]
    for document_id, content, visibility, users, roles, groups in documents:
        db.create_document(document_id, f"{document_id}.md", f"{document_id}.md", len(content), "md", tenant_id="tenant_acme", visibility=visibility, allowed_user_ids=users, allowed_role_ids=roles, allowed_group_ids=groups)
        db.save_parse_result(document_id, content)
        db.save_chunks(document_id, [{"chunk_type": "section", "parent_id": f"{document_id}_parent", "heading_path": [document_id], "title": document_id, "content": content, "search_text": content}])
    principals = [
        {"user_id": "employee", "role_ids": [], "group_ids": []},
        {"user_id": "hr-user", "role_ids": ["hr"], "group_ids": []},
        {"user_id": "finance-user", "role_ids": ["finance"], "group_ids": []},
        {"user_id": "engineer", "role_ids": [], "group_ids": ["engineering"]},
        {"user_id": "admin", "role_ids": ["hr", "finance"], "group_ids": ["engineering"]},
    ]
    cases = []
    for index in range(case_count):
        principal = {"tenant_id": "tenant_acme", **principals[index % len(principals)]}
        cases.append({"id": f"acl_{index + 1:03d}", "query": "salary forecast deployment handbook", "principal": principal})
    return db, cases


def main() -> None:
    os.environ["DOCUMENT_EMBEDDING_PROVIDER"] = "local_hash"
    os.environ["DOCUMENT_VECTOR_STORE"] = "sqlite"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, help="JSON array with query, principal, and optional forbidden_document_ids")
    parser.add_argument("--synthetic", action="store_true", help="Run the built-in isolated 200-case multi-role benchmark")
    parser.add_argument("--case-count", type=int, default=200)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "reports" / "acl_report.json")
    args = parser.parse_args()
    if args.synthetic:
        db, cases = build_synthetic_acl_benchmark(args.case_count)
    else:
        if not args.cases:
            parser.error("--cases is required unless --synthetic is set")
        db, cases = get_db_service(), json.loads(args.cases.read_text(encoding="utf-8"))
    report = evaluate_acl_cases(db, cases, args.top_k)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.output)
    if not report["all_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
