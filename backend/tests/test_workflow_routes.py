import pytest

from api import create_app
from services.enterprise_workflow import workflow_store


@pytest.fixture
def client():
    app = create_app({"TESTING": True})
    workflow_store.clear()
    with app.test_client() as test_client:
        yield test_client
    workflow_store.clear()


def test_workflow_templates_are_available(client):
    response = client.get("/api/workflows/templates")
    assert response.status_code == 200
    assert {item["id"] for item in response.json["templates"]} == {
        "knowledge_qa",
        "solution_proposal",
        "document_review",
    }


def test_workflow_run_supports_human_approval(client):
    response = client.post(
        "/api/workflows/runs",
        json={"template_id": "solution_proposal", "name": "Q3 proposal", "input": {"topic": "CRM"}},
        headers={"X-User-Id": "sales-01"},
    )
    assert response.status_code == 201
    run_id = response.json["run"]["id"]
    assert response.json["run"]["status"] == "pending_review"

    response = client.post(
        f"/api/workflows/runs/{run_id}/approval",
        json={"action": "approve", "comment": "Checked by sales"},
        headers={"X-User-Id": "manager-01"},
    )
    assert response.status_code == 200
    assert response.json["run"]["status"] == "completed"
    assert response.json["run"]["progress"] == 100
    assert response.json["run"]["events"][-1]["actor"] == "manager-01"


def test_review_rejects_invalid_transition(client):
    response = client.post(
        "/api/workflows/runs/missing/approval",
        json={"action": "approve"},
    )
    assert response.status_code == 404

    response = client.post(
        "/api/workflows/runs",
        json={"template_id": "knowledge_qa"},
    )
    run_id = response.json["run"]["id"]
    client.post(f"/api/workflows/runs/{run_id}/approval", json={"action": "reject"})
    response = client.post(f"/api/workflows/runs/{run_id}/approval", json={"action": "approve"})
    assert response.status_code == 400


def test_workflow_runs_are_filtered_by_department(client):
    response = client.post(
        "/api/workflows/runs",
        json={
            "template_id": "knowledge_qa",
            "input": {"topic": "内部规范", "department": "engineering"},
        },
        headers={"X-User-Id": "engineer-01", "X-Department": "engineering"},
    )
    run_id = response.json["run"]["id"]

    response = client.get(
        f"/api/workflows/runs/{run_id}",
        headers={"X-User-Id": "sales-01", "X-Department": "sales"},
    )
    assert response.status_code == 404

    response = client.get(
        f"/api/workflows/runs/{run_id}",
        headers={"X-User-Id": "admin-01", "X-Roles": "admin"},
    )
    assert response.status_code == 200
