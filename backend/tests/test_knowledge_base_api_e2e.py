import sys

sys.path.insert(0, 'backend')


def test_query_api_filters_restricted_documents_before_retrieval(tmp_path, monkeypatch):
    monkeypatch.setenv('DOCUMENT_EMBEDDING_PROVIDER', 'local_hash')
    monkeypatch.setenv('DOCUMENT_VECTOR_STORE', 'sqlite')
    monkeypatch.setenv('RAG_QUERY_REWRITE_ENABLED', 'false')
    monkeypatch.setenv('RAG_GENERATION_DEFAULT_ENABLED', 'false')

    from api import create_app
    from services.database_service import init_db_service
    import services.document_embedding_service as embedding_module
    import services.document_vector_store_service as vector_module

    embedding_module._document_embedding_service = None
    vector_module._document_vector_store_service = None
    app = create_app({'TESTING': True})
    db = init_db_service(str(tmp_path / 'knowledge.db'))
    db.create_document('public_doc', 'public.md', 'public.md', 1, 'md', tenant_id='tenant_a')
    db.create_document('hr_doc', 'salary.md', 'salary.md', 1, 'md', tenant_id='tenant_a', visibility='restricted', allowed_role_ids=['hr'])
    db.save_parse_result('public_doc', '# Public\nGeneral handbook information.')
    db.save_parse_result('hr_doc', '# Salary policy\nSalary bands are confidential HR information.')
    db.save_chunks('public_doc', [{'chunk_type': 'section', 'parent_id': 'public_parent', 'heading_path': ['Public'], 'title': 'Public', 'content': 'General handbook information.', 'search_text': 'General handbook information.'}])
    db.save_chunks('hr_doc', [{'chunk_type': 'section', 'parent_id': 'hr_parent', 'heading_path': ['Salary policy'], 'title': 'Salary policy', 'content': 'Salary bands are confidential HR information.', 'search_text': 'Salary bands confidential HR information.'}])

    with app.test_client() as client:
        anonymous = client.post('/api/knowledge-base/query', json={'query': 'salary bands', 'top_k': 6})
        hr_user = client.post('/api/knowledge-base/query', headers={'X-Tenant-Id': 'tenant_a', 'X-Role-Ids': 'hr'}, json={'query': 'salary bands', 'top_k': 6})

    assert anonymous.status_code == 200
    assert all(item['document_id'] != 'hr_doc' for item in anonymous.json['citations'])
    assert any(item['document_id'] == 'hr_doc' for item in hr_user.json['citations'])
