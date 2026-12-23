/**
 * 阶段 2 迁移节点（TS 主链路）：大纲、调研、审校。
 * 模型调用统一经 `llm_generate` 工具（Python LlmGateway：ModelGuard 网关 + 审计 + 成本观测）；
 * 知识检索经版本化 `rag_retrieve` 工具（Python RAG，受权限约束）；模型不可用时确定性降级并标记 degraded。
 */
import { invokeTool, TaskIdentity, ToolCallRecord } from "./generation-agent.js";
import type { Citation, Outline, OutlineSection, ReviewIssue, ReviewMetrics, ReviewResult, ResearchResult } from "../contracts.js";
import type { AdapterConfig } from "../adapters/python.js";

export interface LlmUsageRecord {
  purpose: string;
  ok: boolean;
  degraded: boolean;
  cost_usd: number;
  total_tokens: number;
  model: string;
}

export interface LlmInvokeOptions {
  identity: TaskIdentity;
  idempotencyKey: string;
  logicalStepId: string;
  cfg?: AdapterConfig;
  sleep?: (ms: number) => Promise<void>;
}

interface LlmGeneratePayload {
  ok: boolean;
  content: string | null;
  json?: unknown;
  degraded: boolean;
  model?: string;
  usage?: Record<string, number>;
  cost_usd?: number;
  latency_ms?: number;
  error?: { code: string; message: string; retryable: boolean };
}

export async function llmGenerate(
  opts: LlmInvokeOptions,
  args: { purpose: string; prompt: string; json_mode?: boolean; temperature?: number; model?: string },
): Promise<{ payload: LlmGeneratePayload; record: ToolCallRecord; usage: LlmUsageRecord }> {
  const { result, record } = await invokeTool<LlmGeneratePayload>(
    "llm_generate",
    { purpose: args.purpose, prompt: args.prompt, json_mode: args.json_mode ?? false, temperature: args.temperature ?? 0.7, model: args.model ?? "" },
    { identity: opts.identity, logicalStepId: opts.logicalStepId, idempotencyKey: opts.idempotencyKey, cfg: opts.cfg, sleep: opts.sleep },
  );
  const usage: LlmUsageRecord = {
    purpose: args.purpose,
    ok: Boolean(result?.ok),
    degraded: Boolean(result?.degraded),
    cost_usd: Number(result?.cost_usd || 0),
    total_tokens: Number(result?.usage?.total_tokens || 0),
    model: String(result?.model || ""),
  };
  return { payload: result, record, usage };
}

// ── 大纲 ──

const OUTLINE_TEMPLATES: Record<number, string[]> = {
  1: ["核心要点"],
  3: ["背景与问题", "核心原理与实现", "实践与总结"],
  4: ["背景与问题", "核心概念", "实现与示例", "实践与总结"],
  6: ["背景与问题", "核心概念", "架构设计", "实现细节", "实践与示例", "总结与展望"],
};

export function deterministicOutline(topic: string, targetLength: string): Outline {
  const count = ({ mini: 1, short: 3, medium: 4, long: 6 } as Record<string, number>)[targetLength] || 4;
  const titles = OUTLINE_TEMPLATES[count] || OUTLINE_TEMPLATES[4];
  return {
    title: topic || "未命名主题",
    sections: titles.map((t, i) => ({
      id: `s${i + 1}`,
      title: `${topic}：${t}`,
      content_outline: `围绕「${t}」展开，结合资料形成引用`,
      target_words: 400,
    })),
  };
}

export function normalizeOutline(raw: unknown, topic: string, targetLength: string): Outline | null {
  const data = (raw && typeof raw === "object" ? raw : null) as Record<string, unknown> | null;
  if (!data || !Array.isArray(data.sections)) return null;
  const sections: OutlineSection[] = [];
  (data.sections as unknown[]).forEach((item, idx) => {
    if (!item || typeof item !== "object") return;
    const entry = item as Record<string, unknown>;
    const title = String(entry.title ?? "").trim();
    if (!title) return;
    sections.push({
      id: String(entry.id || `s${idx + 1}`),
      title,
      content_outline: String(entry.content_outline ?? entry.content ?? ""),
      target_words: Number(entry.target_words || 400),
    });
  });
  if (!sections.length) return null;
  return { title: String(data.title || topic || "未命名主题"), sections };
}

export async function generateOutline(
  opts: LlmInvokeOptions,
  input: { task_id: string; topic: string; article_type: string; target_length: string },
): Promise<{ outline: Outline; source: "llm" | "rule"; usages: LlmUsageRecord[]; toolCalls: ToolCallRecord[] }> {
  const usages: LlmUsageRecord[] = [];
  const toolCalls: ToolCallRecord[] = [];
  const prompt =
    `你是技术博客大纲规划师。只返回 JSON：{"title": "...", "sections": [{"id": "s1", "title": "...", "content_outline": "...", "target_words": 400}]}。\n` +
    `主题：${input.topic}\n文章类型：${input.article_type}\n目标长度：${input.target_length}\n章节数：mini=1，short=3，medium=4，long=6。`;
  try {
    const { payload, record, usage } = await llmGenerate(opts, { purpose: "outline", prompt, json_mode: true, temperature: 0.4 });
    usages.push(usage);
    toolCalls.push(record);
    const parsed = payload?.ok ? payload.json ?? (payload.content ? safeJson(payload.content) : null) : null;
    const outline = normalizeOutline(parsed, input.topic, input.target_length);
    if (outline) return { outline, source: "llm", usages, toolCalls };
  } catch {
    // 模型不可用/重试耗尽：确定性大纲兜底
  }
  return { outline: deterministicOutline(input.topic, input.target_length), source: "rule", usages, toolCalls };
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    const m = text.match(/\{[\s\S]*\}/);
    if (m) {
      try {
        return JSON.parse(m[0]);
      } catch {
        return null;
      }
    }
    return null;
  }
}

// ── 调研 ──

export function deterministicQueries(topic: string, articleType: string, targetAudience: string): string[] {
  const t = (topic || "").trim() || "技术主题";
  const queries: string[] = [t];
  if (articleType === "tutorial" || articleType.includes("教程")) queries.push(`${t} 实践 示例`);
  if (targetAudience === "beginner") queries.push(`${t} 入门 概念`);
  else if (targetAudience === "advanced") queries.push(`${t} 架构 性能 优化`);
  else queries.push(`${t} 原理 实现`);
  const seen = new Set<string>();
  return queries.filter((q) => {
    const key = q.trim();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  }).slice(0, 4);
}

export async function conductResearch(
  opts: LlmInvokeOptions,
  input: { task_id: string; topic: string; article_type: string; target_audience: string; outline?: Outline },
): Promise<{ research: ResearchResult; usages: LlmUsageRecord[]; toolCalls: ToolCallRecord[] }> {
  const usages: LlmUsageRecord[] = [];
  const toolCalls: ToolCallRecord[] = [];
  const sectionTitles = (input.outline?.sections || []).map((s) => s.title).slice(0, 6).join("、");

  let queries: string[] = [];
  let queriesSource = "llm";
  try {
    const { payload, record, usage } = await llmGenerate(opts, {
      purpose: "research_queries",
      prompt:
        `你是技术博客调研助手。为下面的写作主题生成 3 条中文检索词。只返回 JSON：{"queries": ["...", "...", "..."]}。\n` +
        `主题：${input.topic}\n文章类型：${input.article_type}\n目标读者：${input.target_audience}\n` +
        (sectionTitles ? `章节：${sectionTitles}\n` : ""),
      json_mode: true,
      temperature: 0.3,
    });
    usages.push(usage);
    toolCalls.push(record);
    const parsed = payload?.ok ? (payload.json ?? null) : null;
    if (parsed && typeof parsed === "object" && Array.isArray((parsed as Record<string, unknown>).queries)) {
      queries = ((parsed as Record<string, unknown>).queries as unknown[]).map((q) => String(q).trim()).filter(Boolean).slice(0, 4);
    }
  } catch {
    // fall through to rule queries
  }
  if (!queries.length) {
    queries = deterministicQueries(input.topic, input.article_type, input.target_audience);
    queriesSource = "rule";
  }

  const citations: Citation[] = [];
  const seen = new Set<string>();
  let degraded = false;
  for (let idx = 0; idx < queries.length; idx++) {
    const query = queries[idx];
    try {
      const { result, record } = await invokeTool<{ results?: Citation[]; degraded?: boolean; no_answer?: boolean }>(
        "rag_retrieve",
        { query, top_k: 4 },
        { identity: opts.identity, logicalStepId: `research:q${idx}`, idempotencyKey: `${opts.idempotencyKey}:q${idx}`, cfg: opts.cfg, sleep: opts.sleep },
      );
      toolCalls.push(record);
      if (result?.degraded) degraded = true;
      for (const hit of result?.results || []) {
        const cid = String(hit?.chunk_id || "");
        if (cid && !seen.has(cid)) {
          seen.add(cid);
          citations.push(hit);
        }
      }
    } catch {
      degraded = true; // 检索降级：继续其余查询
    }
  }
  citations.sort((a, b) => Number(b.score || 0) - Number(a.score || 0));
  const top = citations.slice(0, 12);

  let summary = "";
  let keyPoints: string[] = [];
  let gaps: string[] = [];
  let digestSource = "llm";
  if (top.length) {
    try {
      const material = top.slice(0, 8).map((c, i) => `[${i + 1}] ${c.title || c.document_id}: ${(c.content || "").slice(0, 500)}`).join("\n");
      const { payload, record, usage } = await llmGenerate(opts, {
        purpose: "research_digest",
        prompt:
          `你是技术博客调研分析助手。根据以下资料蒸馏要点，只返回 JSON：{"summary": "一句话总结", "key_points": ["要点1"], "gaps": ["缺失或矛盾点"]}。\n` +
          `主题：${input.topic}\n资料：\n${material}`,
        json_mode: true,
        temperature: 0.3,
      });
      usages.push(usage);
      toolCalls.push(record);
      const parsed = payload?.ok && payload.json && typeof payload.json === "object" ? (payload.json as Record<string, unknown>) : null;
      if (parsed && (parsed.summary || Array.isArray(parsed.key_points))) {
        summary = String(parsed.summary || "");
        keyPoints = ((parsed.key_points as unknown[]) || []).map((p) => String(p)).slice(0, 8);
        gaps = ((parsed.gaps as unknown[]) || []).map((p) => String(p)).slice(0, 6);
      } else {
        digestSource = "rule";
      }
    } catch {
      digestSource = "rule";
    }
  }
  if (!summary && digestSource === "rule") {
    keyPoints = top.slice(0, 5).map((c) => String(c.content || "").replace(/\s+/g, " ").trim().slice(0, 160)).filter(Boolean);
    gaps = top.length >= 3 ? [] : ["资料引用较少，建议补充知识库文档或明确边界条件"];
    const docCount = new Set(top.map((c) => c.document_id).filter(Boolean)).size;
    summary = top.length
      ? `围绕「${input.topic}」共检索到 ${top.length} 条引用，覆盖 ${docCount} 份资料。`
      : `围绕「${input.topic}」未检索到可用引用，将依据通用知识写作。`;
  }
  return {
    research: {
      topic: input.topic,
      queries,
      queries_source: queriesSource,
      sources: top.map((c) => c.chunk_id),
      citations: top,
      summary,
      key_points: keyPoints,
      gaps,
      digest_source: digestSource,
      degraded,
    },
    usages,
    toolCalls,
  };
}

export function researchTextForSection(research?: ResearchResult | null): string {
  if (!research) return "";
  const parts: string[] = [];
  if (research.summary) parts.push(`调研摘要：${research.summary}`);
  if (research.key_points?.length) parts.push("资料要点：" + research.key_points.slice(0, 4).map((p) => String(p).slice(0, 120)).join("；"));
  if (research.gaps?.length) parts.push("资料缺口：" + research.gaps.slice(0, 2).map((g) => String(g).slice(0, 120)).join("；"));
  return parts.join("\n");
}

// ── 审校 ──

export function computeReviewMetrics(markdown: string, outline: Outline | null, citations: Citation[], targetWordCount: number): ReviewMetrics {
  const text = markdown || "";
  const wordCount = text.replace(/\s+/g, "").length;
  const headings = Array.from(text.matchAll(/^#{2,4}\s+(.+)$/gm)).map((m) => m[1]);
  const sections = outline?.sections || [];
  let covered = 0;
  for (const section of sections) {
    const title = String(section.title || "").trim();
    if (!title) continue;
    const short = title.split("：").pop()?.split(":").pop()?.trim() || title;
    if (headings.some((h) => (short && (h.includes(short) || short.includes(h.trim()))) || h.trim() === title)) covered += 1;
  }
  const knownIds = new Set(citations.map((c) => String(c.chunk_id || "")).filter(Boolean));
  const markers = new Set(Array.from(text.matchAll(/\[([A-Za-z0-9_-]{4,})\]/g)).map((m) => m[1]));
  const valid = Array.from(markers).filter((m) => knownIds.has(m));
  const invalid = knownIds.size ? Array.from(markers).filter((m) => !knownIds.has(m)).sort().slice(0, 10) : [];
  const codeBlocks = Math.floor((text.match(/```/g) || []).length / 2);
  const paragraphs = text.split(/\n\s*\n/).filter((p) => p.trim()).length;
  return {
    word_count: wordCount,
    target_word_count: Number(targetWordCount || 0),
    completion_ratio: targetWordCount ? Number((wordCount / targetWordCount).toFixed(3)) : 1,
    sections_total: sections.length,
    sections_covered: covered,
    section_coverage: sections.length ? Number((covered / sections.length).toFixed(3)) : 1,
    citations_available: knownIds.size,
    valid_citations: valid.length,
    invalid_citations: invalid,
    code_blocks: codeBlocks,
    paragraphs,
  };
}

export function ruleReview(metrics: ReviewMetrics): ReviewResult {
  let score = 100;
  const issues: ReviewIssue[] = [];
  if (metrics.section_coverage < 0.8) {
    score -= 20;
    issues.push({ severity: "high", type: "structure", message: `大纲章节覆盖率不足: ${metrics.sections_covered}/${metrics.sections_total}` });
  }
  if (metrics.target_word_count && metrics.completion_ratio < 0.6) {
    score -= 25;
    issues.push({ severity: "high", type: "length", message: `字数达成率不足: ${metrics.word_count}/${metrics.target_word_count}` });
  } else if (metrics.target_word_count && metrics.completion_ratio < 0.8) {
    score -= 10;
    issues.push({ severity: "medium", type: "length", message: `字数偏少: ${metrics.word_count}/${metrics.target_word_count}` });
  }
  if (metrics.citations_available && metrics.valid_citations === 0) {
    score -= 10;
    issues.push({ severity: "medium", type: "citation", message: "正文未引用检索到的资料" });
  }
  if (metrics.citations_available === 0) {
    score -= 5;
    issues.push({ severity: "low", type: "citation", message: "无可用引用资料（检索为空或已降级）" });
  }
  score = Math.max(0, Math.min(100, score));
  const approved = score >= 80 && !issues.some((i) => i.severity === "high");
  const summary = `结构覆盖 ${metrics.sections_covered}/${metrics.sections_total}，字数 ${metrics.word_count}，有效引用 ${metrics.valid_citations}，代码块 ${metrics.code_blocks}。`;
  return { score, approved, issues, summary, source: "rule", metrics };
}

export async function reviewDocument(
  opts: LlmInvokeOptions,
  input: { task_id: string; markdown: string; outline: Outline | null; citations: Citation[]; target_word_count: number },
): Promise<{ review: ReviewResult; usages: LlmUsageRecord[]; toolCalls: ToolCallRecord[] }> {
  const usages: LlmUsageRecord[] = [];
  const toolCalls: ToolCallRecord[] = [];
  const metrics = computeReviewMetrics(input.markdown, input.outline, input.citations, input.target_word_count);
  const fallback = ruleReview(metrics);
  const sectionTitles = (input.outline?.sections || []).map((s) => s.title).join(", ");
  try {
    const { payload, record, usage } = await llmGenerate(opts, {
      purpose: "review",
      prompt:
        `你是技术博客质量审核员。请审核下面的成稿并只返回 JSON：{"score": 0-100 的整数, "issues": [{"severity": "high|medium|low", "type": "...", "message": "..."}], "summary": "一句话结论"}。\n` +
        `大纲章节：${sectionTitles || "（无）"}\n客观指标：${JSON.stringify(metrics)}\n正文（截断）：\n${(input.markdown || "").slice(0, 6000)}`,
      json_mode: true,
      temperature: 0.2,
    });
    usages.push(usage);
    toolCalls.push(record);
    const parsed = payload?.ok && payload.json && typeof payload.json === "object" ? (payload.json as Record<string, unknown>) : null;
    if (parsed && typeof parsed.score === "number") {
      const issues: ReviewIssue[] = Array.isArray(parsed.issues)
        ? (parsed.issues as unknown[]).filter((i): i is Record<string, unknown> => Boolean(i && typeof i === "object")).slice(0, 20).map((i) => ({
            severity: String(i.severity || "low"),
            type: String(i.type || "general"),
            message: String(i.message || "").slice(0, 500),
          }))
        : [];
      let score = Math.max(0, Math.min(100, Math.round(parsed.score)));
      let approved = parsed.approved !== undefined ? Boolean(parsed.approved) && score >= 60 : score >= 80 && !issues.some((i) => i.severity === "high");
      for (const hard of fallback.issues.filter((i) => i.severity === "high")) {
        if (!issues.some((i) => i.type === hard.type && i.severity === "high")) {
          issues.push(hard);
          approved = false;
          score = Math.min(score, 70);
        }
      }
      return {
        review: { score, approved, issues, summary: String(parsed.summary || fallback.summary).slice(0, 500), source: "llm", metrics },
        usages,
        toolCalls,
      };
    }
    return { review: { ...fallback, degraded: Boolean(payload?.degraded) }, usages, toolCalls };
  } catch {
    return { review: { ...fallback, degraded: true }, usages, toolCalls };
  }
}

export function summarizeUsages(usages: LlmUsageRecord[], toolCalls: ToolCallRecord[]): {
  llm_calls: number;
  llm_cost_usd: number;
  llm_tokens: number;
  degraded_llm_calls: number;
  tool_calls: number;
  failed_tool_calls: number;
  by_purpose: Record<string, { calls: number; cost_usd: number; tokens: number }>;
} {
  const byPurpose: Record<string, { calls: number; cost_usd: number; tokens: number }> = {};
  let cost = 0;
  let tokens = 0;
  let degraded = 0;
  for (const u of usages) {
    cost += u.cost_usd;
    tokens += u.total_tokens;
    if (u.degraded) degraded += 1;
    const bucket = (byPurpose[u.purpose] ||= { calls: 0, cost_usd: 0, tokens: 0 });
    bucket.calls += 1;
    bucket.cost_usd = Number((bucket.cost_usd + u.cost_usd).toFixed(8));
    bucket.tokens += u.total_tokens;
  }
  return {
    llm_calls: usages.length,
    llm_cost_usd: Number(cost.toFixed(8)),
    llm_tokens: tokens,
    degraded_llm_calls: degraded,
    tool_calls: toolCalls.length,
    failed_tool_calls: toolCalls.filter((t) => t.status !== "ok").length,
    by_purpose: byPurpose,
  };
}
