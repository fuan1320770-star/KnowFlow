import sys

sys.path.insert(0, 'backend')


def test_confluence_scan_fetch_and_normalize(monkeypatch):
    from services.confluence_connector import ConfluenceConnector

    connector = ConfluenceConnector(base_url='https://wiki.example.com', api_token='token')
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == '/rest/api/content':
            return {'results': [{'id': '123', 'title': 'Engineering guide', 'version': {'number': 7}, 'space': {'key': 'ENG'}}]}
        return {'id': '123', 'title': 'Engineering guide', 'version': {'number': 8}, 'space': {'key': 'ENG'}, 'body': {'storage': {'value': '<h2>Deploy</h2><p>Use <strong>blue green</strong>.</p><ul><li>Review</li></ul>'}}}

    monkeypatch.setattr(connector, '_request', fake_request)
    source = connector.scan({'space_key': 'ENG'})[0]
    normalized = connector.normalize(source, connector.fetch(source))

    assert source.source_id == '123'
    assert calls[0][2]['params']['spaceKey'] == 'ENG'
    assert normalized['revision'] == '8'
    assert '## Deploy' in normalized['markdown']
    assert '- Review' in normalized['markdown']


def test_confluence_explicit_page_ids_skip_scan_request():
    from services.confluence_connector import ConfluenceConnector

    connector = ConfluenceConnector(base_url='https://wiki.example.com', api_token='token')
    assert [item.source_id for item in connector.scan({'page_ids': 'a, b'})] == ['a', 'b']


def test_confluence_html_table_becomes_markdown_table():
    from services.confluence_connector import ConfluenceConnector

    converted = ConfluenceConnector._html_to_markdown('<table><tr><th>City</th><th>Limit</th></tr><tr><td>Tier one</td><td>600</td></tr></table>')
    assert '| City | Limit |' in converted
    assert '| --- | --- |' in converted
    assert '| Tier one | 600 |' in converted
