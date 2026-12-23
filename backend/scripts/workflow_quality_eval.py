"""阶段 2 质量回归对照脚本（方案 §7.2）：固定样本上对照旧链与新链，报告检索命中、引用有效性、大纲遵循度、耗时与成本。

两种评估口径（可在同一批固定样本上复跑）：
- legacy：Python 旧链（compat 步骤：plan_outline → rag_retrieve → write_section → assemble + 规则/LLM 审校）；
- ts：TS 主链路节点（大纲/调研/审校在 TS 侧执行，经 llm_generate/rag_retrieve 工具调用 Python 网关；此处用与 TS 等价的
  确定性节点在本地复现：research（检索词+引用+蒸馏）→ outline → write_section(带调研摘要) → assemble → review）。

无真实模型/知识库时两条链都走确定性兜底（结果一致，仅验证脚本与指标口径）；配置 LLM/RAG 后即为真实对照。
输出：JSON 报告（每样本指标 + 汇总 + 差异），退出码 0 表示所有指标在可接受退化范围内。

用法：
    python scripts/workflow_quality_eval.py --out /tmp/quality_report.json
    python scripts/workflow_quality_eval.py --threshold review_score 5 --threshold section_coverage 0.05
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# 固定技术写作样本（覆盖资料充分、资料缺失、大纲遵循、人工改纲），带原始资料与关键事实
SAMPLES: List[Dict[str, Any]] = [
    {
        "id": "sample_full_material",
        "topic": "MySQL 事务隔离级别与 MVCC",
        "article_type": "tutorial",
        "target_length": "short",
        "target_audience": "intermediate",
        "materials": ["MySQL 默认隔离级别为 REPEATABLE READ，InnoDB 通过 MVCC 实现快照读。", "MVCC 依靠 undo log、ReadView 与隐藏事务 ID 字段。"],
        "key_facts": ["REPEATABLE READ", "MVCC", "undo log"],
        "custom_outline": None,
    },
    {
        "id": "sample_missing_material",
        "topic": "Rust 异步运行时调度策略",
        "article_type": "tutorial",
        "target_length": "short",
        "target_audience": "beginner",
        "materials": [],
        "key_facts": ["async", "runtime"],
        "custom_outline": None,
    },
    {
        "id": "sample_custom_outline",
        "topic": "Redis Streams 消费组语义",
        "article_type": "tutorial",
        "target_length": "medium",
        "target_audience": "advanced",
        "materials": ["XREADGROUP 使用消费组，XACK 确认消息，XAUTOCLAIM 接管超时消息。"],
        "key_facts": ["XREADGROUP", "XACK", "XAUTOCLAIM"],
        "custom_outline": {
            "title": "Redis Streams 消费组语义",
            "sections": [
                {"id": "s1", "title": "消费组模型", "content_outline": "XGROUP/XREADGROUP"},
                {"id": "s2", "title": "确认与接管", "content_outline": "XACK 与 XAUTOCLAIM"},
            ],
        },
    },
]


def _citations_from_materials(materials: List[str], topic: str) -> List[Dict[str, Any]]:
    out = []
    for idx, text in enumerate(materials):
        out.append({
            "chunk_id": f"{topic[:8].replace(' ', '_')}_chunk_{idx}",
            "document_id": f"doc_{idx}",
            "title": f"{topic} 资料 {idx + 1}",
            "content": text,
            "score": 0.9 - idx * 0.05,
        })
    return out


def _eval_metrics(markdown: str, outline: Dict[str, Any], citations: List[Dict[str, Any]], target_word_count: int) -> Dict[str, Any]:
    from services.workflow_engine.review import compute_metrics, rule_review

    metrics = compute_metrics(markdown, outline, citations, target_word_count)
    rule = rule_review(metrics, citations)
    return {"metrics": metrics, "rule_review": rule}


def run_legacy_chain(sample: Dict[str, Any], store, compat, citations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """旧链（Python 兼容步骤），按当前配置（无 LLM 即确定性兜底）。"""
    task_id = f"legacy-{sample['id']}"
    started = time.monotonic()
    outline = compat.plan_outline(task_id, sample["topic"], sample["article_type"], sample["target_length"])["outline"]
    if sample.get("custom_outline"):
        outline = sample["custom_outline"]
    sections = []
    for sec in outline["sections"]:
        cite_text = "\n".join(f"[{c['chunk_id']}] {c['content']}" for c in citations)
        written = compat.write_section(task_id, sec["id"], sec["title"], sec.get("content_outline", ""), cite_text, sample["topic"], sample["article_type"])
        sections.append(written)
    markdown = "\n\n".join(s["markdown"] for s in sections)
    result_payload = {
        "topic": sample["topic"], "article_type": sample["article_type"], "target_length": sample["target_length"],
        "markdown_content": markdown, "outline": outline, "sections_count": len(sections),
        "citations": citations, "result_ref": f"{task_id}-result",
    }
    assembled = compat.assemble(task_id, result_payload, topic=sample["topic"])
    elapsed_ms = int((time.monotonic() - started) * 1000)
    eval_out = _eval_metrics(markdown, outline, citations, sum(int(s.get("target_words") or 0) for s in outline["sections"]))
    cost = store.cost_summary(task_id)
    return {
        "result_ref": assembled.get("result_ref"),
        "markdown": markdown,
        "elapsed_ms": elapsed_ms,
        "metrics": eval_out["metrics"],
        "rule_review": eval_out["rule_review"],
        "llm_calls": cost.get("llm_calls", 0),
        "cost_usd": cost.get("cost_usd", 0.0),
        "outline_sections": len(outline["sections"]),
    }


def run_ts_chain(sample: Dict[str, Any], store, compat, research_mod, review_mod, citations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """TS 主链路节点（阶段 2 新增：调研→大纲→章节（带调研摘要）→组装→审校），走 Python 侧等价实现。"""
    task_id = f"ts-{sample['id']}"
    store.create_or_get_map(task_id, workflow_id=f"blog-{task_id}", engine="temporal", tenant_id="default", owner_id="u1")
    started = time.monotonic()
    # 调研（检索词 → 引用 → 蒸馏）；素材通过样本注入（与 RAG 返回结构一致）
    import services.workflow_engine.research as rm

    orig_rag = compat.rag_retrieve

    def _fake_rag(*args, **kwargs):
        return {"interface_version": "rag/v1", "results": citations, "no_answer": not citations}

    compat.rag_retrieve = _fake_rag  # type: ignore[assignment]
    try:
        research_out = research_mod.research(task_id, sample["topic"], sample["article_type"], sample.get("target_audience", "intermediate"), user_id="u1")
    finally:
        compat.rag_retrieve = orig_rag  # type: ignore[assignment]
    research_data = research_out.get("research") or {}
    outline = compat.plan_outline(task_id, sample["topic"], sample["article_type"], sample["target_length"], user_id="u1")["outline"]
    if sample.get("custom_outline"):
        outline = sample["custom_outline"]
    found_citations = research_data.get("citations") or citations
    research_text = research_mod.research_text_for_section(research_data)
    sections = []
    for sec in outline["sections"]:
        cite_text = "\n".join(f"[{c['chunk_id']}] {c['content']}" for c in found_citations)
        if research_text:
            cite_text = f"{cite_text}\n\n调研上下文：\n{research_text}"
        written = compat.write_section(task_id, sec["id"], sec["title"], sec.get("content_outline", ""), cite_text, sample["topic"], sample["article_type"], user_id="u1")
        sections.append(written)
    markdown = "\n\n".join(s["markdown"] for s in sections)
    result_payload = {
        "topic": sample["topic"], "article_type": sample["article_type"], "target_length": sample["target_length"],
        "markdown_content": markdown, "outline": outline, "sections_count": len(sections),
        "citations": found_citations, "result_ref": f"{task_id}-result",
    }
    assembled = compat.assemble(task_id, result_payload, topic=sample["topic"], user_id="u1")
    target_words = sum(int(s.get("target_words") or 0) for s in outline["sections"])
    review_out = review_mod.review(task_id, markdown, outline=outline, citations=found_citations, target_word_count=target_words, user_id="u1")
    elapsed_ms = int((time.monotonic() - started) * 1000)
    cost = store.cost_summary(task_id)
    review = review_out.get("review") or {}
    return {
        "result_ref": assembled.get("result_ref"),
        "markdown": markdown,
        "elapsed_ms": elapsed_ms,
        "metrics": review.get("metrics") or {},
        "rule_review": {"score": review.get("score"), "approved": review.get("approved"), "source": review.get("source"),
                        "issues": review.get("issues") or [], "summary": review.get("summary")},
        "review_score": review.get("score"),
        "review_source": review.get("source"),
        "research_citations": len(research_data.get("sources") or []),
        "research_degraded": bool(research_data.get("degraded")),
        "llm_calls": cost.get("llm_calls", 0),
        "cost_usd": cost.get("cost_usd", 0.0),
        "node_audit_events": cost.get("node_events", 0),
        "outline_sections": len(outline["sections"]),
    }


def _fact_hit_rate(markdown: str, key_facts: List[str]) -> float:
    if not key_facts:
        return 1.0
    hits = sum(1 for f in key_facts if f.lower() in (markdown or "").lower())
    return round(hits / len(key_facts), 3)


def compare_sample(sample: Dict[str, Any], legacy: Dict[str, Any], ts: Dict[str, Any]) -> Dict[str, Any]:
    lm, tm = legacy["metrics"], ts["metrics"]
    diffs = {
        "section_coverage": round(float(tm.get("section_coverage", 0)) - float(lm.get("section_coverage", 0)), 3),
        "completion_ratio": round(float(tm.get("completion_ratio", 0)) - float(lm.get("completion_ratio", 0)), 3),
        "valid_citations": int(tm.get("valid_citations", 0)) - int(lm.get("valid_citations", 0)),
        "review_score": round(float(ts.get("review_score") or 0) - float((legacy.get("rule_review") or {}).get("score") or 0), 1),
        "cost_usd": round(float(ts.get("cost_usd", 0)) - float(legacy.get("cost_usd", 0)), 6),
        "latency_ms": int(ts.get("elapsed_ms", 0)) - int(legacy.get("elapsed_ms", 0)),
    }
    return {"id": sample["id"], "legacy": legacy, "ts": ts, "diffs": diffs,
            "key_fact_hit_rate": ts.get("key_fact_hit_rate", 0)}


def evaluate(samples: List[Dict[str, Any]] | None = None, thresholds: Dict[str, float] | None = None) -> Dict[str, Any]:
    from services.db.dialect import apply_ddl, get_dialect
    from services.workflow_engine import compat
    from services.workflow_engine import research as research_mod
    from services.workflow_engine import review as review_mod
    from services.workflow_engine.store import WORKFLOW_ENGINE_SCHEMA_SQL, WorkflowStore

    samples = samples or SAMPLES
    thresholds = thresholds or {}
    tmpdir = tempfile.mkdtemp(prefix="workflow_quality_")
    db_path = os.path.join(tmpdir, "eval.db")
    from services.db.connection import connection_scope

    with connection_scope(db_path) as conn:
        apply_ddl(conn, WORKFLOW_ENGINE_SCHEMA_SQL, get_dialect())
    # 所有工作流存储（映射/审计/步骤结果）都指向同一隔离库（不改用户数据目录）
    import services.workflow_engine.compat as compat_mod
    import services.workflow_engine.store as wf_store

    orig_default_path = wf_store.default_workflow_db_path
    wf_store.default_workflow_db_path = lambda: db_path  # type: ignore[assignment]
    store = WorkflowStore(db_path=db_path)
    # 历史记录（assemble 落库）也指向隔离库，不污染用户数据目录
    import services.database_service as db_mod

    orig_db_service = db_mod._db_service
    db_mod._db_service = db_mod.DatabaseService(db_path=os.path.join(tmpdir, "history.db"))

    results = []
    try:
        for sample in samples:
            citations = _citations_from_materials(sample.get("materials") or [], sample["topic"])
            legacy = run_legacy_chain(sample, store, compat, citations)
            ts = run_ts_chain(sample, store, compat, research_mod, review_mod, citations)
            # 关键事实命中率（从成稿文本估算，用于人工复核抽样）
            ts_md = ts.pop("markdown", "")
            legacy_md = legacy.pop("markdown", "")
            ts["key_fact_hit_rate"] = _fact_hit_rate(ts_md, sample.get("key_facts") or [])
            legacy["key_fact_hit_rate"] = _fact_hit_rate(legacy_md, sample.get("key_facts") or [])
            results.append(compare_sample(sample, legacy, ts))
    finally:
        wf_store.default_workflow_db_path = orig_default_path  # type: ignore[assignment]
        db_mod._db_service = orig_db_service

    summary = {
        "samples": len(results),
        "legacy_cost_usd": round(sum(r["legacy"]["cost_usd"] for r in results), 6),
        "ts_cost_usd": round(sum(r["ts"]["cost_usd"] for r in results), 6),
        "legacy_latency_ms_avg": int(sum(r["legacy"]["elapsed_ms"] for r in results) / max(1, len(results))),
        "ts_latency_ms_avg": int(sum(r["ts"]["elapsed_ms"] for r in results) / max(1, len(results))),
        "ts_degraded_samples": sum(1 for r in results if r["ts"].get("research_degraded") or r["ts"].get("review_source") == "rule"),
        "violations": [],
    }
    for r in results:
        for metric, limit in thresholds.items():
            if metric in r["diffs"]:
                value = r["diffs"][metric]
                if value < -abs(float(limit)):
                    summary["violations"].append({"id": r["id"], "metric": metric, "diff": value, "threshold": -abs(float(limit))})
    summary["passed"] = not summary["violations"]
    degraded_count = sum(1 for r in results if r["ts"].get("review_source") == "rule" or r["ts"].get("research_degraded"))
    summary["ts_degraded_samples"] = degraded_count
    summary["degraded_note"] = "无 LLM 配置时两条链都走确定性兜底（degraded_samples == samples 属预期）" if degraded_count else ""
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "results": results, "summary": summary}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="阶段 2 质量回归对照（旧链 vs TS 主链路节点）")
    parser.add_argument("--out", default="", help="JSON 报告输出路径")
    parser.add_argument("--threshold", action="append", default=[], metavar="METRIC=LIMIT",
                        help="允许的退化下限，例如 review_score=5（TS 比旧链低超过 5 分即失败）")
    args = parser.parse_args(argv)
    thresholds: Dict[str, float] = {}
    for item in args.threshold:
        if "=" in item:
            k, v = item.split("=", 1)
            thresholds[k.strip()] = float(v)
    report = evaluate(thresholds=thresholds)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"report written to {args.out}")
    else:
        print(text)
    print(f"passed={report['summary']['passed']} violations={len(report['summary']['violations'])}")
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
