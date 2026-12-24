"""Async enterprise workflow execution（python 引擎回落路径）。

按模板步骤构建图：intake（占位）→ retrieve → 生成步骤（answer / draft / analyze，提示词来自模板）
→ quality_check（仅方案提案 / 文档审查模板）→ human_review。
Celery 在 REDIS_URL 与 celery 可用时使用；本地开发用守护线程。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from services import enterprise_workflow

logger = logging.getLogger(__name__)

GENERATION_STEPS = ("answer", "draft", "analyze")


def _ensure_worker_services() -> None:
    """Initialize services when running inside a standalone Celery worker."""
    if not isinstance(
        enterprise_workflow.workflow_store, enterprise_workflow.SqlWorkflowStore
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
    template_id: str
    topic: str
    department: str
    retrieved: list[dict[str, Any]]
    draft: str
    quality_check: dict[str, Any] | None
    review: dict[str, Any]
    error: str


def _load_authorized_knowledge(state: WorkflowState) -> list[dict[str, Any]]:
    """Load only documents authorized by the run's department and explicit IDs."""
    from services.enterprise_runtime import _load_authorized_knowledge as load_knowledge

    run = enterprise_workflow.workflow_store.get_run(
        state["run_id"], {"id": "system", "roles": ["admin"], "department": state.get("department", "")}
    )
    if not run:
        return []
    return load_knowledge(run, state.get("topic", ""), state.get("department", ""))


def intake_node(state: WorkflowState) -> dict[str, Any]:
    return {}


def retrieve_node(state: WorkflowState) -> dict[str, Any]:
    return {"retrieved": _load_authorized_knowledge(state)}


def generate_node(state: WorkflowState) -> dict[str, Any]:
    """按模板提示词生成内容（answer / draft / analyze 共用，提示词与回退结构由模板决定）。"""
    from services import enterprise_runtime, llm_service as llm_module

    template = enterprise_workflow.get_template(state.get("template_id") or "")
    evidence = state.get("retrieved", [])
    context = "\n\n".join(
        f"[{item.get('document_id')}:{item.get('chunk_id')}] {item.get('title')}\n{item.get('content')}"
        for item in evidence
    )
    prompt = enterprise_runtime.build_generation_prompt(template, state.get("topic", ""), context)
    response = None
    try:
        llm = llm_module.get_llm_service()
        response = llm.chat([{"role": "user", "content": prompt}], caller="enterprise_workflow") if llm else None
    except Exception:
        logger.exception("企业工作流内容生成失败，使用可追溯回退内容")
    if not response:
        response = enterprise_runtime.fallback_draft(evidence, template)
    return {"draft": response}


def quality_node(state: WorkflowState) -> dict[str, Any]:
    from services import enterprise_runtime

    template = enterprise_workflow.get_template(state.get("template_id") or "")
    return {"quality_check": enterprise_runtime.evaluate_quality(template, state.get("draft", ""), state.get("retrieved", []))}


def review_node(state: WorkflowState) -> dict[str, Any]:
    return {"review": {"required": True, "reason": "enterprise_human_review"}}


NODE_BUILDERS = {
    "intake": intake_node,
    "retrieve": retrieve_node,
    "answer": generate_node,
    "draft": generate_node,
    "analyze": generate_node,
    "quality_check": quality_node,
    "human_review": review_node,
}


def build_workflow(template_id: str = "solution_proposal"):
    """按模板步骤构建 LangGraph 图；未知模板回落到「retrieve → draft → human_review」。"""
    template = enterprise_workflow.get_template(template_id)
    steps = list(template["steps"]) if template else ["intake", "retrieve", "draft", "human_review"]
    graph = StateGraph(WorkflowState)
    previous = START
    added: set[str] = set()
    for step in steps:
        builder = NODE_BUILDERS.get(step)
        if builder is None or step in added:
            continue
        graph.add_node(step, builder)
        graph.add_edge(previous, step)
        previous = step
        added.add(step)
    graph.add_edge(previous, END)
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
    template_id = run.get("template_id") or "solution_proposal"
    template = enterprise_workflow.get_template(template_id) or {}
    generation_step = template.get("generation_step") or "draft"
    enterprise_workflow.workflow_store.update_execution(
        run_id, status="running", current_step="retrieve", progress=15
    )
    try:
        result = build_workflow(template_id).invoke({
            "run_id": run_id,
            "template_id": template_id,
            "topic": run["input"].get("topic", ""),
            "department": run["input"].get("department", ""),
        })
        steps = [dict(step) for step in run["steps"]]
        for step in steps:
            step["status"] = "pending" if step["name"] == "human_review" else "completed"
        input_update: dict[str, Any] = {
            **run["input"],
            "draft": result.get("draft", ""),
            "citations": result.get("retrieved", []),
            "generation_step": generation_step,
        }
        if result.get("quality_check") is not None:
            input_update["quality_check"] = result["quality_check"]
        changes = {
            "status": "pending_review", "current_step": "human_review", "progress": 80,
            "steps": steps, "input": input_update,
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
