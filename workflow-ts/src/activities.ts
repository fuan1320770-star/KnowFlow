/**
 * Temporal Activity：模型与工具执行全部在 Activity 内完成，使工作流重放能够使用已记录的结果。
 * - plan_outline       生成大纲（兼容 Activity：调用 Python 现有规划步骤，或 TS 直接生成）
 * - rag_retrieve       章节检索（版本化 Python RAG 接口）
 * - write_section      章节写作（工具分派 write_section）
 * - assemble_blog      组装成稿
 * - emit_progress      上报应用进度事件（TS -> Python 事件接收接口）
 * - report_terminal    终态回写（TS -> Python，Python 幂等结算配额）
 */
import { ApplicationFailure, Context } from "@temporalio/activity";
import { callPython, adapterConfigFromEnv } from "./adapters/python.js";
import { invokeTool, citationsToText, ToolCallRecord, TaskIdentity } from "./agents/generation-agent.js";
import type { Outline, OutlineSection, Citation, ProgressEvent, BlogResultPayload, SectionDraft, RagRetrieveResult } from "./contracts.js";

export interface ProgressInput {
  task_id: string;
  event_id: string;
  type: ProgressEvent["type"];
  seq: number;
  data: Record<string, unknown>;
}

function identityFor(taskId: string, tenantId: string, workspaceId: string, userId: string): TaskIdentity {
  return {
    task_id: taskId,
    tenant_id: tenantId,
    workspace_id: workspaceId,
    user_id: userId,
    permissions: (process.env.WORKFLOW_TS_PERMISSIONS || "kb:read,generate:write").split(",").map((s) => s.trim()).filter(Boolean),
  };
}

export async function emitProgress(input: ProgressInput): Promise<{ accepted: boolean }> {
  const cfg = adapterConfigFromEnv();
  const event = {
    task_id: input.task_id,
    event_id: input.event_id,
    type: input.type,
    seq: input.seq,
    data: input.data,
    ts: new Date().toISOString(),
  };
  // 进度事件只是展示用：失败后按 Temporal 策略重试，重试耗尽也只吞掉错误（不阻塞主流程）
  const attempt = Context.current().info.attempt;
  try {
    return await callPython<{ accepted: boolean }>("POST", "/internal/workflow/events", event, cfg, input.event_id);
  } catch (err) {
    if (attempt >= 3) {
      return { accepted: false };
    }
    throw ApplicationFailure.retryable(`emit progress failed: ${(err as Error).message}`);
  }
}

export interface PlanOutlineInput {
  task_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  topic: string;
  article_type: string;
  target_length: string;
  approval_timeout_seconds?: number;
}

export async function planOutline(input: PlanOutlineInput): Promise<Outline> {
  const cfg = adapterConfigFromEnv();
  const payload = {
    task_id: input.task_id,
    tenant_id: input.tenant_id,
    workspace_id: input.workspace_id,
    user_id: input.user_id,
    topic: input.topic,
    article_type: input.article_type,
    target_length: input.target_length,
  };
  const resp = await callPython<{ outline: Outline }>("POST", "/internal/workflow/compat/plan-outline", payload, cfg, `${input.task_id}:outline`);
  const outline = resp?.outline;
  if (!outline || !Array.isArray(outline.sections) || outline.sections.length === 0) {
    throw ApplicationFailure.nonRetryable("outline generation returned empty sections");
  }
  return outline;
}

export interface RagRetrieveInput {
  task_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  section_id: string;
  query: string;
  top_k?: number;
}

export async function ragRetrieveActivity(input: RagRetrieveInput): Promise<RagRetrieveResult> {
  const identity = identityFor(input.task_id, input.tenant_id, input.workspace_id, input.user_id);
  const { result } = await invokeTool<RagRetrieveResult>(
    "rag_retrieve",
    { query: input.query, top_k: input.top_k ?? 6 },
    { identity, logicalStepId: `section:${input.section_id}:retrieve`, idempotencyKey: `${input.task_id}:${input.section_id}:rag` },
  );
  return { results: result.results || [], no_answer: Boolean(result.no_answer) };
}

export interface WriteSectionInput {
  task_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  section: OutlineSection;
  outline: Outline;
  topic: string;
  article_type: string;
  citations?: Citation[];
  previous_summary?: string;
}

export interface WriteSectionOutput extends SectionDraft {
  tool_calls: ToolCallRecord[];
}

export async function writeSectionActivity(input: WriteSectionInput): Promise<WriteSectionOutput> {
  const identity = identityFor(input.task_id, input.tenant_id, input.workspace_id, input.user_id);
  const { result, record } = await invokeTool<{ section_id: string; title: string; markdown: string; word_count: number }>(
    "write_section",
    {
      section_id: input.section.id,
      title: input.section.title,
      outline: input.section.content_outline || "",
      citations: citationsToText(input.citations || []),
      topic: input.topic,
      article_type: input.article_type,
    },
    { identity, logicalStepId: `section:${input.section.id}:write`, idempotencyKey: `${input.task_id}:${input.section.id}:write` },
  );
  return {
    section_id: input.section.id,
    title: result.title || input.section.title,
    markdown: result.markdown || "",
    word_count: Number(result.word_count || (result.markdown || "").length),
    citations: (input.citations || []).map((c) => c.chunk_id),
    tool_calls: [record],
  };
}

export interface AssembleInput {
  task_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  topic: string;
  article_type: string;
  target_length: string;
  outline: Outline;
  sections: SectionDraft[];
  citations: Citation[];
}

export async function assembleBlogActivity(input: AssembleInput): Promise<BlogResultPayload> {
  const parts: string[] = [];
  parts.push(`# ${input.outline.title || input.topic}\n`);
  for (const section of input.sections) {
    const heading = section.markdown.trimStart().startsWith("#") ? "" : `## ${section.title}\n\n`;
    parts.push(`${heading}${section.markdown.trim()}\n`);
  }
  const markdown = parts.join("\n");
  const wordCount = input.sections.reduce((sum, s) => sum + (s.word_count || s.markdown.length), 0);
  const payload: BlogResultPayload = {
    history_id: input.task_id,
    result_ref: input.task_id,
    topic: input.topic,
    article_type: input.article_type,
    target_length: input.target_length,
    markdown_content: markdown,
    outline: input.outline,
    sections_count: input.sections.length,
    word_count: wordCount,
    citations: input.citations,
    images_count: 0,
    code_blocks_count: 0,
  };
  // 通过 Python 兼容接口组装产物（包含落库与产物附件），失败时使用本地组装结果
  try {
    const cfg = adapterConfigFromEnv();
    const resp = await callPython<{ result_ref?: string; history_id?: string }>(
      "POST",
      "/internal/workflow/compat/assemble",
      { task_id: input.task_id, tenant_id: input.tenant_id, workspace_id: input.workspace_id, user_id: input.user_id, result: payload },
      cfg,
      `${input.task_id}:assemble`,
    );
    if (resp?.result_ref) payload.result_ref = resp.result_ref;
    if (resp?.history_id) payload.history_id = resp.history_id;
  } catch (err) {
    // 组装本地结果可用，但落库失败必须上抛让 Temporal 重试（避免终态无产物）
    throw ApplicationFailure.retryable(`assemble persist failed: ${(err as Error).message}`);
  }
  return payload;
}

export interface TerminalInput {
  task_id: string;
  status: "completed" | "failed" | "cancelled";
  result_ref?: string;
  result_payload?: BlogResultPayload | null;
  error?: string;
  detail?: string;
  output_word_count?: number;
}

export async function reportTerminalActivity(input: TerminalInput): Promise<{ settled: boolean }> {
  const cfg = adapterConfigFromEnv();
  return callPython<{ settled: boolean }>(
    "POST",
    "/internal/workflow/terminal",
    {
      task_id: input.task_id,
      status: input.status,
      result_ref: input.result_ref || "",
      result_payload: input.result_payload || null,
      error: input.error || "",
      detail: input.detail || "",
      output_word_count: input.output_word_count,
    },
    cfg,
    `${input.task_id}:terminal:${input.status}`,
  );
}
