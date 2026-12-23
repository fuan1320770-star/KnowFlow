import json
import sys

sys.path.insert(0, 'backend')


def test_evaluation_history_returns_metrics_and_failure_samples(tmp_path, monkeypatch):
    reports = tmp_path / 'reports' / 'history'
    reports.mkdir(parents=True)
    report = {
        'run_id': '20260830T120000Z', 'generated_at': '2026-08-30T12:00:00+00:00', 'top_k': 10,
        'variants': [{'name': 'rrf', 'summary': {'chunk_recall@10': 0.8, 'mrr': 0.7, 'no_answer_label_accuracy': 1.0}, 'results': [
            {'id': 'q_miss', 'category': 'table', 'negative_case': False, 'chunk_hit': False},
        ]}],
    }
    (reports / '20260830T120000Z.json').write_text(json.dumps(report), encoding='utf-8')
    monkeypatch.setenv('EVAL_REPORTS_DIR', str(tmp_path / 'reports'))

    from api import create_app
    app = create_app({'TESTING': True})
    with app.test_client() as client:
        response = client.get('/api/knowledge-base/evaluations/history')

    assert response.status_code == 200
    item = response.json['reports'][0]
    assert item['run_id'] == '20260830T120000Z'
    assert item['variants'][0]['failures'] == [{'id': 'q_miss', 'category': 'table'}]
