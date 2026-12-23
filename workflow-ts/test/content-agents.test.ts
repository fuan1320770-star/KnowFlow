import { describe, expect, it, vi } from "vitest";
import {
  computeReviewMetrics,
  deterministicOutline,
  deterministicQueries,
  normalizeOutline,
  researchTextForSection,
  reviewDocument,
  ruleReview,
  summarizeUsages,
  llmGenerate,
} from "../src/agents/content-agents.js";
import type { AdapterConfig } from "../src/adapters/python.js";
import type { Citation, Outline } from "../src/contracts.js";

const cfg: AdapterConfig = { baseUrl: "http://python.local", hmacSecret: "s", timeoutMs: 5000 };

function identity(permissions: string[]) {
  return { task_id: "t1", tenant_id: "tenant", workspace_id: "ws", user_id: "u1", permissions };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

describe("phase 2 content agents: outline", () => {
  it("deterministic outline has 1/3/4/6 sections by target length", () => {
    expect(deterministicOutline("主题", "mini").sections).toHaveLength(1);
    expect(deterministicOutline("主题", "short").sections).toHaveLength(3);
    expect(deterministicOutline("主题", "medium").sections).toHaveLength(4);
    expect(deterministicOutline("主题", "long").sections).toHaveLength(6);
    expect(deterministicOutline("主题", "medium").sections[0].title).toContain("主题");
  });

  it("normalizeOutline ignores invalid items and fills defaults", () => {
    const out = normalizeOutline({ title: "T", sections: [{ title: "一" }, { nope: 1 }, { id: "x", title: "二", target_words: "300" }] }, "topic", "medium");
    expect(out?.sections.map((s) => s.id)).toEqual(["s1", "x"]);
    expect(out?.sections[0].target_words).toBe(400);
    expect(out?.sections[1].target_words).toBe(300);
    expect(normalizeOutline({ sections: [] }, "topic", "medium")).toBeNull();
  });

  it("llmGenerate routes through llm_generate tool and reports usage", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ ok: true, content: "{\"a\":1}", json: { a: 1 }, degraded: false, model: "m", usage: { total_tokens: 42 }, cost_usd: 0.0012 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { payload, usage, record } = await llmGenerate(
      { identity: identity(["generate:write"]), logicalStepId: "outline", idempotencyKey: "t1:outline", cfg },
      { purpose: "outline", prompt: "hi", json_mode: true, temperature: 0.2 },
    );
    expect(payload.ok).toBe(true);
    expect(payload.json).toEqual({ a: 1 });
    expect(usage).toMatchObject({ purpose: "outline", ok: true, degraded: false, cost_usd: 0.0012, total_tokens: 42, model: "m" });
    expect(record.status).toBe("ok");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("http://python.local/internal/workflow/compat/llm");
    const sent = JSON.parse(String(init.body)) as Record<string, unknown>;
    expect(sent.purpose).toBe("outline");
    expect(sent.json_mode).toBe(true);
    expect(sent.messages).toEqual([{ role: "user", content: "hi" }]);
    vi.unstubAllGlobals();
  });
});

describe("phase 2 content agents: research helpers", () => {
  it("deterministicQueries dedupes and caps at 4", () => {
    const q = deterministicQueries("A", "tutorial", "beginner");
    expect(q[0]).toBe("A");
    expect(q.length).toBeLessThanOrEqual(4);
    expect(new Set(q).size).toBe(q.length);
    expect(deterministicQueries("A", "tutorial", "advanced")).toContain("A 架构 性能 优化");
  });

  it("researchTextForSection summarizes without leaking raw content", () => {
    const text = researchTextForSection({
      topic: "T", queries: [], queries_source: "rule", sources: [], citations: [], summary: "摘要",
      key_points: ["要点一", "要点二"], gaps: ["缺口"], digest_source: "llm", degraded: false,
    });
    expect(text).toContain("调研摘要：摘要");
    expect(text).toContain("资料要点：要点一；要点二");
    expect(text).toContain("资料缺口：缺口");
    expect(researchTextForSection(null)).toBe("");
  });
});

describe("phase 2 content agents: review", () => {
  const outline: Outline = {
    title: "T",
    sections: [
      { id: "s1", title: "主题：背景与问题", content_outline: "" },
      { id: "s2", title: "主题：实现与示例", content_outline: "" },
    ],
  };
  const citations: Citation[] = [
    { chunk_id: "chunk_abc", document_id: "d1", title: "D1", content: "c", score: 0.9 },
  ];

  it("computeReviewMetrics measures coverage, words, citations, code blocks", () => {
    const md = "## 背景与问题\n\n正文 chunk_abc 说明。\n\n## 实现与示例\n\n```js\n1\n```\n\n引用 [chunk_abc] 与 [unknown_id]。";
    const m = computeReviewMetrics(md, outline, citations, 100);
    expect(m.sections_covered).toBe(2);
    expect(m.section_coverage).toBe(1);
    expect(m.valid_citations).toBe(1);
    expect(m.invalid_citations).toEqual(["unknown_id"]);
    expect(m.code_blocks).toBe(1);
    expect(m.completion_ratio).toBeLessThan(1);
  });

  it("ruleReview approves a complete document and flags missing sections", () => {
    const md = "## 背景与问题\n\n内容 [chunk_abc]\n\n## 实现与示例\n\n更多内容内容内容内容内容";
    const ok = ruleReview(computeReviewMetrics(md, outline, citations, 20));
    expect(ok.approved).toBe(true);
    expect(ok.score).toBeGreaterThanOrEqual(80);
    const bad = ruleReview(computeReviewMetrics("## 无关\n\n短", outline, citations, 500));
    expect(bad.approved).toBe(false);
    expect(bad.issues.some((i) => i.type === "structure" && i.severity === "high")).toBe(true);
    expect(bad.issues.some((i) => i.type === "length" && i.severity === "high")).toBe(true);
  });

  it("reviewDocument falls back to rule review when llm_generate fails", async () => {
    const fetchMock = vi.fn(async () => new Response("down", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);
    const { review, usages } = await reviewDocument(
      { identity: identity(["generate:write"]), logicalStepId: "review", idempotencyKey: "t1:review", cfg, sleep: async () => {} },
      { task_id: "t1", markdown: "## 背景与问题\n\nx", outline, citations, target_word_count: 10 },
    );
    expect(review.source).toBe("rule");
    expect(review.degraded).toBe(true);
    expect(usages).toHaveLength(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    vi.unstubAllGlobals();
  });

  it("reviewDocument merges llm score and hard rule issues", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ ok: true, content: "{}", json: { score: 92, approved: true, issues: [], summary: "好" }, degraded: false, model: "m", usage: { total_tokens: 10 }, cost_usd: 0.0001 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { review, usages } = await reviewDocument(
      { identity: identity(["generate:write"]), logicalStepId: "review", idempotencyKey: "t1:review", cfg },
      { task_id: "t1", markdown: "## 无关\n\n短", outline, citations, target_word_count: 500 },
    );
    expect(review.source).toBe("llm");
    expect(review.approved).toBe(false); // hard issue: missing sections / length
    expect(review.score).toBeLessThanOrEqual(70);
    expect(usages).toHaveLength(1);
    vi.unstubAllGlobals();
  });
});

describe("phase 2 content agents: usage summary", () => {
  it("aggregates llm cost/tokens and tool failures", () => {
    const summary = summarizeUsages(
      [
        { purpose: "outline", ok: true, degraded: false, cost_usd: 0.01, total_tokens: 100, model: "m" },
        { purpose: "review", ok: false, degraded: true, cost_usd: 0, total_tokens: 0, model: "" },
        { purpose: "outline", ok: true, degraded: false, cost_usd: 0.005, total_tokens: 50, model: "m" },
      ],
      [
        { task_id: "t1", logical_step_id: "s1", tool: "rag_retrieve", version: "v1", args: {}, status: "ok", attempts: 1, latency_ms: 1, idempotency_key: "k" },
        { task_id: "t1", logical_step_id: "s1", tool: "write_section", version: "v1", args: {}, status: "failed", attempts: 2, latency_ms: 1, idempotency_key: "k" },
      ],
    );
    expect(summary.llm_calls).toBe(3);
    expect(summary.llm_cost_usd).toBeCloseTo(0.015, 6);
    expect(summary.llm_tokens).toBe(150);
    expect(summary.degraded_llm_calls).toBe(1);
    expect(summary.tool_calls).toBe(2);
    expect(summary.failed_tool_calls).toBe(1);
    expect(summary.by_purpose.outline).toEqual({ calls: 2, cost_usd: 0.015, tokens: 150 });
  });
});
