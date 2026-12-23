import sys

sys.path.insert(0, 'backend')


def test_graph_connector_scans_supported_files_and_normalizes_download(monkeypatch):
    from services.sharepoint_onedrive_connector import SharePointOneDriveConnector

    connector = SharePointOneDriveConnector(tenant_id='tenant', client_id='client', client_secret='secret')
    paths = []

    def fake_request(path, **kwargs):
        paths.append(path)
        if path.endswith('/root/children'):
            return {'value': [
                {'id': 'docx_1', 'name': 'Policy.docx', 'eTag': 'etag-1', 'file': {'mimeType': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}, 'webUrl': 'https://example/docx_1'},
                {'id': 'image_1', 'name': 'photo.png', 'file': {'mimeType': 'image/png'}},
            ]}
        raise AssertionError(path)

    monkeypatch.setattr(connector, '_request', fake_request)
    monkeypatch.setattr(connector, '_download', lambda path: b'word-bytes')
    source = connector.scan({'drive_id': 'drive_1'})[0]
    normalized = connector.normalize(source, connector.fetch(source))

    assert paths == ['/drives/drive_1/root/children']
    assert source.source_id == 'docx_1'
    assert source.revision == 'etag-1'
    assert normalized['filename'] == 'Policy.docx'
    assert normalized['content'] == b'word-bytes'


def test_graph_connector_requires_drive_id():
    from services.sharepoint_onedrive_connector import SharePointOneDriveConnector

    connector = SharePointOneDriveConnector(tenant_id='tenant', client_id='client', client_secret='secret')
    try:
        connector.scan({})
    except ValueError as exc:
        assert 'drive_id' in str(exc)
    else:
        raise AssertionError('drive_id should be required')
