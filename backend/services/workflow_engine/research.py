"""调研节点（阶段 2：调研迁 TS，模型与检索经版本化接口/工具分派）。

流程（步骤幂等，逻辑步骤 ID `research`）：
1. 生成检索词：LLM（json_mode）或确定性规则（主题/类型/目标读者）；
2. 每个检索词经 `rag_retrieve`（受权限约束的 Python RAG，工具 rag_retrieve v1）取引用；
3. 汇总去重来源；
4. 蒸馏摘要（LLM 或确定性兜底）：key_points / gaps / summary。
每次模型调用经 LlmGateway 记录审计与成本（workflow_llm_calls），节点本身记 workflow_node_audit。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any, Dict, List

from . import compat
from .llm_gateway import LlmGateway, map_error

logger = logging.getLogger(__name__)

MAX_QUERIES = 4


def _deterministic_queries(topic: str, article_type: str, target_audience: str) -> List[str]:
    topic = (topic or "").strip() or "技术主题"
    queries = [topic]
    if "教程" in (article_type or "") or article_type == "tutorial":
        queries.append(f"{topic} 实践 示例")
    if target_audience == "beginner":
        queries.append(f"{topic} 入门 概念")
    elif target_audience == "advanced":
        queries.append(f"{topic} 架构 性能 优化")
    else:
        queries.append(f"{topic} 原理 实现")
    # 去重保序
    seen, out = set(), []
    for q in queries:
        key = q.strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out[:MAX_QUERIES]


def _queries_from_llm(gateway: LlmGateway, task_id: str, topic: str, article_type: str, target_audience: str,
                      tenant_id: str, workspace_id: str, owner_id: str) -> List[str]:
    prompt = (
        "你是技术博客调研助手。请为下面的写作主题生成 3 条中文检索词（JSON 数组字符串，不要多余解释）。\n"
        f"主题：{topic}\n文章类型：{article_type}\n目标读者：{target_audience}\n"
        '输出格式：{"queries": ["...", "...", "..."]}'
    )
    out = gateway.call(
        task_id, purpose="research_queries",
        messages=[{"role": "user", "content": prompt}],
        json_mode=True, temperature=0.3, tenant_id=tenant_id, workspace_id=workspace_id, owner_id=owner_id,
    )
    parsed = out.get("json") if out.get("ok") else None
    queries: List[str] = []
    if isinstance(parsed, dict):
        raw = parsed.get("queries")
        if isinstance(raw, list):
            queries = [str(q).strip() for q in raw if str(q).strip()]
        elif isinstance(parsed.get("topics"), list):
            queries = [str(q).strip() for q in parsed["topics"] if str(q).strip()]
    elif isinstance(parsed, list):
        queries = [str(q).strip() for q in parsed if str(q).strip()]
    return queries[:MAX_QUERIES]


def _deterministic_digest(topic: str, citations: List[Dict[str, Any]]) -> Dict[str, Any]:
    key_points = []
    for c in citations[:5]:
        text = re.sub(r"\s+", " ", str(c.get("content") or "")).strip()
        if text:
            key_points.append(text[:160])
    gaps = [] if len(citations) >= 3 else ["资料引用较少，建议补充知识库文档或明确边界条件"]
    summary = (
        f"围绕「{topic}」共检索到 {len(citations)} 条引用，覆盖 {len({c.get('document_id') for c in citations if c.get('document_id')})} 份资料。"
        if citations
        else f"围绕「{topic}」未检索到可用引用，将依据通用知识写作。"
    )
    return {"summary": summary, "key_points": key_points, "gaps": gaps}


def research(task_id: str, topic: str, article_type: str = "tutorial", target_audience: str = "intermediate",
             tenant_id: str = "", user_id: str = "", workspace_id: str = "", top_k: int = 4) -> Dict[str, Any]:
    """调研节点：检索词 → RAG 引用 → 摘要蒸馏；返回 {research: {...}}。"""
    started = time.monotonic()
    ok, err_code, mapping = compat.check_task_access(task_id, caller_tenant_id=tenant_id, caller_user_id=user_id, permission="kb:read")
    if not ok:
        compat.record_audit(task_id, "research", status="denied", error=err_code or "")
        return map_error(err_code or "permission_denied", "task tenant/owner mismatch")

    def _do() -> Dict[str, Any]:
        gateway = LlmGateway(store=compat._audit_store())
        tenant = (mapping or {}).get("tenant_id") or tenant_id or "default"
        owner = (mapping or {}).get("owner_id") or user_id or ""
        ws = (mapping or {}).get("workspace_id") or workspace_id or ""

        queries = _queries_from_llm(gateway, task_id, topic, article_type, target_audience, tenant, ws, owner)
        queries_source = "llm"
        if not queries:
            queries = _deterministic_queries(topic, article_type, target_audience)
            queries_source = "rule"

        citations: List[Dict[str, Any]] = []
        seen = set()
        degraded = False
        query_results = []
        for idx, query in enumerate(queries):
            resp = compat.rag_retrieve(
                task_id, tenant, owner, query, top_k=top_k, workspace_id=ws,
                logical_step_id=f"research:q{idx}",
            )
            if resp.get("denied"):
                return map_error((resp.get("error") or {}).get("code") or "permission_denied", "retrieval denied")
            if resp.get("degraded"):
                degraded = True
            hits = resp.get("results") or []
            query_results.append({"query": query, "hits": len(hits)})
            for hit in hits:
                chunk_id = str(hit.get("chunk_id") or "")
                if chunk_id and chunk_id not in seen:
                    seen.add(chunk_id)
                    citations.append(hit)

        # 引用按分数排序，取前 12 条进入蒸馏
        citations.sort(key=lambda c: float(c.get("score") or 0.0), reverse=True)
        citations = citations[:12]

        digest = None
        digest_source = "llm"
        if citations:
            material = "\n".join(
                f"[{i + 1}] {c.get('title') or c.get('document_id')}: {(c.get('content') or '')[:500]}"
                for i, c in enumerate(citations[:8])
            )
            prompt = (
                "你是技术博客调研分析助手。根据以下资料回答问题并蒸馏要点。只返回 JSON："
                '{"summary": "一句话总结", "key_points": ["要点1"], "gaps": ["缺失或矛盾点"]}。\n'
                f"主题：{topic}\n资料：\n{material}"
            )
            out = gateway.call(
                task_id, purpose="research_digest",
                messages=[{"role": "user", "content": prompt}],
                json_mode=True, temperature=0.3, tenant_id=tenant, workspace_id=ws, owner_id=owner,
            )
            parsed = out.get("json") if out.get("ok") else None
            if isinstance(parsed, dict) and (parsed.get("summary") or parsed.get("key_points")):
                digest = {
                    "summary": str(parsed.get("summary") or ""),
                    "key_points": [str(p) for p in (parsed.get("key_points") or [])][:8],
                    "gaps": [str(p) for p in (parsed.get("gaps") or [])][:6],
                }
            else:
                digest_source = "rule"
        if digest is None:
            digest = _deterministic_digest(topic, citations)

        return {
            "research": {
                "topic": topic,
                "queries": queries,
                "queries_source": queries_source,
                "query_results": query_results,
                "sources": [c.get("chunk_id") for c in citations],
                "citations": citations,
                "summary": digest["summary"],
                "key_points": digest["key_points"],
                "gaps": digest["gaps"],
                "digest_source": digest_source,
                "degraded": degraded,
            }
        }

    out = compat.step_idempotent(task_id, "research", "research", _do)
    if out.get("ok") is False and out.get("error"):
        compat.record_audit(task_id, "research", status="failed", error=str((out.get("error") or {}).get("code") or ""),
                            duration_ms=int((time.monotonic() - started) * 1000),
                            tenant_id=(mapping or {}).get("tenant_id") or "")
        return out
    research_data = out.get("research") or {}
    compat.record_audit(
        task_id, "research", logical_step_id="research", engine="python-compat", status="ok",
        duration_ms=int((time.monotonic() - started) * 1000), tool="rag_retrieve", tool_version="v1",
        degraded=bool(research_data.get("degraded")),
        payload={
            "queries": research_data.get("queries"),
            "sources": len(research_data.get("sources") or []),
            "digest_source": research_data.get("digest_source"),
            "key_points": len(research_data.get("key_points") or []),
        },
        tenant_id=(mapping or {}).get("tenant_id") or "",
        workspace_id=(mapping or {}).get("workspace_id") or "",
    )
    return out


def research_text_for_section(research_data: Dict[str, Any] | None) -> str:
    """把调研摘要整理为章节写作可用的参考文本（不泄露私有内容，只给摘要与要点）。"""
    if not research_data:
        return ""
    parts = []
    if research_data.get("summary"):
        parts.append(f"调研摘要：{research_data['summary']}")
    points = research_data.get("key_points") or []
    if points:
        parts.append("资料要点：" + "；".join(str(p)[:120] for p in points[:4]))
    gaps = research_data.get("gaps") or []
    if gaps:
        parts.append("资料缺口：" + "；".join(str(g)[:120] for g in gaps[:2]))
    return "\n".join(parts)


def stable_args_hash(args: Dict[str, Any]) -> str:
    payload = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
