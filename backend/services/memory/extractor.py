"""
记忆抽取器（阶段 G，§2.8.3）：任务完成后从任务摘要中抽取用户偏好/约束/主题事实。

- LLM 结构化抽取（Jinja 模板 `infrastructure/prompts/memory/extract_facts.j2`），输出 JSON 数组；
- 决策：confidence >= min_confidence → active；>= candidate_min_confidence → candidate（不注入）；
  否则丢弃；content_hash 精确去重；同 subject 且向量相似度 >= merge_similarity → 合并（旧标 superseded）；
- 每次抽取写 `memory_extract_runs`（可审计、可按 source_task_id 回滚）。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from services.memory.config import MemorySettings, content_hash, normalize_content
from services.memory.repository import (
    FACT_STATUS_ACTIVE,
    FACT_STATUS_CANDIDATE,
    FACT_STATUS_SUPERSEDED,
    MemoryRepository,
)
from services.memory.vector_index import _cosine, _embed_text

logger = logging.getLogger(__name__)

PROMPT_VERSION = "extract_facts.v1"
ALLOWED_CATEGORIES = {"preference", "behavior", "topic", "style", "quality", "constraint"}


@dataclass
class ExtractionResult:
    run_id: str
    candidates: int = 0
    accepted: int = 0
    merged: int = 0
    rejected: int = 0
    fact_ids: List[str] = field(default_factory=list)
    error: Optional[str] = None


def build_task_summary(task_info: Dict[str, Any], max_chars: int = 2000) -> str:
    """把完成任务的结构化信息压成 ≤ ~2k tokens 的摘要（标题/类型/受众/长度/评审/大纲标题）。"""
    lines: List[str] = []
    topic = str(task_info.get("topic") or "").strip()
    if topic:
        lines.append(f"主题: {topic}")
    for key, label in (
        ("article_type", "文章类型"),
        ("target_audience", "目标受众"),
        ("target_length", "目标长度"),
        ("image_style", "配图风格"),
        ("review_score", "评审分数"),
    ):
        value = task_info.get(key)
        if value not in (None, ""):
            lines.append(f"{label}: {value}")
    outline = task_info.get("outline")
    section_titles = task_info.get("section_titles")
    if not section_titles and isinstance(outline, dict):
        section_titles = [s.get("title", "") for s in (outline.get("sections") or []) if isinstance(s, dict)]
    if section_titles:
        lines.append("章节: " + " / ".join(str(t) for t in section_titles[:12]))
    feedback = task_info.get("feedback") or task_info.get("user_feedback")
    if feedback:
        lines.append(f"用户反馈: {str(feedback)[:300]}")
    text = "\n".join(lines)
    return text[:max_chars]


def render_extract_prompt(summary: str, existing_facts: Optional[List[str]] = None) -> str:
    """渲染抽取 prompt；模板缺失时回退内置模板（保证不依赖目录结构测试可跑）。"""
    try:
        from infrastructure.prompts.prompt_manager import get_prompt_manager

        return get_prompt_manager().render(
            "memory/extract_facts",
            summary=summary,
            existing_facts=existing_facts or [],
        )
    except Exception:
        existing = "\n".join(f"- {f}" for f in (existing_facts or [])[:30])
        return (
            "你是用户画像抽取助手。根据下面的任务摘要，抽取关于用户的长期偏好/约束/写作风格/常写主题。\n"
            "只输出一个 JSON 数组，每项形如 "
            '{"subject": "...", "content": "...", "category": "preference|behavior|topic|style|quality|constraint", '
            '"confidence": 0.0-1.0, "evidence": "..."}。\n'
            "没有可抽取的内容时输出 []。不要输出解释或 Markdown 代码块。\n\n"
            f"已有事实（避免重复）:\n{existing or '（无）'}\n\n"
            f"任务摘要:\n{summary}\n"
        )


def parse_fact_candidates(raw: str) -> List[Dict[str, Any]]:
    """从 LLM 输出解析 JSON 数组；容忍 ```json 代码块与前后杂文本。"""
    if not raw:
        return []
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        content = normalize_content(str(item.get("content") or ""))
        if not content:
            continue
        try:
            confidence = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        category = str(item.get("category") or "behavior").lower()
        if category not in ALLOWED_CATEGORIES:
            category = "behavior"
        out.append({
            "subject": normalize_content(str(item.get("subject") or ""))[:120],
            "content": content[:500],
            "category": category,
            "confidence": max(0.0, min(1.0, confidence)),
            "evidence": str(item.get("evidence") or "")[:300],
        })
    return out


class MemoryExtractor:
    """把任务摘要 → 记忆事实（写 MySQL + Outbox + 审计）。"""

    def __init__(
        self,
        repository: MemoryRepository,
        settings: Optional[MemorySettings] = None,
        llm_call: Optional[Callable[[str], Optional[str]]] = None,
        embed_fn: Optional[Callable[[str], List[float]]] = None,
        model_name: str = "default",
    ):
        self.repository = repository
        self.settings = settings or repository.settings
        self._llm_call = llm_call
        self._embed_fn = embed_fn or _embed_text
        self.model_name = model_name

    # ── LLM 调用 ──

    def _call_llm(self, prompt: str) -> Optional[str]:
        if self._llm_call is not None:
            return self._llm_call(prompt)
        try:
            from services.llm_service import get_llm_service
            llm = get_llm_service()
            if llm is None:
                return None
            return llm.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.2,
                caller="memory_extract",
                tier="fast",
            )
        except Exception as exc:
            logger.warning("记忆抽取 LLM 调用失败: %s", exc)
            return None

    def extract_from_task(self, task_id: str, user_id: str, task_info: Dict[str, Any]) -> ExtractionResult:
        """抽取并落库；任何异常写入 memory_extract_runs.error 后返回（不向外抛）。"""
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        result = ExtractionResult(run_id=run_id)
        summary = build_task_summary(task_info)
        if not summary.strip():
            result.error = "empty summary"
            self.repository.record_extract_run(
                run_id, task_id, user_id, self.model_name, PROMPT_VERSION,
                0, 0, 0, 0, error="empty summary",
            )
            return result
        try:
            existing = [f.get("content", "") for f in self.repository.list_facts(user_id, limit=50)]
            prompt = render_extract_prompt(summary, existing)
            raw = self._call_llm(prompt) or ""
            candidates = parse_fact_candidates(raw)
            result.candidates = len(candidates)
            applied = self.apply_candidates(user_id, candidates, source_task_id=task_id)
            result.accepted = applied["accepted"]
            result.merged = applied["merged"]
            result.rejected = applied["rejected"]
            result.fact_ids = applied["fact_ids"]
            self.repository.evict_if_needed(user_id)
            self.repository.record_extract_run(
                run_id, task_id, user_id, self.model_name, PROMPT_VERSION,
                result.candidates, result.accepted, result.merged, result.rejected,
                raw_response=raw,
            )
        except Exception as exc:
            logger.warning("记忆抽取失败 task=%s: %s", task_id, exc)
            result.error = str(exc)
            try:
                self.repository.record_extract_run(
                    run_id, task_id, user_id, self.model_name, PROMPT_VERSION,
                    result.candidates, result.accepted, result.merged, result.rejected,
                    error=str(exc),
                )
            except Exception:
                pass
        return result

    # ── 决策逻辑（不依赖 LLM，便于单测） ──

    def apply_candidates(
        self, user_id: str, candidates: List[Dict[str, Any]], source_task_id: Optional[str] = None
    ) -> Dict[str, Any]:
        accepted = merged = rejected = 0
        fact_ids: List[str] = []
        for cand in candidates:
            content = normalize_content(str(cand.get("content") or ""))
            confidence = float(cand.get("confidence") or 0.0)
            if not content or confidence < self.settings.candidate_min_confidence:
                rejected += 1
                continue
            status = FACT_STATUS_ACTIVE if confidence >= self.settings.min_confidence else FACT_STATUS_CANDIDATE

            # 1) 精确去重
            existing = self.repository.find_by_hash(user_id, content)
            if existing is not None:
                if existing.get("status") == status:
                    fact_ids.append(existing["id"])
                    rejected += 1  # 重复：不计入 accepted
                    continue
                # 候选升级为 active（置信度提高）
                if status == FACT_STATUS_ACTIVE and existing.get("status") == FACT_STATUS_CANDIDATE:
                    self.repository.approve_fact(user_id, existing["id"])
                fact_ids.append(existing["id"])
                accepted += 1
                continue

            # 2) 同 subject 语义合并/冲突覆盖
            merged_into = self._find_merge_target(user_id, cand)
            if merged_into is not None:
                old = merged_into
                if content == normalize_content(old.get("content") or ""):
                    fact_ids.append(old["id"])
                    rejected += 1
                    continue
                # 合并：保留一条 updated 事实，旧事实标 superseded
                new_id, _created = self.repository.add_fact(
                    user_id,
                    content,
                    category=cand.get("category") or old.get("category") or "behavior",
                    confidence=max(confidence, float(old.get("confidence") or 0.0)),
                    source=f"task:{source_task_id}" if source_task_id else "extract",
                    subject=cand.get("subject") or old.get("subject") or "",
                    evidence=str(cand.get("evidence") or ""),
                    status=status,
                    source_task_id=source_task_id,
                )
                self.repository.update_fact_status(user_id, old["id"], FACT_STATUS_SUPERSEDED, superseded_by=new_id)
                fact_ids.append(new_id)
                merged += 1
                continue

            # 3) 新事实
            fid, created = self.repository.add_fact(
                user_id,
                content,
                category=cand.get("category") or "behavior",
                confidence=confidence,
                source=f"task:{source_task_id}" if source_task_id else "extract",
                subject=str(cand.get("subject") or ""),
                evidence=str(cand.get("evidence") or ""),
                status=status,
                source_task_id=source_task_id,
            )
            fact_ids.append(fid)
            if created:
                accepted += 1
            else:
                rejected += 1
        return {"accepted": accepted, "merged": merged, "rejected": rejected, "fact_ids": fact_ids}

    def _find_merge_target(self, user_id: str, cand: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        subject = normalize_content(str(cand.get("subject") or "")).lower()
        content = str(cand.get("content") or "")
        if not subject:
            return None
        try:
            same_subject = [
                f for f in self.repository.list_facts(user_id, limit=500)
                if normalize_content(str(f.get("subject") or "")).lower() == subject
            ]
        except Exception:
            return None
        if not same_subject:
            return None
        new_vec = self._embed_fn(content)
        target = None
        for fact in same_subject:
            if fact.get("category") != cand.get("category"):
                continue
            old_vec = self._embed_fn(str(fact.get("content") or ""))
            if _cosine(new_vec, old_vec) >= self.settings.merge_similarity:
                target = fact
                break
        return target
