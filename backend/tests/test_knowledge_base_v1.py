import sys
import base64
import types

import pytest

sys.path.insert(0, 'backend')


def test_document_access_and_sync_records(tmp_path):
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / 'knowledge.db'))
    db.create_document('public_doc', 'public.md', 'public.md', 1, 'md', tenant_id='tenant_a')
    db.create_document(
        'restricted_doc', 'restricted.md', 'restricted.md', 1, 'md', tenant_id='tenant_a',
        visibility='restricted', allowed_role_ids=['engineering'],
    )
    db.create_document(
        'group_doc', 'group.md', 'group.md', 1, 'md', tenant_id='tenant_a',
        visibility='restricted', allowed_group_ids=['platform-team'],
    )
    for document_id in ('public_doc', 'restricted_doc', 'group_doc'):
        db.save_parse_result(document_id, '# Ready')

    anonymous = {item['id'] for item in db.list_accessible_documents('tenant_a', 'u1', [])}
    engineer = {item['id'] for item in db.list_accessible_documents('tenant_a', 'u1', ['engineering'])}
    assert anonymous == {'public_doc'}
    assert engineer == {'public_doc', 'restricted_doc'}
    group_member = {item['id'] for item in db.list_accessible_documents('tenant_a', 'u1', [], ['platform-team'])}
    assert group_member == {'public_doc', 'group_doc'}

    db.upsert_sync_record('local_files', 'C:/materials/public.md', document_id='public_doc', checksum='v1')
    record = db.get_sync_record('local_files', 'C:/materials/public.md')
    assert record['checksum'] == 'v1'
    assert record['sync_status'] == 'success'


def test_office_formats_are_supported():
    from services.document_ingest_service import is_supported_document

    assert is_supported_document('policy.docx')
    assert is_supported_document('quarterly-review.pptx')


def test_office_parser_extracts_docx_and_pptx_content(tmp_path):
    from docx import Document
    from pptx import Presentation
    from pptx.util import Inches
    from services.file_parser_service import FileParserService

    docx_path = tmp_path / 'policy.docx'
    document = Document()
    document.add_heading('Security Policy', level=1)
    document.add_paragraph('All production data requires access control.')
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = 'Role'
    table.rows[0].cells[1].text = 'Scope'
    table.rows[1].cells[0].text = 'Engineer'
    table.rows[1].cells[1].text = 'Project'
    document.save(docx_path)

    pptx_path = tmp_path / 'roadmap.pptx'
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = 'RAG Roadmap'
    slide.placeholders[1].text = 'Hybrid recall and access control'
    pptx_table = slide.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(4), Inches(1)).table
    pptx_table.cell(0, 0).text = 'Phase'
    pptx_table.cell(0, 1).text = 'Outcome'
    pptx_table.cell(1, 0).text = 'V2'
    pptx_table.cell(1, 1).text = 'Evaluation'
    presentation.save(pptx_path)

    parser = FileParserService('', upload_folder=str(tmp_path / 'uploads'))
    docx_result = parser.parse_file(str(docx_path), docx_path.name)
    pptx_result = parser.parse_file(str(pptx_path), pptx_path.name)
    assert docx_result['success'] and 'Security Policy' in docx_result['markdown'] and '| Role | Scope |' in docx_result['markdown']
    assert pptx_result['success'] and 'RAG Roadmap' in pptx_result['markdown'] and '| Phase | Outcome |' in pptx_result['markdown']


def test_pptx_parser_preserves_slide_layout_and_skips_ocr_for_text_led_slide(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches
    from services.file_parser_service import FileParserService

    png_path = tmp_path / 'diagram.png'
    png_path.write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL9UwAAAABJRU5ErkJggg=='
    ))
    pptx_path = tmp_path / 'layout.pptx'
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = 'Architecture'
    slide.placeholders[1].text = 'Native text must remain the canonical source.'
    slide.shapes.add_picture(str(png_path), Inches(5), Inches(2), Inches(1), Inches(1))
    presentation.save(pptx_path)

    result = FileParserService('', upload_folder=str(tmp_path / 'uploads')).parse_file(str(pptx_path), pptx_path.name)

    assert result['success']
    assert result['unified_document']['blocks'][0]['slide'] == 1
    assert result['unified_document']['metadata']['slide_layouts'][0]['native_text_chars'] > 24
    assert result['images'][0]['slide_num'] == 1
    assert result['images'][0]['ocr_required'] is False
    assert result['images'][0]['vision_required'] is False


def test_docling_adapter_is_preferred_when_enabled(tmp_path, monkeypatch):
    from services.file_parser_service import FileParserService

    package = types.ModuleType('docling')
    converter_module = types.ModuleType('docling.document_converter')

    class FakeConverter:
        def convert(self, path, **kwargs):
            assert kwargs['max_num_pages'] == 42
            return types.SimpleNamespace(document=types.SimpleNamespace(export_to_markdown=lambda: '# Parsed by Docling'))

    converter_module.DocumentConverter = FakeConverter
    package.document_converter = converter_module
    monkeypatch.setitem(sys.modules, 'docling', package)
    monkeypatch.setitem(sys.modules, 'docling.document_converter', converter_module)

    source = tmp_path / 'brief.docx'
    source.write_bytes(b'placeholder')
    parser = FileParserService('', upload_folder=str(tmp_path / 'uploads'), docling_enabled=True, docling_max_pages=42)
    result = parser.parse_file(str(source), source.name)

    assert result['success']
    assert result['markdown'] == '# Parsed by Docling'
    assert result['parser_metadata']['parser'] == 'docling'
    assert result['unified_document']['blocks'][0]['type'] == 'heading'


def test_unified_document_normalizes_tables_and_structure_chunker_keeps_title_path():
    from services.unified_document_service import DoclingNormalizer, StructureAwareChunker

    normalized = DoclingNormalizer().normalize(
        '# Expense policy\n\n## Lodging\n\nOne night is reimbursable.\n\n| City | Limit |\n| --- | --- |\n| Tier 1 | 600 |',
        'expense-policy.pdf',
        document_id='doc_policy',
    )
    assert [block['type'] for block in normalized['blocks']] == ['heading', 'heading', 'paragraph', 'table']

    chunks = StructureAwareChunker(max_tokens=10, overlap_tokens=2).chunk(normalized)
    table_chunk = next(chunk for chunk in chunks if chunk['chunk_type'] == 'table')
    assert table_chunk['heading_path'] == ['Expense policy', 'Lodging']
    assert '| City | Limit |' in table_chunk['content']
    assert table_chunk['parent_id'].startswith('parent_')

    slide_document = DoclingNormalizer().normalize('# Slide 2\n\nQuarterly results', 'roadmap.pptx')
    slide_chunk = next(chunk for chunk in StructureAwareChunker().chunk(slide_document) if chunk['chunk_type'] == 'section')
    assert slide_chunk['slide_num'] == 2


def test_docling_normalizer_uses_native_item_types_and_table_grid():
    from services.unified_document_service import DoclingNormalizer

    class Header:
        label = types.SimpleNamespace(value='section_header')
        level, text, prov = 2, 'Limits', [types.SimpleNamespace(page_no=3)]

    class Paragraph:
        label = types.SimpleNamespace(value='text')
        text, prov = 'Tier one reimbursement is 600.', [types.SimpleNamespace(page_no=3)]

    class Table:
        label = types.SimpleNamespace(value='table')
        prov = [types.SimpleNamespace(page_no=4)]
        data = types.SimpleNamespace(grid=[[types.SimpleNamespace(text='City'), types.SimpleNamespace(text='Limit')], [types.SimpleNamespace(text='Tier one'), types.SimpleNamespace(text='600')]])

    document = types.SimpleNamespace(iterate_items=lambda: [(Header(), 1), (Paragraph(), 2), (Table(), 2)])
    result = DoclingNormalizer().normalize_docling_document(document, '# fallback', 'expense.pdf')
    assert result['blocks'][0] == {'type': 'heading', 'level': 2, 'text': 'Limits', 'page': 3, 'start_pos': 0}
    assert result['blocks'][1]['page'] == 3
    assert result['blocks'][2]['headers'] == ['City', 'Limit']
    assert result['blocks'][2]['rows'] == [['Tier one', '600']]


def test_docling_normalizer_filters_furniture_and_logo_for_pptx():
    from services.unified_document_service import DoclingNormalizer

    class Item:
        def __init__(self, label, text='', annotations=None):
            self.label = types.SimpleNamespace(value=label)
            self.text = text
            self.prov = [types.SimpleNamespace(page_no=2)]
            self.annotations = annotations or []

    logo = types.SimpleNamespace(
        kind='classification',
        predicted_classes=[types.SimpleNamespace(class_name='logo', confidence=0.99)],
    )
    document = types.SimpleNamespace(iterate_items=lambda: iter([
        (Item('page_header', 'Confidential'), 0),
        (Item('text', 'Architecture overview'), 0),
        (Item('page_footer', 'Page 2'), 0),
        (Item('picture', annotations=[logo]), 0),
    ]))

    result = DoclingNormalizer().normalize_docling_document(
        document, '# fallback', 'architecture.pptx', metadata={'source_format': 'pptx'},
    )

    assert [block['text'] for block in result['blocks']] == ['Architecture overview']
    assert result['blocks'][0]['slide'] == 2


def test_unified_document_is_persisted_with_document(tmp_path):
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / 'unified.db'))
    db.create_document('doc_1', 'policy.pdf', 'policy.pdf', 1, 'pdf')
    db.save_unified_document('doc_1', {'document_id': 'doc_1', 'blocks': []})
    assert '"document_id": "doc_1"' in db.get_document('doc_1')['unified_document']


def test_bge_m3_provider_uses_sentence_transformer(monkeypatch):
    from services.document_embedding_service import DocumentEmbeddingService

    class FakeModel:
        def __init__(self, name):
            assert name == 'BAAI/bge-m3'

        def encode(self, texts, **kwargs):
            assert kwargs['normalize_embeddings'] is True
            return [[0.1, 0.2] for _ in texts]

    package = types.ModuleType('sentence_transformers')
    package.SentenceTransformer = FakeModel
    monkeypatch.setitem(sys.modules, 'sentence_transformers', package)
    monkeypatch.setenv('DOCUMENT_EMBEDDING_PROVIDER', 'bge_m3')
    monkeypatch.delenv('DOCUMENT_EMBEDDING_MODEL', raising=False)
    service = DocumentEmbeddingService()
    assert service.embed_texts(['hybrid retrieval']) == [[0.1, 0.2]]


def test_cross_encoder_defaults_to_bge_reranker_v2_m3(monkeypatch):
    monkeypatch.delenv('CROSS_ENCODER_RERANK_MODEL', raising=False)
    from services.cross_encoder_rerank_service import CrossEncoderRerankService

    assert CrossEncoderRerankService().model_name == 'BAAI/bge-reranker-v2-m3'


def test_elasticsearch_bm25_adapter_scopes_results_to_candidate_documents():
    from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService

    class FakeIndices:
        def exists(self, **kwargs): return True

    class FakeClient:
        indices = FakeIndices()
        def search(self, **kwargs):
            assert kwargs['query']['bool']['filter'] == [{'terms': {'document_id': ['doc_allowed']}}]
            return {'hits': {'hits': [{'_id': 'chunk_allowed', '_score': 7.5}, {'_id': 'chunk_hidden', '_score': 99}]}}

    service = ElasticsearchRetrievalService(client=FakeClient())
    chunks = [{'id': 'chunk_allowed', 'document_id': 'doc_allowed', 'content': 'access policy'}]
    results = service.rank_chunks('access policy', chunks, 5)

    assert len(results) == 1
    assert results[0]['_bm25_score'] == 7.5
    assert results[0]['_retrieval_source'] == 'elasticsearch_bm25'


def test_elasticsearch_acl_metadata_is_normalized():
    from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService

    assert ElasticsearchRetrievalService._list_metadata('["engineering", "manager"]') == ['engineering', 'manager']
    assert ElasticsearchRetrievalService._list_metadata('platform, security') == ['platform', 'security']


def test_elasticsearch_vector_retrieval_keeps_acl_document_scope(monkeypatch):
    from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService

    monkeypatch.setenv('ELASTICSEARCH_VECTOR_ENABLED', 'true')
    monkeypatch.setenv('ELASTICSEARCH_VECTOR_DIM', '2')

    class FakeIndices:
        def exists(self, **kwargs): return True

    class FakeClient:
        indices = FakeIndices()
        def search(self, **kwargs):
            assert kwargs['knn']['field'] == 'embedding'
            assert kwargs['knn']['filter'] == {'terms': {'document_id': ['doc_allowed']}}
            return {'hits': {'hits': [{'_id': 'chunk_allowed', '_score': 0.91}]}}

    class FakeEmbedding:
        def embed_texts(self, texts): return [[0.2, 0.8]]

    service = ElasticsearchRetrievalService(client=FakeClient())
    results = service.rank_vector_chunks('access policy', [{'id': 'chunk_allowed', 'document_id': 'doc_allowed'}], FakeEmbedding(), 5)
    assert results[0]['_vector_score'] == 0.91
    assert results[0]['_retrieval_source'] == 'elasticsearch_vector'


def test_elasticsearch_document_deletion_removes_all_chunk_records():
    from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService

    class FakeIndices:
        def exists(self, **kwargs): return True

    class FakeClient:
        indices = FakeIndices()
        def delete_by_query(self, **kwargs):
            assert kwargs['query'] == {'term': {'document_id': 'doc_deleted'}}

    assert ElasticsearchRetrievalService(client=FakeClient()).delete_document('doc_deleted') is True


def test_elasticsearch_adds_vector_mapping_to_existing_index(monkeypatch):
    from services.elasticsearch_retrieval_service import ElasticsearchRetrievalService

    monkeypatch.setenv('ELASTICSEARCH_VECTOR_ENABLED', 'true')
    monkeypatch.setenv('ELASTICSEARCH_VECTOR_DIM', '2')

    class FakeIndices:
        def exists(self, **kwargs): return True
        def put_mapping(self, **kwargs):
            assert kwargs['properties']['embedding']['dims'] == 2

    assert ElasticsearchRetrievalService(client=types.SimpleNamespace(indices=FakeIndices())).ensure_index() is True


def test_query_rewrite_and_retrieval_audit(tmp_path):
    from services.database_service import DatabaseService
    from services.retrieval_pipeline_service import RetrievalPipelineService

    rewrites = RetrievalPipelineService._rewrites('Hybrid RAG retrieval', {'rewrite': True, 'hyde': True})
    assert [item['type'] for item in rewrites] == ['original', 'keywords', 'synonym_expansion', 'hyde']

    db = DatabaseService(str(tmp_path / 'audit.db'))
    db.save_retrieval_audit('tenant_a', 'user_1', 'What is RRF?', 2, 18, False, {'stage_counts': {'bm25': 3}})
    audit = db.list_retrieval_audits(1)[0]
    assert audit['tenant_id'] == 'tenant_a'
    assert audit['trace']['stage_counts']['bm25'] == 3


def test_generated_answer_is_refused_or_has_real_citation():
    from services.retrieval_pipeline_service import RetrievalPipelineService

    citations = [{'citation_chunk_id': 'chunk_1', 'citation_image_id': None}]
    assert RetrievalPipelineService._validate_answer('', citations) == 'NOT_FOUND'
    assert RetrievalPipelineService._validate_answer('Grounded answer.', citations).endswith('[chunk_1]')
    assert RetrievalPipelineService._validate_answer('Grounded [chunk_1].', citations) == 'Grounded [chunk_1].'


def test_retrieval_trace_preserves_candidate_scores():
    from services.retrieval_pipeline_service import RetrievalPipelineService

    trace = RetrievalPipelineService._trace(
        {'bm25': [{'id': 'chunk_1', 'document_id': 'doc_1', '_bm25_score': 2.5}]},
        [], [], 0, permission_filtered_documents=3,
    )
    assert trace['permission_filtered_documents'] == 3
    assert trace['stage_candidates']['bm25'][0]['bm25_score'] == 2.5


def test_vector_metadata_contains_tenant_scope():
    from services.document_vector_store_service import DocumentVectorStoreService

    metadata = DocumentVectorStoreService._metadata({
        'document_id': 'doc_1', 'tenant_id': 'tenant_a', 'visibility': 'restricted',
    })
    assert metadata['tenant_id'] == 'tenant_a'
    assert metadata['visibility'] == 'restricted'


def test_connector_sync_job_persistence(tmp_path):
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / 'sync_jobs.db'))
    job = db.create_sync_job('local_files', {'directory': 'materials'})
    assert job['status'] == 'queued'
    db.update_sync_job(job['id'], status='completed', progress=100, result={'count': 2}, increment_attempt=True)
    saved = db.get_sync_job(job['id'])
    assert saved['attempt_count'] == 1
    assert saved['result']['count'] == 2


def test_connector_schedule_persistence_and_pause(tmp_path):
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / 'schedules.db'))
    schedule = db.create_sync_schedule('local_files', {'directory': 'materials'}, 300)
    assert schedule['enabled']
    assert schedule['interval_seconds'] == 300
    assert db.list_due_sync_schedules()[0]['id'] == schedule['id']
    db.mark_sync_schedule_started(schedule['id'], 'job_1')
    assert db.get_sync_schedule(schedule['id'])['last_job_id'] == 'job_1'
    db.record_sync_schedule_result(schedule['id'], False)
    assert db.get_sync_schedule(schedule['id'])['consecutive_failures'] == 1
    assert db.set_sync_schedule_enabled(schedule['id'], False)
    assert db.get_sync_schedule(schedule['id'])['enabled'] is False


def test_connector_dead_letter_persistence(tmp_path):
    from services.database_service import DatabaseService

    db = DatabaseService(str(tmp_path / 'dead_letters.db'))
    job = db.create_sync_job('feishu_docs', {'document_id': 'blocked_doc'})
    db.update_sync_job(job['id'], status='dead_letter', progress=100, error_message='permission denied', increment_attempt=True)
    db.create_sync_dead_letter(db.get_sync_job(job['id']), 'permission denied')
    dead_letter = db.list_sync_dead_letters()[0]
    assert dead_letter['job_id'] == job['id']
    assert dead_letter['payload']['document_id'] == 'blocked_doc'
