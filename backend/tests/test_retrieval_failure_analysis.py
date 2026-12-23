import sys

sys.path.insert(0, 'backend')


def test_failure_analysis_groups_positive_misses():
    from eval.analyze_retrieval_failures import analyze

    report = {'run_id': 'run_1', 'variants': [{'name': 'hybrid', 'summary': {'queries': 3, 'positive_queries': 2}, 'results': [
        {'id': 'hit', 'negative_case': False, 'chunk_hit': True},
        {'id': 'miss', 'negative_case': False, 'chunk_hit': False, 'category': 'table', 'retrieval_query': 'find limits', 'expected_document_ids': ['table-doc'], 'expected_terms': ['limit'], 'relevant_chunk_ids': ['gold'], 'top_chunks': ['wrong']},
        {'id': 'negative', 'negative_case': True, 'chunk_hit': False},
    ]}]}
    result = analyze(report, 'hybrid')
    assert result['failure_count'] == 1
    assert result['by_category'] == {'table': 1}
    assert result['samples'][0]['expected_document_ids'] == ['table-doc']
