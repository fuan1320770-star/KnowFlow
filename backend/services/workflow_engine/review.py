"""审校节点（阶段 2：审校迁 TS，模型调用经统一网关 + 审计/成本，缺失时确定性兜底）。

输入：成稿 markdown、大纲、章节数、目标字数、引用列表、调研摘要（可选）。
输出：{review: {score, approved, issues, summary, metrics, source}}。

确定性指标（不依赖模型，始终计算，供质量回归对比与降级兜底）：
- word_count / target_word_count 达成率；
- 章节标题覆盖率（大纲章节是否出现在正文标题中）；
- 引用数量与引用有效性（正文中出现的 chunk_id 是否在引用列表内）；
- 代码块数量、段落数。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List

from . import compat
from .llm_gateway import LlmGateway, map_error

logger = logging.getLogger(__name__)

APPROVE_SCORE = 80


def compute_metrics(markdown: str, outline: Dict[str, Any] | None, citations: List[Dict[str, Any]] | None,
                    target_word_count: int = 0) -> Dict[str, Any]:
    text = markdown or ""
    word_count = len(re.sub(r"\s+", "", text))
    headings = re.findall(r"^#{2,4}\s+(.+)$", text, re.MULTILINE)
    sections = (outline or {}).get("sections") or []
    covered = 0
    for section in sections:
        title = str(section.get("title") or "").strip()
        if not title:
            continue
        short = title.split("：")[-1].split(":")[-1].strip()
        if any(short and (short in h or h.strip() in title) for h in headings):
            covered += 1
    section_coverage = round(covered / len(sections), 3) if sections else 1.0
    known_ids = {str(c.get("chunk_id")) for c in (citations or []) if c.get("chunk_id")}
    cited_markers = set(re.findall(r"\[([A-Za-z0-9_\-]{4,})\]", text))
    valid_refs = [m for m in cited_markers if m in known_ids]
    invalid_refs = sorted(m for m in cited_markers if known_ids and m not in known_ids)
    code_blocks = len(re.findall(r"```", text)) // 2
    paragraphs = len([p for p in re.split(r"\n\s*\n", text) if p.strip()])
    completion = round(word_count / target_word_count, 3) if target_word_count else 1.0
    return {
        "word_count": word_count,
        "target_word_count": int(target_word_count or 0),
        "completion_ratio": completion,
        "sections_total": len(sections),
        "sections_covered": covered,
        "section_coverage": section_coverage,
        "citations_available": len(known_ids),
        "cited_markers": sorted(cited_markers)[:20],
        "valid_citations": len(valid_refs),
        "invalid_citations": invalid_refs[:10],
        "code_blocks": code_blocks,
        "paragraphs": paragraphs,
    }


def rule_review(metrics: Dict[str, Any], citations: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    """确定性评分（0-100）+ 问题列表；LLM 不可用/解析失败时的兜底。"""
    score = 100
    issues: List[Dict[str, Any]] = []
    if metrics["section_coverage"] < 0.8:
        score -= 20
        issues.append({"severity": "high", "type": "structure", "message": f"大纲章节覆盖率不足: {metrics['sections_covered']}/{metrics['sections_total']}"})
    if metrics["target_word_count"] and metrics["completion_ratio"] < 0.6:
        score -= 25
        issues.append({"severity": "high", "type": "length", "message": f"字数达成率不足: {metrics['word_count']}/{metrics['target_word_count']}"})
    elif metrics["target_word_count"] and metrics["completion_ratio"] < 0.8:
        score -= 10
        issues.append({"severity": "medium", "type": "length", "message": f"字数偏少: {metrics['word_count']}/{metrics['target_word_count']}"})
    if metrics["citations_available"] and metrics["valid_citations"] == 0:
        score -= 10
        issues.append({"severity": "medium", "type": "citation", "message": "正文未引用检索到的资料"})
    if metrics["citations_available"] == 0:
        score -= 5
        issues.append({"severity": "low", "type": "citation", "message": "无可用引用资料（检索为空或已降级）"})
    score = max(0, min(100, score))
    approved = score >= APPROVE_SCORE and not any(i["severity"] == "high" for i in issues)
    summary = (
        f"结构覆盖 {metrics['sections_covered']}/{metrics['sections_total']}，"
        f"字数 {metrics['word_count']}，有效引用 {metrics['valid_citations']}，代码块 {metrics['code_blocks']}。"
    )
    return {"score": score, "approved": approved, "issues": issues, "summary": summary, "source": "rule"}


def review(task_id: str, markdown: str, outline: Dict[str, Any] | None = None,
           citations: List[Dict[str, Any]] | None = None, target_word_count: int = 0,
           tenant_id: str = "", user_id: str = "", workspace_id: str = "") -> Dict[str, Any]:
    """审校节点：指标 + LLM 复核（或确定性兜底）；步骤幂等，记录审计与成本。"""
    started = time.monotonic()
    ok, err_code, mapping = compat.check_task_access(task_id, caller_tenant_id=tenant_id, caller_user_id=user_id, permission="generate:write")
    if not ok:
        compat.record_audit(task_id, "review", status="denied", error=err_code or "")
        return map_error(err_code or "permission_denied", "task tenant/owner mismatch")

    def _do() -> Dict[str, Any]:
        metrics = compute_metrics(markdown, outline, citations, target_word_count)
        fallback = rule_review(metrics, citations)
        gateway = LlmGateway(store=compat._audit_store())
        tenant = (mapping or {}).get("tenant_id") or tenant_id or "default"
        owner = (mapping or {}).get("owner_id") or user_id or ""
        ws = (mapping or {}).get("workspace_id") or workspace_id or ""

        section_titles = [str(s.get("title") or "") for s in ((outline or {}).get("sections") or [])]
        prompt = (
            "你是技术博客质量审核员。请审核下面的成稿并只返回 JSON："
            '{"score": 0-100 的整数, "issues": [{"severity": "high|medium|low", "type": "...", "message": "..."}], "summary": "一句话结论"}。\n'
            f"大纲章节：{', '.join(section_titles) or '（无）'}\n"
            f"客观指标：{metrics}\n"
            f"正文（截断）：\n{(markdown or '')[:6000]}"
        )
        out = gateway.call(
            task_id, purpose="review",
            messages=[{"role": "user", "content": prompt}],
            json_mode=True, temperature=0.2, tenant_id=tenant, workspace_id=ws, owner_id=owner,
        )
        parsed = out.get("json") if out.get("ok") else None
        if isinstance(parsed, dict) and isinstance(parsed.get("score"), (int, float)):
            issues = []
            for item in (parsed.get("issues") or [])[:20]:
                if isinstance(item, dict):
                    issues.append({
                        "severity": str(item.get("severity") or "low"),
                        "type": str(item.get("type") or "general"),
                        "message": str(item.get("message") or "")[:500],
                    })
            score = max(0, min(100, int(parsed["score"])))
            has_high = any(i["severity"] == "high" for i in issues)
            result = {
                "score": score,
                "approved": bool(parsed.get("approved", score >= APPROVE_SCORE and not has_high)) and score >= 60,
                "issues": issues,
                "summary": str(parsed.get("summary") or fallback["summary"])[:500],
                "source": "llm",
            }
            # 客观指标中的硬性问题（结构/字数严重不足）不允许被模型忽略
            for hard in fallback["issues"]:
                if hard["severity"] == "high" and not any(i["type"] == hard["type"] and i["severity"] == "high" for i in result["issues"]):
                    result["issues"].append(hard)
                    result["approved"] = False
                    result["score"] = min(result["score"], 70)
        else:
            result = fallback
            if not out.get("ok"):
                result = {**fallback, "degraded": True}
        result["metrics"] = metrics
        result["llm"] = {"ok": bool(out.get("ok")), "model": out.get("model"), "degraded": bool(out.get("degraded")),
                         "cost_usd": out.get("cost_usd", 0.0), "latency_ms": out.get("latency_ms", 0)}
        return {"review": result}

    out = compat.step_idempotent(task_id, "review", "review", _do)
    review_data = out.get("review") or {}
    compat.record_audit(
        task_id, "review", logical_step_id="review", engine="python-compat", status="ok",
        duration_ms=int((time.monotonic() - started) * 1000),
        degraded=bool(review_data.get("degraded") or (review_data.get("llm") or {}).get("degraded")),
        payload={
            "score": review_data.get("score"), "approved": review_data.get("approved"),
            "issues": len(review_data.get("issues") or []), "source": review_data.get("source"),
            "metrics": {k: (review_data.get("metrics") or {}).get(k) for k in ("word_count", "section_coverage", "valid_citations", "code_blocks")},
        },
        tenant_id=(mapping or {}).get("tenant_id") or "",
        workspace_id=(mapping or {}).get("workspace_id") or "",
    )
    return out
