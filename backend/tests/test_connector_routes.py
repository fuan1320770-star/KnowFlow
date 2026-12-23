import pytest

from api import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CONNECTOR_LOCAL_DIRECTORY", str(tmp_path))
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    app = create_app({"TESTING": True})
    with app.test_client() as test_client:
        yield test_client


def test_connector_catalog_exposes_real_and_configurable_sources(client):
    response = client.get("/api/connectors")
    assert response.status_code == 200
    connectors = {item["id"]: item for item in response.json["connectors"]}
    assert connectors["local_files"]["status"] == "ready"
    assert "feishu_docs" in connectors
    assert "wecom_docs" in connectors
    assert "dingtalk_docs" in connectors
    assert "cloud_drive" in connectors


def test_unconfigured_connector_is_explicit(client):
    response = client.post("/api/connectors/feishu_docs/sync", json={})
    assert response.status_code == 501
    assert response.json["status"] == "needs_setup"


def test_feishu_block_payload_is_converted_to_markdown():
    from services.feishu_connector import FeishuDocxConnector, UnifiedDocument

    document = UnifiedDocument(
        id="docx_1",
        title="研发规范",
        source="feishu",
        content=[
            {"type": "heading", "level": 2, "value": "发布流程"},
            {"type": "text", "value": "先提交审核。"},
            {"type": "code", "language": "python", "value": "print('ok')"},
        ],
        metadata={"source": "feishu"},
    )
    markdown = document.to_markdown()
    assert "# 研发规范" in markdown
    assert "## 发布流程" in markdown
    assert "```python" in markdown
    assert FeishuDocxConnector.blocks_to_content([
        {"block_type": 2, "block": {"text": {"elements": [{"text_run": {"content": "正文"}}]}}}
    ]) == [{"type": "text", "value": "正文"}]


def test_feishu_wiki_url_resolves_to_docx_token(monkeypatch):
    from services.feishu_connector import FeishuDocxConnector

    connector = FeishuDocxConnector(app_id="app", app_secret="secret")
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"data": {"node": {"obj_type": "docx", "obj_token": "doxcn_real"}}}

    monkeypatch.setattr(connector, "_request", fake_request)
    assert connector.resolve_document_id("https://hcnn19k01ivq.feishu.cn/wiki/G0MfwHtvmike3XkqQrAcYrMdnwg") == "doxcn_real"
    assert calls[0][1] == "/wiki/v2/spaces/get_node"
    assert calls[0][2]["params"]["token"] == "G0MfwHtvmike3XkqQrAcYrMdnwg"


def test_local_connector_accepts_selected_absolute_directory(client, tmp_path, monkeypatch):
    document = tmp_path / "example.md"
    document.write_text("# Example\n\nknowledge", encoding="utf-8")

    monkeypatch.setattr(
        "services.document_ingest_service.create_document_from_path",
        lambda file_path, filename, app=None, parse_async=True: "doc_local_1",
    )
    response = client.post(
        "/api/connectors/local_files/sync",
        json={"directory": str(tmp_path)},
    )
    assert response.status_code == 202
    assert response.json["result"]["document_ids"] == ["doc_local_1"]


def test_local_connector_does_not_delete_records_outside_requested_root(tmp_path, monkeypatch):
    from services.connectors import connector_registry

    requested = tmp_path / 'requested'
    requested.mkdir()
    (requested / 'current.md').write_text('# Current', encoding='utf-8')
    outside = tmp_path / 'outside' / 'old.md'
    outside.parent.mkdir()
    outside.write_text('# Old', encoding='utf-8')

    class FakeDB:
        deleted = []
        def get_sync_record(self, *args): return None
        def find_document_by_source(self, *args): return None
        def upsert_sync_record(self, *args, **kwargs): pass
        def list_sync_records(self, *args): return [{'source_id': str(outside), 'document_id': 'outside_doc'}]
        def soft_delete_document(self, document_id): self.deleted.append(document_id)

    fake_db = FakeDB()
    monkeypatch.setattr('services.database_service.get_db_service', lambda: fake_db)
    monkeypatch.setattr('services.document_ingest_service.create_document_from_path', lambda *args, **kwargs: 'current_doc')
    result = connector_registry.sync('local_files', {'directory': str(requested)}, app=None)

    assert result['deleted'] == []
    assert fake_db.deleted == []


def test_local_connector_removes_indexes_before_reconciling_deleted_document(tmp_path, monkeypatch):
    from services.connectors import connector_registry

    root = tmp_path / 'root'
    root.mkdir()

    class FakeDB:
        def get_sync_record(self, *args): return None
        def find_document_by_source(self, *args): return None
        def upsert_sync_record(self, *args, **kwargs): pass
        def list_sync_records(self, *args): return [{'source_id': str(root / 'removed.md'), 'document_id': 'removed_doc'}]
        def soft_delete_document(self, document_id): assert document_id == 'removed_doc'

    removed = []
    monkeypatch.setattr('services.database_service.get_db_service', lambda: FakeDB())
    monkeypatch.setattr('services.document_ingest_service.remove_document_indexes', lambda document_id: removed.append(document_id))
    result = connector_registry.sync('local_files', {'directory': str(root)}, app=None)

    assert result['deleted'] == ['removed_doc']
    assert removed == ['removed_doc']


def test_async_connector_sync_returns_persisted_job(client, monkeypatch):
    class FakeJobs:
        def submit(self, connector_id, payload, app):
            return {"id": "connector_job_test", "connector_id": connector_id, "status": "queued", "progress": 0}

    monkeypatch.setattr("services.connector_sync_job_service.get_connector_sync_job_service", lambda: FakeJobs())
    response = client.post("/api/connectors/local_files/sync", json={"async": True})
    assert response.status_code == 202
    assert response.json["job"]["id"] == "connector_job_test"


def test_feishu_webhook_queues_document_sync(client, monkeypatch):
    class FakeJobs:
        def submit(self, connector_id, payload, app):
            assert connector_id == 'feishu_docs'
            assert payload['document_ids'] == ['docx_a', 'docx_b']
            assert payload['trigger'] == 'webhook'
            return {'id': 'connector_job_feishu', 'status': 'queued'}

    monkeypatch.setattr("services.connector_sync_job_service.get_connector_sync_job_service", lambda: FakeJobs())
    response = client.post('/api/connectors/feishu/webhook', json={'document_ids': ['docx_a', 'docx_b']})
    assert response.status_code == 202
    assert response.json['job']['id'] == 'connector_job_feishu'


def test_feishu_sync_many_isolates_per_document_failures(monkeypatch):
    from services.feishu_connector import FeishuDocxConnector

    connector = FeishuDocxConnector(app_id='app', app_secret='secret')
    def fake_sync(document_id, app=None, parse_async=True):
        if document_id == 'bad':
            raise RuntimeError('not accessible')
        return {'source_document_id': document_id, 'status': 'synced'}

    monkeypatch.setattr(connector, 'sync', fake_sync)
    result = connector.sync_many(['good', 'bad', 'good'])
    assert result['count'] == 1
    assert result['failed_count'] == 1
    assert result['results'][0]['source_document_id'] == 'good'
