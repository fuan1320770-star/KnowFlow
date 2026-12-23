"""Build a clean UTF-8, 120-item gold set from the current chunk manifest."""
from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

MANIFEST_PATH = Path(__file__).with_name('chunk_manifest.csv')
RAW_OUTPUT = Path(__file__).with_name('gold_queries_raw.jsonl')


def _load_manifest() -> list[dict[str, str]]:
    with MANIFEST_PATH.open(encoding='utf-8-sig') as handle:
        return list(csv.DictReader(handle))


def _snippet(row: dict[str, str]) -> str:
    return (row.get('content_preview') or row.get('title') or row['chunk_id']).replace('\n', ' ').strip()


def _sample(index: int, category: str, row: dict[str, str], query: str, content_types: list[str], **flags: Any) -> dict[str, Any]:
    return {
        'id': f'eval_{index:03d}',
        'category': category,
        'difficulty': ('easy', 'medium', 'hard')[index % 3],
        'query': query,
        'expected_answer': _snippet(row),
        'relevant_document_ids': [row['document_id']],
        'relevant_chunk_ids': [row['chunk_id']],
        'required_content_types': content_types,
        'requires_parent_context': flags.get('requires_parent_context', False),
        'requires_multimodal': flags.get('requires_multimodal', False),
        'negative_case': False,
        'image_evidence_type': flags.get('image_evidence_type'),
        'principal': flags.get('principal', {'tenant_id': 'default', 'user_id': 'eval-user', 'role_ids': [], 'group_ids': []}),
        'evaluation_focus': f'Evaluate {category} retrieval against an aligned production chunk.',
    }


def _take(rows: list[dict[str, str]], count: int) -> list[dict[str, str]]:
    return rows[:count]


def build_samples(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    by_type: dict[str, list[dict[str, str]]] = defaultdict(list)
    by_doc: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_type[row['chunk_type']].append(row)
        by_doc[row['document_id']].append(row)

    samples: list[dict[str, Any]] = []
    index = 1
    configurations = [
        ('section', 35, 'text', ['text'], lambda row: f'What does the main section in {row["document_id"]} explain?'),
        ('code', 20, 'code', ['code'], lambda row: f'Find a code implementation in {row["document_id"]}.'),
        ('table', 15, 'table', ['table'], lambda row: f'Find a table in {row["document_id"]}.'),
        ('image', 15, 'image', ['image_caption', 'image_ocr'], lambda row: f'Find image evidence in {row["document_id"]}.'),
    ]
    for chunk_type, count, category, content_types, query_builder in configurations:
        for row in _take(by_type[chunk_type], count):
            flags: dict[str, Any] = {}
            if category == 'image':
                flags = {'requires_multimodal': True, 'image_evidence_type': 'caption+OCR'}
            samples.append(_sample(index, category, row, query_builder(row), content_types, **flags))
            index += 1

    parent_rows = [row for row in by_type['section'] if row.get('parent_id')]
    for row in _take(parent_rows, 15):
        samples.append(_sample(index, 'parent_child', row, f'Which parent context explains the child section in {row["document_id"]}?', ['text'], requires_parent_context=True))
        index += 1

    for document_id, document_rows in list(by_doc.items())[:10]:
        row = next((item for item in document_rows if item['chunk_type'] == 'section'), document_rows[0])
        samples.append(_sample(index, 'document_recall', row, f'Which document should be retrieved for the topic {document_id.replace("doc_", "").replace("_", " ")}?', ['text']))
        index += 1

    no_answer_queries = [
        'How do I deploy Chroma to a Kubernetes cluster?',
        'Does the corpus contain a complete Redis Streams replacement for SSE?',
        'Does image embedding outperform OCR for every task?',
        'What is the official GPT-5.1 RAG benchmark score?',
        'Does the corpus contain a complete Vue component library?',
    ]
    for query in no_answer_queries:
        samples.append({
            'id': f'eval_{index:03d}', 'category': 'no_answer', 'difficulty': ('easy', 'medium', 'hard')[index % 3],
            'query': query, 'expected_answer': 'NOT_FOUND', 'relevant_document_ids': [], 'relevant_chunk_ids': [],
            'required_content_types': ['text'], 'requires_parent_context': False, 'requires_multimodal': False,
            'negative_case': True, 'image_evidence_type': None,
            'principal': {'tenant_id': 'default', 'user_id': 'eval-user', 'role_ids': [], 'group_ids': []},
            'evaluation_focus': 'Evaluate abstention on unsupported questions.',
        })
        index += 1

    generation_sets = [
        ['doc_bm25_sparse_retrieval', 'doc_embedding_retrieval', 'doc_rag_retrieval_pipeline'],
        ['doc_pdf_markdown_parser', 'doc_markdown_chunking_strategy', 'doc_python_ast_chunking'],
        ['doc_langgraph_blog_agent', 'doc_cross_encoder_rerank'],
        ['doc_multimodal_retrieval', 'doc_pdf_markdown_parser'],
        ['doc_sqlite_chunk_storage', 'doc_chroma_vector_store'],
    ]
    for documents in generation_sets:
        aligned = [row for document_id in documents for row in by_doc[document_id] if row['chunk_type'] in {'section', 'code', 'table', 'image'}][:4]
        samples.append({
            'id': f'eval_{index:03d}', 'category': 'generation_topic', 'difficulty': ('easy', 'medium', 'hard')[index % 3],
            'query': f'Create an evidence-backed summary using {", ".join(documents)}.',
            'expected_answer': 'A structured, cited answer grounded in the selected documents.',
            'relevant_document_ids': documents, 'relevant_chunk_ids': [row['chunk_id'] for row in aligned],
            'required_content_types': sorted({row['chunk_type'] for row in aligned}), 'requires_parent_context': True,
            'requires_multimodal': any(row['chunk_type'] == 'image' for row in aligned), 'negative_case': False,
            'image_evidence_type': 'caption+OCR' if any(row['chunk_type'] == 'image' for row in aligned) else None,
            'principal': {'tenant_id': 'default', 'user_id': 'eval-user', 'role_ids': [], 'group_ids': []},
            'evaluation_focus': 'Evaluate multi-document evidence coverage for content generation.',
        })
        index += 1

    if len(samples) != 120:
        raise ValueError(f'Expected 120 samples, got {len(samples)}')
    return samples


def main() -> None:
    samples = build_samples(_load_manifest())
    with RAW_OUTPUT.open('w', encoding='utf-8') as handle:
        for sample in samples:
            handle.write(json.dumps(sample, ensure_ascii=False) + '\n')
    print(f'Wrote {len(samples)} samples to {RAW_OUTPUT}')


if __name__ == '__main__':
    main()
