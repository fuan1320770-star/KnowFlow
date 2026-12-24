"""企业审核流运行时（阶段 4）：TS Temporal Workflow 的内部回调实现（不依赖 LangGraph）。

- `retrieve_for_run`：按运行所属部门 + 显式文档 ID 加载授权知识（受权限约束）；
- `draft_for_run`：按模板提示词（`TEMPLATES[template_id]["prompt"]`）仅依据授权资料生成带
  [document_id:chunk_id] 引用的结构化内容（按修订轮次幂等，LLM 不可用按模板必需章节做可追溯回退）；
- `quality_check_for_run`：对包含 `quality_check` 步骤的模板（方案提案 / 文档审查）执行确定性质量检查
  （必需章节、引用标记、最小长度），结果写入 `input.quality_check` 供人工审核查看；
- `record_awaiting`：写回等待人工审核状态（pending_review / pending_approval_round）并尽力飞书通知；
- `apply_decision`：approve/revise/reject（同 request_id 幂等、旧轮次拒绝；修订超限转失败）；
- `begin_revision` / `fail_run` / `cancel_run`：修订、失败与取消（终态幂等）。

旧 LangGraph 执行器（`enterprise_workflow_executor.py`）保留为 python 引擎回落路径，本模块不导入它。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from services import enterprise_workflow

logger = logging.getLogger(__name__)

ENGINE_PYTHON = "python"
ENGINE_TEMPORAL = "temporal"
TERMINAL_STATUSES = ("completed", "rejected", "cancelled", "failed")

DEFAULT_GENERATION_PROMPT = (
    "你是企业知识助手。只能根据给定资料回答，不能补造资料。\n"
    "输出简洁的结构化草稿，并在关键结论后保留 [document_id:chunk_id] 引用。\n"
)
CITATION_MARKER_RE = re.compile(r"\[[^\[\]\s]+:[^\[\]\s]+\]")
QUALITY_MIN_CHARS = 60


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store():
    return enterprise_workflow.workflow_store


def _admin_principal() -> Dict[str, Any]:
    return {"id": "system", "roles": ["admin"]}


def _load_run(run_id: str) -> Optional[Dict[str, Any]]:
    return _store().get_run(run_id, _admin_principal())


def _tenant_ok(run: Dict[str, Any], tenant_id: str) -> bool:
    if not tenant_id:
        return True
    return str(run.get("tenant_id") or "default") == str(tenant_id or "default")


def _error(code: str, message: str, http_status: int = 400) -> Dict[str, Any]:
    return {"error": {"code": code, "message": message, "http_status": http_status}}


def resolve_enterprise_engine(payload: Optional[Dict[str, Any]] = None) -> str:
    """企业审核流引擎：payload 显式指定 > ENTERPRISE_WORKFLOW_ENGINE（默认 python，回滚安全）。"""
    payload = payload or {}
    for candidate in (payload.get("engine"), payload.get("workflow_engine")):
        if candidate in (ENGINE_PYTHON, ENGINE_TEMPORAL):
            return str(candidate)
    env = os.getenv("ENTERPRISE_WORKFLOW_ENGINE", ENGINE_PYTHON).strip().lower()
    return ENGINE_TEMPORAL if env == ENGINE_TEMPORAL else ENGINE_PYTHON


def approval_timeout_seconds() -> int:
    try:
        return max(1, int(os.getenv("ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS", "1800")))
    except ValueError:
        return 1800


def max_revision_rounds() -> int:
    try:
        return max(1, int(os.getenv("ENTERPRISE_WORKFLOW_MAX_ROUNDS", "3")))
    except ValueError:
        return 3


def _template_for_run(run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return enterprise_workflow.get_template(str(run.get("template_id") or ""))


def _template_steps(run: Dict[str, Any]) -> List[str]:
    template = _template_for_run(run)
    if template:
        return list(template["steps"])
    return [step.get("name", "") for step in (run.get("steps") or []) if step.get("name")] or ["intake", "human_review"]


def _generation_step(run: Dict[str, Any]) -> str:
    template = _template_for_run(run)
    return str((template or {}).get("generation_step") or "draft")


def _set_step_status(steps: List[Dict[str, Any]], name: str, status: str) -> None:
    for step in steps:
        if step.get("name") == name:
            step["status"] = status


def _steps_for_review(steps: List[str]) -> List[Dict[str, str]]:
    result = []
    for name in steps:
        if name == "human_review":
            result.append({"name": name, "status": "pending"})
        else:
            result.append({"name": name, "status": "completed"})
    return result


# ── 检索 ──


def _load_authorized_knowledge(run: Dict[str, Any], topic: str, department: str) -> List[Dict[str, Any]]:
    """只加载运行所属部门与显式文档 ID 授权的知识（与旧执行器口径一致，独立实现避免导入 LangGraph）。"""
    from services.database_service import get_db_service
    from services.knowledge_service import get_knowledge_service

    input_data = run.get("input") or {}
    requested_ids = set(input_data.get("document_ids") or [])
    db = get_db_service()
    documents = db.get_documents_by_ids(list(requested_ids)) if requested_ids else db.list_ready_documents_for_retrieval()
    department = department or str(input_data.get("department") or "")
    documents = [
        document for document in documents
        if not department or not document.get("department") or document.get("department") == department
    ]
    document_ids = [document.get("id") for document in documents]
    chunks = db.get_chunks_by_documents(document_ids) if document_ids else []
    images: List[Any] = []
    for document_id in document_ids:
        images.extend(db.get_images_by_document(document_id))
    knowledge = get_knowledge_service().get_merged_knowledge_v2(documents, chunks, images, [], max_items=12)
    query_terms = set((topic or "").lower().split())
    ranked = sorted(
        (item.to_dict() for item in knowledge),
        key=lambda item: len(query_terms.intersection(set((item.get("content") or "").lower().split()))),
        reverse=True,
    )
    results = []
    for item in ranked[:8]:
        results.append({
            "document_id": str(item.get("document_id") or ""),
            "chunk_id": str(item.get("chunk_id") or ""),
            "title": str(item.get("title") or ""),
            "content": str(item.get("content") or "")[:2000],
            "score": float(item.get("relevance_score") or 0.0),
        })
    return results


def retrieve_for_run(run_id: str, *, tenant_id: str = "", topic: str = "", department: str = "") -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    topic = topic or str((run.get("input") or {}).get("topic") or run.get("name") or "")
    department = department or str((run.get("input") or {}).get("department") or "")
    try:
        results = _load_authorized_knowledge(run, topic, department)
        degraded = False
        error = ""
    except Exception as exc:  # 检索不可用：降级为空结果（与旧链 fail-open 一致，草稿给出无资料答案）
        logger.warning("企业审核流检索失败（降级为空结果）run=%s: %s", run_id, exc)
        results, degraded, error = [], True, str(exc)[:200]
    try:
        _store().update_execution(
            run_id,
            status="running" if run.get("status") in ("queued", "handoff_failed") else run.get("status"),
            current_step="retrieve",
            progress=max(int(run.get("progress") or 0), 15),
        )
    except Exception:
        logger.debug("更新企业审核流运行步骤失败 run=%s", run_id, exc_info=True)
    template = _template_for_run(run) or {}
    out: Dict[str, Any] = {
        "results": results, "degraded": degraded,
        "template_id": str(run.get("template_id") or ""),
        "generation_step": _generation_step(run),
        "quality_check_enabled": "quality_check" in list(template.get("steps") or []),
        "required_sections": [str(name) for name in (template.get("required_sections") or [])],
    }
    if error:
        out["error"] = error
    return out


# ── 生成（按模板提示词）/ 回退 / 质量检查 ──


def build_generation_prompt(
    template: Optional[Dict[str, Any]],
    topic: str,
    evidence_text: str,
    feedback: str = "",
    quality_issues: Optional[List[str]] = None,
) -> str:
    """按模板提示词拼装生成请求；不同模板使用各自的角色、输出结构与必需章节。"""
    header = str((template or {}).get("prompt") or DEFAULT_GENERATION_PROMPT).strip()
    parts = [header, f"业务请求：{topic}", f"授权资料：\n{evidence_text or '暂无授权资料'}"]
    if feedback:
        parts.append(f"审核修改意见（请逐条回应并修改）：{feedback}")
    if quality_issues:
        parts.append("上一轮质量检查发现的问题（必须一并修正）：\n- " + "\n- ".join(quality_issues))
    parts.append(
        "再次提醒：只依据授权资料，不得补造资料；引用保留 [document_id:chunk_id] 形式；"
        "只输出最终 Markdown 内容。"
    )
    return "\n\n".join(parts)


def fallback_draft(citations: List[Dict[str, Any]], template: Optional[Dict[str, Any]] = None) -> str:
    """模型不可用时的可追溯回退：按模板必需章节输出授权资料原文摘录。"""
    if not citations:
        return "当前用户权限范围内没有可验证资料，无法生成答案。"
    blocks = "\n\n".join(
        f"### {item.get('title', '知识片段')}\n{item.get('content', '')}\n"
        f"来源：[{item.get('document_id', '')}:{item.get('chunk_id', '')}]"
        for item in citations
    )
    sections = [str(name) for name in ((template or {}).get("required_sections") or [])]
    if not sections:
        return blocks
    parts = []
    for index, name in enumerate(sections):
        if index == len(sections) - 1:
            parts.append(f"## {name}\n以下为授权资料原文摘录，引用已标注。（模型不可用，结论需人工审核补充）\n\n{blocks}")
        else:
            parts.append(f"## {name}\n（模型不可用，暂无自动生成内容，请人工审核时补充）")
    return "\n\n".join(parts)


def _fallback_draft(citations: List[Dict[str, Any]], template: Optional[Dict[str, Any]] = None) -> str:
    return fallback_draft(citations, template)


def _prior_quality_issues(run: Dict[str, Any]) -> List[str]:
    input_data = run.get("input") or {}
    quality = input_data.get("quality_check") or {}
    if isinstance(quality, dict) and quality.get("status") == "needs_revision":
        return [str(item) for item in (quality.get("issues") or [])]
    return [str(item) for item in (input_data.get("quality_issues") or [])]


def _clear_quality_state(input_data: Dict[str, Any]) -> None:
    """返工重生成时清除上一轮质量检查结论，但保留问题清单供下一轮提示词修正。"""
    quality = input_data.pop("quality_check", None)
    if isinstance(quality, dict) and quality.get("issues"):
        input_data["quality_issues"] = [str(item) for item in quality["issues"]]


def _generate_draft(
    run: Dict[str, Any],
    topic: str,
    evidence_text: str,
    citations: List[Dict[str, Any]],
    feedback: str = "",
) -> Dict[str, Any]:
    template = _template_for_run(run)
    prompt = build_generation_prompt(template, topic, evidence_text, feedback=feedback, quality_issues=_prior_quality_issues(run))
    response = None
    source = "fallback"
    try:
        from services import llm_service as llm_module

        llm = llm_module.get_llm_service()
        if llm is not None:
            response = llm.chat([{"role": "user", "content": prompt}], caller="enterprise_workflow")
            if response:
                source = "llm"
    except Exception:
        logger.exception("企业审核流内容生成失败，使用可追溯回退内容")
    if not response:
        response = fallback_draft(citations, template)
    return {
        "draft": response,
        "source": source,
        "degraded": source != "llm",
        "template_id": str(run.get("template_id") or ""),
        "generation_step": _generation_step(run),
    }


def draft_for_run(
    run_id: str,
    *,
    tenant_id: str = "",
    topic: str = "",
    evidence: str = "",
    round_no: int = 0,
    feedback: str = "",
    citations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    input_data = dict(run.get("input") or {})
    drafts = dict(input_data.get("drafts") or {})
    cache_key = str(int(round_no or 0))
    if cache_key in drafts and isinstance(drafts[cache_key], dict) and drafts[cache_key].get("draft"):
        cached = drafts[cache_key]
        return {
            "draft": cached.get("draft"), "source": cached.get("source", "cache"),
            "citations": cached.get("citations") or [], "degraded": False, "cached": True,
            "generation_step": _generation_step(run),
        }
    topic = topic or str(input_data.get("topic") or run.get("name") or "")
    cite_list = citations if citations else list(input_data.get("citations") or [])
    if not evidence:
        evidence = "\n\n".join(
            f"[{item.get('document_id')}:{item.get('chunk_id')}] {item.get('title')}\n{item.get('content')}"
            for item in cite_list
        )
    result = _generate_draft(run, topic, evidence, cite_list, feedback=feedback)
    drafts[cache_key] = {"draft": result["draft"], "source": result["source"], "citations": cite_list}
    input_data["drafts"] = drafts
    input_data["draft"] = result["draft"]
    input_data["citations"] = cite_list
    # 新一轮草稿覆盖了上一轮质量检查结论与问题清单
    input_data.pop("quality_check", None)
    input_data.pop("quality_issues", None)
    steps = list(run.get("steps") or [])
    generation_step = _generation_step(run)
    _set_step_status(steps, "intake", "completed")
    _set_step_status(steps, "retrieve", "completed")
    _set_step_status(steps, generation_step, "completed")
    _store().update_execution(
        run_id,
        current_step=generation_step,
        progress=max(int(run.get("progress") or 0), 60),
        steps=steps,
        input=input_data,
    )
    return {
        "draft": result["draft"], "source": result["source"], "citations": cite_list,
        "degraded": result["degraded"], "template_id": result["template_id"],
        "generation_step": generation_step,
    }


def evaluate_quality(template: Optional[Dict[str, Any]], draft: str, citations: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """确定性质量检查：必需章节、引用标记、最小长度。无 `quality_check` 步骤的模板返回 skipped。"""
    template = template or {}
    template_id = str(template.get("id") or "")
    steps = list(template.get("steps") or [])
    if "quality_check" not in steps:
        return {"template_id": template_id, "status": "skipped", "skipped": True, "checks": [], "issues": []}
    text = str(draft or "")
    required = [str(name) for name in (template.get("required_sections") or [])]
    headings = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
    missing = [name for name in required if name.lower() not in headings.lower()]
    marker_count = len(CITATION_MARKER_RE.findall(text))
    checks = [
        {
            "name": "required_sections",
            "passed": not missing,
            "detail": ("缺少必需章节：" + "、".join(missing)) if missing else "必需章节齐全（" + "、".join(required) + "）",
        },
        {
            "name": "citations",
            "passed": bool(marker_count) if citations else True,
            "detail": (
                (f"引用标记 {marker_count} 处" if marker_count else "草稿未标注任何 [document_id:chunk_id] 引用")
                if citations else "没有授权资料可引用"
            ),
        },
        {
            "name": "length",
            "passed": len(text.strip()) >= QUALITY_MIN_CHARS,
            "detail": f"正文 {len(text.strip())} 字符（至少 {QUALITY_MIN_CHARS}）",
        },
    ]
    issues = [f"{check['name']}：{check['detail']}" for check in checks if not check["passed"]]
    return {
        "template_id": template_id,
        "status": "passed" if not issues else "needs_revision",
        "skipped": False,
        "checks": checks,
        "issues": issues,
        "issue_count": len(issues),
        "checked_at": _now(),
    }


def quality_check_for_run(
    run_id: str,
    *,
    tenant_id: str = "",
    draft: str = "",
    citations: Optional[List[Dict[str, Any]]] = None,
    round_no: int = 0,
    revision_round: int = 0,
) -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    if run.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "ignored": True, "status": run.get("status")}
    template = _template_for_run(run)
    input_data = dict(run.get("input") or {})
    cite_list = citations if citations else list(input_data.get("citations") or [])
    text = draft or str(input_data.get("draft") or "")
    result = evaluate_quality(template, text, cite_list)
    if result.get("skipped"):
        return result
    input_data["quality_check"] = result
    steps = list(run.get("steps") or [])
    _set_step_status(steps, "intake", "completed")
    _set_step_status(steps, "retrieve", "completed")
    _set_step_status(steps, _generation_step(run), "completed")
    _set_step_status(steps, "quality_check", "completed")
    _store().update_execution(
        run_id,
        current_step="quality_check",
        progress=max(int(run.get("progress") or 0), 70),
        steps=steps,
        input=input_data,
    )
    return {**result, "ok": True, "round": int(round_no or 0), "revision_round": int(revision_round or 0)}


# ── 等待审核 / 通知 ──


def _notify_review(run: Dict[str, Any]) -> None:
    target = (run.get("input") or {}).get("feishu_chat_id") or (run.get("input") or {}).get("notify_target")
    if not target:
        return
    try:
        from routes.feishu_routes import _send_card, _md_element

        _send_card(
            target,
            f"企业工作流待审核：{run['name']}",
            [_md_element(f"**流程**：{run['template_name']}\n**实例**：`{run['id']}`\n\n{(run.get('input') or {}).get('topic', '')}")],
            header_color="orange",
        )
    except Exception:
        logger.exception("飞书工作流审核通知失败: %s", run.get("id"))


def record_awaiting(
    run_id: str,
    *,
    tenant_id: str = "",
    round_no: int = 0,
    revision_round: int = 0,
    draft: str = "",
    citations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    if run.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "ignored": True, "status": run.get("status")}
    now = _now()
    input_data = dict(run.get("input") or {})
    if draft:
        input_data["draft"] = draft
        drafts = dict(input_data.get("drafts") or {})
        drafts[str(int(revision_round or 0))] = {"draft": draft, "source": "awaiting", "citations": citations or []}
        input_data["drafts"] = drafts
    if citations is not None:
        input_data["citations"] = citations
    events = list(run.get("events") or [])
    events.append({"type": "awaiting_review", "at": now, "actor": "system", "round": int(round_no or 0), "revision_round": int(revision_round or 0)})
    updated = _store().update_execution(
        run_id,
        status="pending_review",
        current_step="human_review",
        progress=80,
        pending_approval_round=int(round_no or 0),
        revision_round=int(revision_round or 0),
        steps=_steps_for_review(_template_steps(run)),
        input=input_data,
        events=events,
    )
    _notify_review(updated)
    return {"ok": True, "run": updated}


# ── 审批决策 ──


def _decision_status(run: Dict[str, Any]) -> str:
    status = str(run.get("status") or "")
    approval = run.get("approval") or {}
    action = approval.get("action")
    if action == "approve":
        return "completed"
    if action == "reject":
        return "rejected"
    if action == "revise":
        return "revision_exhausted" if status == "failed" else "revising"
    return status


def apply_decision(
    run_id: str,
    *,
    tenant_id: str = "",
    round_no: int = 0,
    action: str = "",
    comment: str = "",
    actor: str = "",
    request_id: str = "",
) -> Dict[str, Any]:
    if action not in ("approve", "revise", "reject"):
        return _error("invalid_action", "action must be approve, revise or reject", 400)
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    approval = run.get("approval") or {}
    if request_id and approval and str(approval.get("request_id") or "") == str(request_id):
        return {"status": _decision_status(run), "duplicate": True}
    if run.get("status") != "pending_review":
        return _error("not_awaiting_review", "workflow run is not awaiting review", 409)
    pending_round = int(run.get("pending_approval_round") or 0)
    if round_no and pending_round and int(round_no) != pending_round:
        return _error("stale_round", f"approval round mismatch: current={pending_round}", 409)
    now = _now()
    events = list(run.get("events") or [])
    events.append({"type": action, "at": now, "actor": actor or "anonymous", "comment": comment, "request_id": request_id, "round": int(round_no or pending_round or 0)})
    steps = list(run.get("steps") or [])
    approval_record = {
        "action": action,
        "comment": comment,
        "actor": actor or "anonymous",
        "at": now,
        "request_id": request_id,
        "round": int(round_no or pending_round or 0),
    }
    changes: Dict[str, Any] = {
        "approval": approval_record,
        "events": events,
        "pending_approval_round": 0,
        "approval_round": int(round_no or pending_round or 0),
    }
    if action == "approve":
        for step in steps:
            if step.get("name") == "human_review":
                step["status"] = "completed"
        changes.update(status="completed", current_step="completed", progress=100, steps=steps)
        updated = _store().update_execution(run_id, **changes)
        return {"status": "completed", "run": updated}
    if action == "reject":
        changes.update(status="rejected", current_step="human_review", progress=80, steps=steps)
        updated = _store().update_execution(run_id, **changes)
        return {"status": "rejected", "run": updated}
    # revise：进入新修订轮次；超过上限转失败
    revision_round = int(run.get("revision_round") or 0)
    if revision_round >= max_revision_rounds():
        changes.update(status="failed", current_step="failed", progress=60, steps=steps,
                       input={**(run.get("input") or {}), "error": "revision limit reached"})
        updated = _store().update_execution(run_id, **changes)
        return {"status": "revision_exhausted", "run": updated}
    generation_step = _generation_step(run)
    for step in steps:
        if step.get("name") == generation_step:
            step["status"] = "running"
        elif step.get("name") == "human_review":
            step["status"] = "pending"
        elif step.get("name") in ("intake", "retrieve"):
            step["status"] = "completed"
        else:
            step["status"] = "pending"
    revision_input = {**(run.get("input") or {})}
    _clear_quality_state(revision_input)
    changes.update(
        status="running", current_step=generation_step, progress=60, steps=steps,
        revision_round=revision_round + 1,
        input=revision_input,
    )
    updated = _store().update_execution(run_id, **changes)
    return {"status": "revising", "revision_round": revision_round + 1, "run": updated}


def begin_revision(run_id: str, *, tenant_id: str = "", revision_round: int = 0, comment: str = "") -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    if run.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "ignored": True, "status": run.get("status")}
    steps = list(run.get("steps") or [])
    generation_step = _generation_step(run)
    for step in steps:
        if step.get("name") == generation_step:
            step["status"] = "running"
        elif step.get("name") == "intake":
            step["status"] = "completed"
        elif step.get("name") != "human_review":
            step["status"] = "pending"
    events = list(run.get("events") or [])
    events.append({"type": "revision_started", "at": _now(), "actor": "system", "round": int(revision_round or 0), "comment": comment or ""})
    updated = _store().update_execution(
        run_id,
        status="running",
        current_step=generation_step,
        progress=60,
        revision_round=int(revision_round or run.get("revision_round") or 0),
        steps=steps,
        events=events,
        input=(lambda data: (_clear_quality_state(data), data)[1])({**(run.get("input") or {})}),
    )
    return {"ok": True, "run": updated}


def fail_run(run_id: str, *, tenant_id: str = "", error: str = "", detail: str = "", draft: str = "", citations: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    if run.get("status") in ("completed", "rejected", "cancelled"):
        return {"ok": True, "ignored": True, "status": run.get("status")}
    input_data = dict(run.get("input") or {})
    input_data["error"] = str(error or detail or "")[:500]
    if draft:
        input_data["draft"] = draft
    if citations is not None:
        input_data["citations"] = citations
    events = list(run.get("events") or [])
    events.append({"type": "failed", "at": _now(), "actor": "system", "error": str(error or "")[:500], "detail": detail or ""})
    updated = _store().update_execution(
        run_id,
        status="failed",
        current_step="failed",
        progress=0,
        pending_approval_round=0,
        input=input_data,
        events=events,
    )
    return {"ok": True, "run": updated}


def cancel_run(run_id: str, *, tenant_id: str = "", actor: str = "system", detail: str = "") -> Dict[str, Any]:
    run = _load_run(run_id)
    if not run:
        return _error("run_not_found", "workflow run not found", 404)
    if not _tenant_ok(run, tenant_id):
        return _error("tenant_denied", "run tenant mismatch", 403)
    if run.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "ignored": True, "status": run.get("status"), "run": run}
    events = list(run.get("events") or [])
    events.append({"type": "cancelled", "at": _now(), "actor": actor or "system", "detail": detail or ""})
    updated = _store().update_execution(
        run_id,
        status="cancelled",
        current_step="cancelled",
        pending_approval_round=0,
        events=events,
    )
    return {"ok": True, "run": updated}
