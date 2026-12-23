import sys

sys.path.insert(0, 'backend')


def test_acl_eval_reports_zero_unauthorized_recall(monkeypatch):
    from eval.run_acl_eval import evaluate_acl_cases

    class Db:
        def list_ready_documents_for_retrieval(self):
            return [{'id': 'public', 'tenant_id': 'default'}, {'id': 'hr', 'tenant_id': 'default'}]
        def list_accessible_documents(self, tenant_id, user_id, roles, groups):
            return [{'id': 'public', 'tenant_id': 'default'}] if not roles else [{'id': 'public', 'tenant_id': 'default'}, {'id': 'hr', 'tenant_id': 'default'}]
        def get_chunks_by_documents(self, ids):
            return [{'id': f'{doc}_chunk', 'document_id': doc, 'chunk_type': 'section', 'content': doc} for doc in ids]

    monkeypatch.setattr('eval.run_acl_eval.rank_chunks', lambda query, chunks, **kwargs: chunks)
    report = evaluate_acl_cases(Db(), [{'id': 'employee', 'query': 'salary bands', 'principal': {'tenant_id': 'default', 'role_ids': []}, 'forbidden_document_ids': ['hr']}])

    assert report['all_passed'] is True
    assert report['unauthorized_recall@10'] == 0.0


def test_synthetic_acl_benchmark_has_requested_number_of_multi_role_cases(monkeypatch):
    from eval.run_acl_eval import build_synthetic_acl_benchmark, evaluate_acl_cases

    monkeypatch.setattr('eval.run_acl_eval.rank_chunks', lambda query, chunks, **kwargs: chunks)
    db, cases = build_synthetic_acl_benchmark(10)
    report = evaluate_acl_cases(db, cases)
    assert len(cases) == 10
    assert report['all_passed'] is True
