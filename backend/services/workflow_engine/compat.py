"""兼容 Activity 执行入口（Python 现有生成步骤，供 TS 通过内部接口调用）。

方案 §8.3 阶段 1：首期试点由 TS 编排博客链路并实现章节写作与工具分派；其余生成步骤暂经兼容 Activity
调用 Python 现有步骤：
- `plan_outline`     复用 Python Planner 的大纲生成（确定性兜底：按 topic 生成结构大纲）
- `rag_retrieve`     版本化检索接口（受权限约束的结果与引用）
- `write_section`    章节写作（由 Python WriterAgent 或 LLM 现有步骤执行；无 LLM 时确定性兜底）
- `assemble`         组装落库（history 记录按 task_id 幂等）

所有步骤以 (task_id, logical_step_id) 幂等：重复调用返回已持久化结果（见 workflow_step_results）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

RAG_INTERFACE_VERSION = "rag/v1"

_STEP_RESULTS_SQL = """
CREATE TABLE IF NOT EXISTS workflow_step_results (
    task_id TEXT NOT NULL,
    logical_step_id TEXT NOT NULL,
    step_type TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, logical_step_id)
);
"""


def _ensure_step_schema(conn) -> None:
    from services.db.dialect import apply_ddl, get_dialect

    apply_ddl(conn, _STEP_RESULTS_SQL, get_dialect())


def _step_db_scope():
    """步骤结果与工作流/任务表同库（SQLite: task_queue.db；MySQL: 主库）。"""
    from services.db.connection import connection_scope
    from .store import default_workflow_db_path

    return connection_scope(default_workflow_db_path())


def get_step_result(task_id: str, logical_step_id: str) -> Optional[Dict[str, Any]]:
    try:
        with _step_db_scope() as conn:
            _ensure_step_schema(conn)
            row = conn.execute(
                "SELECT result_json FROM workflow_step_results WHERE task_id = ? AND logical_step_id = ?",
                (task_id, logical_step_id),
            ).fetchone()
        if not row:
            return None
        return json.loads(row["result_json"] or "{}")
    except Exception:
        return None


def save_step_result(task_id: str, logical_step_id: str, step_type: str, result: Dict[str, Any]) -> None:
    try:
        with _step_db_scope() as conn:
            _ensure_step_schema(conn)
            conn.execute(
                "INSERT OR IGNORE INTO workflow_step_results (task_id, logical_step_id, step_type, result_json) "
                "VALUES (?, ?, ?, ?)",
                (task_id, logical_step_id, step_type, json.dumps(result, ensure_ascii=False, default=str)),
            )
    except Exception:
        logger.debug("保存步骤结果失败 task=%s step=%s", task_id, logical_step_id, exc_info=True)


def step_idempotent(task_id: str, logical_step_id: str, step_type: str, fn) -> Dict[str, Any]:
    """步骤幂等：已持久化结果直接复用（TS Activity 成功后回报失败时的重试）。"""
    cached = get_step_result(task_id, logical_step_id)
    if cached is not None:
        return cached
    result = fn()
    save_step_result(task_id, logical_step_id, step_type, result)
    return result


# ── 大纲（兼容 Activity）──

def plan_outline(task_id: str, topic: str, article_type: str = "tutorial", target_length: str = "medium") -> Dict[str, Any]:
    def _do():
        # 优先复用 Python 现有 Planner（LLM）；不可用时按契约生成确定性大纲
        try:
            outline = _try_python_planner(topic, article_type, target_length)
            if outline:
                return {"outline": outline}
        except Exception as exc:
            logger.debug("Python Planner 不可用，使用确定性大纲: %s", exc)
        return {"outline": _deterministic_outline(topic, article_type, target_length)}

    return step_idempotent(task_id, "outline", "plan_outline", _do)


def _try_python_planner(topic: str, article_type: str, target_length: str) -> Optional[Dict[str, Any]]:
    from services import get_llm_service

    llm = get_llm_service()
    if llm is None:
        return None
    prompt = (
        "你是技术博客大纲规划师。只返回 JSON：{\"title\": \"...\", \"sections\": [{\"id\": \"s1\", "
        "\"title\": \"...\", \"content_outline\": \"...\", \"target_words\": 400}]}。\n"
        f"主题：{topic}\n文章类型：{article_type}\n目标长度：{target_length}\n"
        "章节数：mini=1，short=3，medium=4，long=6。"
    )
    try:
        raw = llm.chat([{"role": "user", "content": prompt}], response_format={"type": "json_object"}, caller="workflow_ts_outline")
    except Exception:
        return None
    if not raw:
        return None
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict) or not data.get("sections"):
        return None
    sections = []
    for idx, item in enumerate(data["sections"]):
        if not isinstance(item, dict):
            continue
        sections.append({
            "id": str(item.get("id") or f"s{idx + 1}"),
            "title": str(item.get("title") or f"章节 {idx + 1}"),
            "content_outline": str(item.get("content_outline") or item.get("content") or ""),
            "target_words": int(item.get("target_words") or 400),
        })
    if not sections:
        return None
    return {"title": str(data.get("title") or topic), "sections": sections}


def _deterministic_outline(topic: str, article_type: str, target_length: str) -> Dict[str, Any]:
    count = {"mini": 1, "short": 3, "medium": 4, "long": 6}.get(target_length or "medium", 4)
    templates = {
        1: ["核心要点"],
        3: ["背景与问题", "核心原理与实现", "实践与总结"],
        4: ["背景与问题", "核心概念", "实现与示例", "实践与总结"],
        6: ["背景与问题", "核心概念", "架构设计", "实现细节", "实践与示例", "总结与展望"],
    }
    titles = templates.get(count, templates[4])
    sections = [
        {"id": f"s{i + 1}", "title": f"{topic}：{t}", "content_outline": f"围绕「{t}」展开，结合资料形成引用", "target_words": 400}
        for i, t in enumerate(titles)
    ]
    return {"title": topic or "未命名主题", "sections": sections}


# ── 检索（版本化 Python RAG 接口）──

def rag_retrieve(task_id: str, tenant_id: str, user_id: str, query: str, top_k: int = 6,
                 workspace_id: str = "") -> Dict[str, Any]:
    """受权限约束的检索：principal 从持久化任务映射恢复（服务端解析，不信任调用方传入的身份）。"""
    principal = _principal_for(task_id, tenant_id, user_id, workspace_id)
    try:
        from services.retrieval_pipeline_service import get_retrieval_pipeline_service

        resp = get_retrieval_pipeline_service().retrieve(
            query,
            principal,
            top_k=top_k,
            options={"generate_answer": False},
        )
        results = []
        for item in (resp.get("results") or [])[:top_k]:
            results.append({
                "chunk_id": str(item.get("chunk_id") or item.get("id") or ""),
                "document_id": str(item.get("document_id") or ""),
                "title": str(item.get("title") or item.get("document_name") or ""),
                "content": str(item.get("content") or item.get("text") or "")[:2000],
                "score": float(item.get("rrf_score") or item.get("score") or 0.0),
            })
        return {
            "interface_version": RAG_INTERFACE_VERSION,
            "results": results,
            "no_answer": bool(resp.get("no_answer", not results)),
        }
    except Exception as exc:
        logger.warning("RAG 检索失败（降级为空结果）: %s", exc)
        return {"interface_version": RAG_INTERFACE_VERSION, "results": [], "no_answer": True, "degraded": True}


def _principal_for(task_id: str, tenant_id: str, user_id: str, workspace_id: str = "") -> Dict[str, Any]:
    """从持久化任务映射恢复业务身份（方案 §5：内部回调经服务身份认证，按持久化映射恢复业务身份并校验步骤）。"""
    from .store import WorkflowStore

    mapping = WorkflowStore().get_map(task_id) if task_id else None
    if mapping:
        tenant_id = mapping.get("tenant_id") or tenant_id
        user_id = mapping.get("owner_id") or user_id
        workspace_id = mapping.get("workspace_id") or workspace_id
    role_ids: List[str] = []
    group_ids: List[str] = []
    try:
        from services.auth.quotas import get_user_quota_service

        role_ids = get_user_quota_service().roles_for(user_id) or []
    except Exception:
        pass
    return {
        "tenant_id": tenant_id or "default",
        "user_id": user_id or "anonymous",
        "role_ids": role_ids,
        "group_ids": group_ids,
        "workspace_id": workspace_id,
    }


# ── 章节写作（兼容 Activity）──

def write_section(task_id: str, section_id: str, title: str, outline: str = "", citations: str = "",
                  topic: str = "", article_type: str = "tutorial") -> Dict[str, Any]:
    logical = f"section:{section_id}:write"

    def _do():
        markdown = None
        # 1) 优先复用 Python LLM（与旧链 WriterAgent 等价的章节写作调用）
        try:
            from services import get_llm_service

            llm = get_llm_service()
            if llm is not None:
                prompt = (
                    f"请撰写技术博客《{topic or '文章'}》的一节：{title}。\n"
                    f"文章类型：{article_type}\n本节大纲：{outline or title}\n"
                    f"可用引用资料：\n{citations or '（无）'}\n\n"
                    "要求：使用 Markdown，保留 [chunk_id] 形式的引用标注，只输出本章节正文，不要重复一级标题。"
                )
                markdown = llm.chat([{"role": "user", "content": prompt}], caller="workflow_ts_write_section")
        except Exception as exc:
            logger.debug("LLM 写作不可用，使用确定性兜底: %s", exc)
        if not markdown:
            cited = re.findall(r"\[([A-Za-z0-9_\-]+)\]", citations or "")
            cite_line = "、".join(cited[:5]) if cited else "（无可用引用）"
            markdown = (
                f"## {title}\n\n"
                f"本节围绕「{outline or title}」展开。引用来源：{cite_line}。\n\n"
                f"- 关键点一：结合资料说明 {title} 的背景与问题。\n"
                f"- 关键点二：给出可验证的实现思路与示例。\n"
            )
        return {
            "section_id": section_id,
            "title": title,
            "markdown": markdown,
            "word_count": len(re.sub(r"\s+", "", markdown)),
        }

    return step_idempotent(task_id, logical, "write_section", _do)


# ── 组装（兼容 Activity）──

def assemble(task_id: str, result: Dict[str, Any], user_id: str = "", topic: str = "") -> Dict[str, Any]:
    def _do():
        result_ref = str(result.get("result_ref") or task_id)
        try:
            from services.database_service import get_db_service

            db = get_db_service()
            existing = db.get_history(result_ref, user_id=None)
            if existing is None:
                outline = result.get("outline")
                citations = result.get("citations")
                db.save_history(
                    history_id=result_ref,
                    topic=str(result.get("topic") or topic or task_id),
                    article_type=str(result.get("article_type") or "tutorial"),
                    target_length=str(result.get("target_length") or "medium"),
                    markdown_content=str(result.get("markdown_content") or ""),
                    outline=json.dumps(outline, ensure_ascii=False) if outline is not None else "",
                    sections_count=int(result.get("sections_count") or 0),
                    code_blocks_count=int(result.get("code_blocks_count") or 0),
                    images_count=int(result.get("images_count") or 0),
                    citations=json.dumps(citations, ensure_ascii=False) if citations is not None else "",
                    user_id=user_id or None,
                )
        except Exception as exc:
            logger.warning("组装落库失败 task=%s: %s", task_id, exc)
            raise
        return {"result_ref": result_ref, "history_id": result_ref}

    return step_idempotent(task_id, "assemble", "assemble", _do)
