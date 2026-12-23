"""Async enterprise workflow execution.

Celery is used when REDIS_URL and celery are configured. A daemon thread keeps
local development usable without changing the workflow API contract.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from services import enterprise_workflow

logger = logging.getLogger(__name__)


def _ensure_worker_services() -> None:
    """Initialize services when running inside a standalone Celery worker."""
    if os.getenv("DATABASE_URL") and not isinstance(
        enterprise_workflow.workflow_store, enterprise_workflow.PostgresWorkflowStore
    ):
        enterprise_workflow.init_workflow_store()

    from services import get_llm_service, init_llm_service

    if get_llm_service() is None:
        init_llm_service({
            "AI_PROVIDER_FORMAT": os.getenv("AI_PROVIDER_FORMAT", "openai"),
            "OPENAI_API_KEY": os.getenv("OPENAI_API_KEY", ""),
            "OPENAI_API_BASE": os.getenv("OPENAI_API_BASE", ""),
            "TEXT_MODEL": os.getenv("TEXT_MODEL", "gpt-4o"),
            "LLM_FAST": os.getenv("LLM_FAST", ""),
            "LLM_SMART": os.getenv("LLM_SMART", ""),
            "LLM_STRATEGIC": os.getenv("LLM_STRATEGIC", ""),
        })


class WorkflowState(TypedDict, total=False):
    run_id: str
    topic: str
    department: str
    retrieved: list[dict[str, Any]]
    draft: str
    review: dict[str, Any]
    error: str


def _load_authorized_knowledge(state: WorkflowState) -> list[dict[str, Any]]:
    """Load only documents authorized by the run's department and explicit IDs."""
    from services.database_service import get_db_service
    from services.knowledge_service import get_knowledge_service

    run = enterprise_workflow.workflow_store.get_run(
        state["run_id"], {"id": "system", "roles": ["admin"], "department": state.get("department", "")}
    )
    if not run:
        return []
    requested_ids = set(run["input"].get("document_ids") or [])
    db = get_db_service()
    documents = db.get_documents_by_ids(list(requested_ids)) if requested_ids else db.list_ready_documents_for_retrieval()
    department = state.get("department", "")
    documents = [
        document for document in documents
        if not department or not document.get("department") or document.get("department") == department
    ]
    document_ids = [document.get("id") for document in documents]
    chunks = db.get_chunks_by_documents(document_ids) if document_ids else []
    images = []
    for document_id in document_ids:
        images.extend(db.get_images_by_document(document_id))
    knowledge = get_knowledge_service().get_merged_knowledge_v2(
        documents, chunks, images, [], max_items=12
    )
    query_terms = set((state.get("topic") or "").lower().split())
    ranked = sorted(
        (item.to_dict() for item in knowledge),
        key=lambda item: len(query_terms.intersection(set(item.get("content", "").lower().split()))),
        reverse=True,
    )
    return ranked[:8]


def retrieve_node(state: WorkflowState) -> dict[str, Any]:
    return {"retrieved": _load_authorized_knowledge(state)}


def draft_node(state: WorkflowState) -> dict[str, Any]:
    from services import get_llm_service

    evidence = state.get("retrieved", [])
    context = "\n\n".join(
        f"[{item.get('document_id')}:{item.get('chunk_id')}] {item.get('title')}\n{item.get('content')}"
        for item in evidence
    )
    prompt = (
        "你是企业知识助手。只能根据给定资料回答，不能补造资料。\n"
        f"用户请求：{state.get('topic', '')}\n\n资料：\n{context or '暂无授权资料'}\n\n"
        "输出简洁的结构化草稿，并在关键结论后保留 [document_id:chunk_id] 引用。"
    )
    response = None
    try:
        llm = get_llm_service()
        response = llm.chat([{"role": "user", "content": prompt}], caller="enterprise_workflow") if llm else None
    except Exception:
        logger.exception("企业工作流草稿生成失败，使用可追溯回退内容")
    if not response:
        response = "\n\n".join(
            f"### {item.get('title', '知识片段')}\n{item.get('content', '')}\n来源：[{item.get('document_id')}:{item.get('chunk_id')}]"
            for item in evidence
        ) or "当前用户权限范围内没有可验证资料，无法生成答案。"
    return {"draft": response}


def review_node(state: WorkflowState) -> dict[str, Any]:
    return {"review": {"required": True, "reason": "enterprise_human_review"}}


def build_workflow():
    graph = StateGraph(WorkflowState)
    graph.add_node("retrieve", retrieve_node)
    graph.add_node("draft", draft_node)
    graph.add_node("human_review", review_node)
    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "draft")
    graph.add_edge("draft", "human_review")
    graph.add_edge("human_review", END)
    return graph.compile()


def _notify_review(run: dict[str, Any]) -> None:
    target = run.get("input", {}).get("feishu_chat_id") or run.get("input", {}).get("notify_target")
    if not target:
        return
    try:
        from routes.feishu_routes import _send_card, _md_element
        _send_card(
            target,
            f"企业工作流待审核：{run['name']}",
            [_md_element(f"**流程**：{run['template_name']}\n**实例**：`{run['id']}`\n\n{run['input'].get('topic', '')}")],
            header_color="orange",
        )
    except Exception:
        logger.exception("飞书工作流审核通知失败: %s", run.get("id"))


def execute_workflow(run_id: str) -> dict[str, Any]:
    _ensure_worker_services()
    run = enterprise_workflow.workflow_store.get_run(run_id, {"id": "system", "roles": ["admin"]})
    if not run:
        raise KeyError("workflow run not found")
    enterprise_workflow.workflow_store.update_execution(
        run_id, status="running", current_step="retrieve", progress=15
    )
    try:
        result = build_workflow().invoke({
            "run_id": run_id,
            "topic": run["input"].get("topic", ""),
            "department": run["input"].get("department", ""),
        })
        steps = run["steps"]
        for step in steps:
            step["status"] = "completed" if step["name"] in {"intake", "retrieve", "draft", "analyze", "quality_check"} else "pending"
        changes = {
            "status": "pending_review", "current_step": "human_review", "progress": 80,
            "steps": steps, "input": {**run["input"], "draft": result.get("draft", ""), "citations": result.get("retrieved", [])},
        }
        updated = enterprise_workflow.workflow_store.update_execution(run_id, **changes)
        _notify_review(updated)
        return updated
    except Exception as exc:
        logger.exception("企业工作流执行失败: %s", run_id)
        return enterprise_workflow.workflow_store.update_execution(
            run_id, status="failed", current_step="failed", progress=0,
            input={**run["input"], "error": str(exc)},
        )


try:  # pragma: no cover - optional deployment dependency
    from celery import Celery
except ImportError:  # pragma: no cover
    Celery = None


_celery_app = None
if Celery and os.getenv("REDIS_URL"):
    _celery_app = Celery("enterprise_workflows", broker=os.getenv("REDIS_URL"), backend=os.getenv("REDIS_URL"))


if _celery_app:
    @_celery_app.task(name="enterprise_workflow.execute")
    def celery_execute_workflow(run_id: str):
        return execute_workflow(run_id)
else:
    celery_execute_workflow = None

celery_app = _celery_app


def dispatch_workflow(run_id: str) -> str:
    if celery_execute_workflow:
        return celery_execute_workflow.delay(run_id).id
    thread = threading.Thread(target=execute_workflow, args=(run_id,), daemon=True, name=f"workflow-{run_id}")
    thread.start()
    return run_id
