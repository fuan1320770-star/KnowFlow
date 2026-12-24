/**
 * 工具分派器（Activity 内执行）：按工具注册表的权限/超时/重试/幂等策略执行，
 * 调用 Python 适配器（版本化检索接口 / 兼容生成步骤）并记录审计与成本。
 */
import { callPython, AdapterConfig, adapterConfigFromEnv, AdapterError } from "../adapters/python.js";
import { getTool, validateToolArgs } from "../tools.js";
import type { Citation, RagRetrieveResult, WriteSectionResult } from "../contracts.js";

export interface TaskIdentity {
  task_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  /** 调用方已确认具备的操作权限（由 Python 按任务映射与当前权限校验） */
  permissions: string[];
}

export interface ToolCallRecord {
  task_id: string;
  logical_step_id: string;
  tool: string;
  version: string;
  args: Record<string, unknown>;
  status: "ok" | "rejected" | "failed";
  attempts: number;
  latency_ms: number;
  idempotency_key: string;
  error?: string;
}

export interface ToolInvokeContext {
  identity: TaskIdentity;
  logicalStepId: string;
  /** 稳定调用标识（重试沿用） */
  idempotencyKey: string;
  cfg?: AdapterConfig;
  sleep?: (ms: number) => Promise<void>;
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

export async function invokeTool<T>(
  toolName: string,
  args: Record<string, unknown>,
  ctx: ToolInvokeContext,
): Promise<{ result: T; record: ToolCallRecord }> {
  const tool = getTool(toolName);
  if (!tool) throw new Error(`unknown tool: ${toolName}`);
  const started = Date.now();
  const validation = validateToolArgs(tool, args);
  if (validation.length) {
    const record: ToolCallRecord = {
      task_id: ctx.identity.task_id,
      logical_step_id: ctx.logicalStepId,
      tool: tool.name,
      version: tool.version,
      args,
      status: "rejected",
      attempts: 0,
      latency_ms: Date.now() - started,
      idempotency_key: ctx.idempotencyKey,
      error: validation.join("; "),
    };
    throw Object.assign(new Error(`tool args rejected: ${validation.join("; ")}`), { record });
  }
  // 权限校验：服务端核验当前空间权限（缺失直接拒绝，不调用外部）
  if (!ctx.identity.permissions.includes(tool.policy.requiredPermission)) {
    const record: ToolCallRecord = {
      task_id: ctx.identity.task_id,
      logical_step_id: ctx.logicalStepId,
      tool: tool.name,
      version: tool.version,
      args,
      status: "rejected",
      attempts: 0,
      latency_ms: Date.now() - started,
      idempotency_key: ctx.idempotencyKey,
      error: `permission denied: ${tool.policy.requiredPermission}`,
    };
    throw Object.assign(new Error(`permission denied: ${tool.policy.requiredPermission}`), { record });
  }
  const cfg = ctx.cfg || adapterConfigFromEnv();
  const sleep = ctx.sleep || defaultSleep;
  let lastError: Error | null = null;
  let attempts = 0;
  for (let i = 0; i < tool.policy.maxAttempts; i++) {
    attempts += 1;
    try {
      const result = await executeToolCall<T>(tool.name, args, ctx.identity, cfg, ctx.idempotencyKey, tool.policy.timeoutMs);
      const record: ToolCallRecord = {
        task_id: ctx.identity.task_id,
        logical_step_id: ctx.logicalStepId,
        tool: tool.name,
        version: tool.version,
        args,
        status: "ok",
        attempts,
        latency_ms: Date.now() - started,
        idempotency_key: ctx.idempotencyKey,
      };
      return { result, record };
    } catch (err) {
      lastError = err as Error;
      // 4xx 业务拒绝不重试
      if (err instanceof AdapterError && err.statusCode >= 400 && err.statusCode < 500) break;
      if (i + 1 < tool.policy.maxAttempts) {
        await sleep(tool.policy.backoffBaseMs * Math.pow(2, i));
      }
    }
  }
  const record: ToolCallRecord = {
    task_id: ctx.identity.task_id,
    logical_step_id: ctx.logicalStepId,
    tool: tool.name,
    version: tool.version,
    args,
    status: "failed",
    attempts,
    latency_ms: Date.now() - started,
    idempotency_key: ctx.idempotencyKey,
    error: lastError?.message || "tool call failed",
  };
  throw Object.assign(lastError instanceof Error ? lastError : new Error("tool call failed"), { record });
}

async function executeToolCall<T>(
  name: string,
  args: Record<string, unknown>,
  identity: TaskIdentity,
  cfg: AdapterConfig,
  idempotencyKey: string,
  timeoutMs: number,
): Promise<T> {
  const effectiveCfg = { ...cfg, timeoutMs: Math.max(cfg.timeoutMs, timeoutMs) };
  const base = {
    task_id: identity.task_id,
    tenant_id: identity.tenant_id,
    workspace_id: identity.workspace_id,
    user_id: identity.user_id,
    idempotency_key: idempotencyKey,
  };
  if (name === "rag_retrieve") {
    const payload = { ...base, query: String(args.query ?? ""), top_k: Number(args.top_k ?? 6) };
    const resp = await callPython<RagRetrieveResult>("POST", "/internal/workflow/rag/retrieve", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "write_section") {
    const payload = {
      ...base,
      section_id: String(args.section_id ?? ""),
      title: String(args.title ?? ""),
      outline: String(args.outline ?? ""),
      citations: String(args.citations ?? ""),
      topic: String(args.topic ?? ""),
      article_type: String(args.article_type ?? "tutorial"),
    };
    const resp = await callPython<WriteSectionResult>("POST", "/internal/workflow/compat/write-section", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "research") {
    const payload = {
      ...base,
      topic: String(args.topic ?? ""),
      article_type: String(args.article_type ?? "tutorial"),
      target_audience: String(args.target_audience ?? "intermediate"),
      top_k: Number(args.top_k ?? 4),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/compat/research", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "review") {
    const payload = {
      ...base,
      markdown: String(args.markdown ?? ""),
      outline: (args.outline as Record<string, unknown>) || {},
      citations: (args.citations as unknown[]) || [],
      target_word_count: Number(args.target_word_count ?? 0),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/compat/review", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "llm_generate") {
    const payload = {
      ...base,
      purpose: String(args.purpose ?? ""),
      messages: [{ role: "user", content: String(args.prompt ?? "") }],
      json_mode: Boolean(args.json_mode ?? false),
      temperature: args.temperature === undefined ? 0.7 : Number(args.temperature),
      model: String(args.model ?? ""),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/compat/llm", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "enterprise_retrieve") {
    const payload = { ...base, run_id: String(args.run_id ?? ""), topic: String(args.topic ?? ""), department: String(args.department ?? "") };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/enterprise/retrieve", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "enterprise_draft") {
    const payload = {
      ...base,
      run_id: String(args.run_id ?? ""),
      template_id: String(args.template_id ?? ""),
      topic: String(args.topic ?? ""),
      evidence: String(args.evidence ?? ""),
      round: Number(args.round ?? 0),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/enterprise/draft", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "enterprise_quality_check") {
    const payload = { ...base, run_id: String(args.run_id ?? ""), draft: String(args.draft ?? ""), round: Number(args.round ?? 0) };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/enterprise/quality-check", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "publish_account_resolve") {
    const payload = { ...base, job_id: String(args.job_id ?? ""), platform: String(args.platform ?? ""), account_id: String(args.account_id ?? "") };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/publish/account/resolve", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "publish_confirm") {
    const payload = {
      ...base,
      job_id: String(args.job_id ?? ""),
      round: Number(args.round ?? 0),
      request_id: String(args.request_id ?? ""),
      action: String(args.action ?? ""),
      actor: String(args.actor ?? ""),
      platform: String(args.platform ?? ""),
      account_ref: String(args.account_ref ?? ""),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/publish/confirm", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "browser_publish") {
    const payload = {
      ...base,
      job_id: String(args.job_id ?? ""),
      platform: String(args.platform ?? ""),
      title: String(args.title ?? ""),
      content: String(args.content ?? ""),
      account_ref: String(args.account_ref ?? ""),
      confirmation_request_id: String(args.confirmation_request_id ?? ""),
      attempt: Number(args.attempt ?? 1),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/publish/execute", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  if (name === "publish_reconcile") {
    const payload = {
      ...base,
      job_id: String(args.job_id ?? ""),
      platform: String(args.platform ?? ""),
      title: String(args.title ?? ""),
      account_ref: String(args.account_ref ?? ""),
      idempotency_key: String(args.idempotency_key ?? idempotencyKey),
    };
    const resp = await callPython<Record<string, unknown>>("POST", "/internal/workflow/publish/reconcile", payload, effectiveCfg, idempotencyKey);
    return resp as unknown as T;
  }
  throw new AdapterError(`unsupported tool: ${name}`, 400, false);
}

export function citationsToText(citations: Citation[]): string {
  return citations
    .slice(0, 8)
    .map((c, idx) => `[${idx + 1}] ${c.title || c.document_id}: ${(c.content || "").slice(0, 600)}`)
    .join("\n");
}
