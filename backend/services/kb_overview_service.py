"""知识库 AI 概览与结论出处。

- `generate_document_overview`：从 markdown 提取章节要点；有可用 LLM 时生成摘要式概览，
  否则退化为确定性的结构化提取（标题 + 小节要点句）。结果以 JSON 字符串存入
  `documents.ai_overview`，同时刷新 `overview_generated_at`。
- `compute_conclusion_citations`：对文档分块与标题/摘要做 embedding 相似度，返回
  「结论出处」引用列表（段落序号、章节路径、正文片段、相似度）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MAX_OVERVIEW_SECTIONS = 8
MAX_POINTS_PER_SECTION = 3
EXCERPT_LENGTH = 240


def _clean_markdown(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^[#>*\-|]+\s*", "", text, flags=re.M)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _split_sentences(text: str) -> List[str]:
    # 只在中文句末标点或「句点+空白」处切句，避免把 "2.0"、"1." 这类编号切开
    parts = re.split(r"(?<=[。！？!?；;])|(?<=\.)\s+|\n+", text)
    return [p.strip() for p in parts if len(p.strip()) >= 8]


def extract_sections_from_markdown(markdown: str, title: str = "") -> List[Dict[str, Any]]:
    """解析 markdown 标题层级，得到 [{title, points}] 结构。"""
    lines = (markdown or "").splitlines()
    sections: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    body: List[str] = []
    in_code = False

    def flush():
        nonlocal body
        if current is None:
            return
        text = _clean_markdown(" ".join(body))
        sentences = _split_sentences(text)
        current["points"] = [s[:200] for s in sentences[:MAX_POINTS_PER_SECTION]]
        if not current["points"] and text:
            current["points"] = [text[:200]]
        body = []

    for raw in lines:
        line = raw.rstrip()
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        heading = re.match(r"^(#{1,4})\s+(.+?)\s*#*\s*$", line)
        # 本地 PDF 提取会插入「第 N 页」页码标题，不作为概览章节分段依据（正文仍归入当前章节）
        if heading and re.fullmatch(r"第\s*\d+\s*页", heading.group(2).strip()):
            continue
        if heading:
            flush()
            if current is not None:
                sections.append(current)
                if len(sections) >= MAX_OVERVIEW_SECTIONS:
                    break
            level_text = heading.group(2).strip()
            if not title:
                title = level_text
            current = {"title": level_text[:80], "level": len(heading.group(1)), "points": []}
            continue
        if current is not None and line.strip():
            body.append(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line.strip()))
    if current is not None and len(sections) < MAX_OVERVIEW_SECTIONS:
        flush()
        sections.append(current)

    # 一级标题通常是文档标题：其正文并到 headline，不作为章节展示
    if sections and sections[0].get("level") == 1:
        lead = sections[0]
        sections = sections[1:]
        if lead.get("points"):
            lead_points = lead["points"]
        else:
            lead_points = []
    else:
        lead_points = []
    result = [{"title": s["title"], "points": s["points"]} for s in sections if s.get("title") or s.get("points")]
    if lead_points and result:
        result.insert(0, {"title": "文档简介", "points": lead_points})
    return result


def _page_bucket_sections(markdown: str, max_buckets: int = 5) -> List[Dict[str, Any]]:
    """为只有「第 N 页」页码标题的文档（本地 PDF 提取）按页分组生成概览小节。"""
    parts = re.split(r"^##\s+第\s*(\d+)\s*页\s*$", markdown or "", flags=re.M)
    if len(parts) < 3:
        return []
    pages: List[tuple] = []
    for i in range(1, len(parts) - 1, 2):
        pages.append((int(parts[i]), parts[i + 1].strip()))
    if not pages:
        return []
    bucket_size = max(1, (len(pages) + max_buckets - 1) // max_buckets)
    # 页眉/页脚等每页重复出现的句子不算要点
    page_sentence_sets = [set(_split_sentences(_clean_markdown(p[1]))) for p in pages]
    boilerplate = set.intersection(*page_sentence_sets) if len(page_sentence_sets) > 1 else set()
    sections: List[Dict[str, Any]] = []
    for start in range(0, len(pages), bucket_size):
        bucket = pages[start:start + bucket_size]
        text = _clean_markdown(" ".join(p[1] for p in bucket))
        sentences = [s for s in _split_sentences(text) if s not in boilerplate and len(s) >= 20]
        sentences.sort(key=len, reverse=True)
        sentences = sentences[:MAX_POINTS_PER_SECTION]
        first_page, last_page = bucket[0][0], bucket[-1][0]
        title = f"第 {first_page} 页" if first_page == last_page else f"第 {first_page}–{last_page} 页"
        if sentences:
            sections.append({"title": title, "points": [s[:200] for s in sentences]})
    return sections


def _structured_from_markdown(markdown: str, title: str) -> Dict[str, Any]:
    sections = extract_sections_from_markdown(markdown, title)
    first_lines = _split_sentences(_clean_markdown(markdown)[:1200])
    headline = first_lines[0][:260] if first_lines else ""
    if len(sections) <= 1:
        page_sections = _page_bucket_sections(markdown)
        if page_sections:
            sections = page_sections
    return {
        "headline": headline,
        "sections": sections or ([{"title": "文档要点", "points": first_lines[:MAX_POINTS_PER_SECTION]}] if first_lines else []),
        "generated_by": "auto",
        "paragraph_count": max(1, (markdown or "").count("\n\n") + 1),
    }


def _llm_overview(markdown: str, filename: str, llm_service) -> Optional[Dict[str, Any]]:
    try:
        if not llm_service or not getattr(llm_service, "is_available", lambda: True)():
            return None
        preview = markdown[:6000]
        prompt = (
            "你是知识库助手。请基于下面的文档内容生成结构化中文概览，只输出 JSON：\n"
            '{"headline": "一句话总览（<=80字）", "sections": [{"title": "小节标题", "points": ["要点1", "要点2"]}]}\n'
            "要求 2-6 个小节，每节 1-3 条要点，忠于原文不编造。\n\n"
            f"文件名：{filename}\n文档内容：\n{preview}"
        )
        raw = llm_service.chat([{"role": "user", "content": prompt}], temperature=0.2, caller="kb_overview")
        if not raw:
            return None
        match = re.search(r"\{.*\}", raw, flags=re.S)
        payload = json.loads(match.group(0) if match else raw)
        sections = []
        for sec in (payload.get("sections") or [])[:MAX_OVERVIEW_SECTIONS]:
            title = str(sec.get("title") or "").strip()[:80]
            points = [str(p).strip()[:240] for p in (sec.get("points") or []) if str(p).strip()][:MAX_POINTS_PER_SECTION]
            if title or points:
                sections.append({"title": title or "要点", "points": points})
        if not sections:
            return None
        return {
            "headline": str(payload.get("headline") or "").strip()[:260],
            "sections": sections,
            "generated_by": "llm",
            "paragraph_count": max(1, (markdown or "").count("\n\n") + 1),
        }
    except Exception as exc:
        logger.warning("LLM 概览生成失败，回退结构化提取: %s", exc)
        return None


def build_overview(markdown: str, filename: str, title: str = "", llm_service=None) -> Dict[str, Any]:
    structured = _llm_overview(markdown, filename, llm_service)
    if structured:
        return structured
    return _structured_from_markdown(markdown, title or filename)


def generate_document_overview(document_id: str, llm_service=None, markdown: str = None, filename: str = None) -> Optional[Dict[str, Any]]:
    """生成并持久化文档 AI 概览；返回概览字典。"""
    from services.database_service import get_db_service

    db = get_db_service()
    record = db.get_document(document_id, bypass_owner_check=True)
    if not record:
        return None
    markdown = markdown if markdown is not None else (record.get("markdown_content") or "")
    filename = filename or record.get("filename") or ""
    if not (markdown or "").strip():
        return None
    title = ""
    heading = re.search(r"^#\s+(.+)$", markdown, flags=re.M)
    if heading:
        title = heading.group(1).strip()
    overview = build_overview(markdown, filename, title=title, llm_service=llm_service)
    db.update_document_summary(
        document_id,
        record.get("summary") or overview.get("headline") or "",
        ai_overview=json.dumps(overview, ensure_ascii=False),
        overview_generated_at=True,
    )
    return overview


def parse_overview(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (TypeError, ValueError):
        pass
    return {"headline": str(raw), "sections": [], "generated_by": "auto", "paragraph_count": 1}


def compute_conclusion_citations(document: Dict[str, Any], chunks: List[Dict[str, Any]], limit: int = 12) -> List[Dict[str, Any]]:
    """按与文档主题（标题+摘要）的相似度排序分块，作为「结论出处」引用。"""
    content_chunks = [c for c in chunks if c.get("chunk_type") != "parent" and (c.get("content") or "").strip()]
    if not content_chunks:
        return []
    query = " ".join(filter(None, [
        document.get("filename") or "",
        document.get("summary") or "",
    ])).strip() or (content_chunks[0].get("content") or "")[:200]

    scores: Dict[str, float] = {}
    try:
        from services.document_embedding_service import get_document_embedding_service

        service = get_document_embedding_service()
        ranked = service.rank_chunks(query, content_chunks, top_k=min(limit, len(content_chunks)))
        for item in ranked:
            scores[str(item.get("id"))] = float(item.get("relevance_score") or 0.0)
    except Exception as exc:
        logger.warning("结论出处相似度计算失败，按原文顺序输出: %s", exc)

    ordered = sorted(
        content_chunks,
        key=lambda c: (-scores.get(str(c.get("id")), 0.0), int(c.get("chunk_index") or 0)),
    )[:limit]

    citations = []
    for idx, chunk in enumerate(ordered, start=1):
        content = re.sub(r"\s+", " ", chunk.get("content") or "").strip()
        heading_path = chunk.get("heading_path")
        if isinstance(heading_path, str):
            try:
                heading_path = json.loads(heading_path)
            except ValueError:
                heading_path = [heading_path] if heading_path else []
        citations.append({
            "index": idx,
            "chunk_id": chunk.get("id"),
            "chunk_index": chunk.get("chunk_index"),
            "paragraph": int(chunk.get("chunk_index") or 0) + 1,
            "title": chunk.get("title") or "",
            "heading_path": heading_path or [],
            "chunk_type": chunk.get("chunk_type") or "text",
            "excerpt": content[:EXCERPT_LENGTH],
            "similarity": round(scores.get(str(chunk.get("id")), 0.0), 3),
        })
    return citations
