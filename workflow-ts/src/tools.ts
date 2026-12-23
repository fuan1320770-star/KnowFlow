/**
 * 工具注册表（方案 §8.1）：工具名称、版本、业务参数 Schema、返回值、权限要求、超时、重试与幂等策略。
 * 工具由工作流代码调度 Activity，Agent 在 Activity 内使用该步骤授权的工具。
 * 连接 Python 的适配器（rag_retrieve 等）负责调用版本化检索接口或业务接口。
 */
export interface ToolPolicy {
  /** 超时（毫秒） */
  timeoutMs: number;
  /** 最大尝试次数（含首次） */
  maxAttempts: number;
  /** 重试退避基数（毫秒） */
  backoffBaseMs: number;
  /** 幂等策略：按稳定调用标识去重 */
  idempotent: boolean;
  /** 是否有副作用（副作用工具执行前完成授权与必要确认） */
  sideEffect: boolean;
  /** 权限要求：必须满足的角色/空间能力 */
  requiredPermission: string;
}

export interface ToolArgSchema {
  type: "object";
  properties: Record<string, { type: string; description?: string; minLength?: number; maxLength?: number }>;
  required: string[];
}

export interface ToolDefinition {
  name: string;
  version: string;
  description: string;
  argsSchema: ToolArgSchema;
  /** 返回值描述（文档用途） */
  returns: string;
  policy: ToolPolicy;
}

export const TOOLS: Record<string, ToolDefinition> = {
  rag_retrieve: {
    name: "rag_retrieve",
    version: "v1",
    description: "调用 Python 版本化检索接口（受权限约束的引用结果）",
    argsSchema: {
      type: "object",
      properties: {
        query: { type: "string", minLength: 1, maxLength: 512 },
        top_k: { type: "number" },
      },
      required: ["query"],
    },
    returns: "{ results: [{ chunk_id, document_id, title, content, score }], no_answer }",
    policy: { timeoutMs: 30_000, maxAttempts: 2, backoffBaseMs: 300, idempotent: true, sideEffect: false, requiredPermission: "kb:read" },
  },
  research: {
    name: "research",
    version: "v1",
    description: "调研节点：检索词生成 + 权限受限 RAG 引用 + 摘要蒸馏",
    argsSchema: {
      type: "object",
      properties: {
        topic: { type: "string", minLength: 1, maxLength: 256 },
        article_type: { type: "string" },
        target_audience: { type: "string" },
        top_k: { type: "number" },
      },
      required: ["topic"],
    },
    returns: "{ research: { queries, citations, summary, key_points, gaps, degraded } }",
    policy: { timeoutMs: 90_000, maxAttempts: 2, backoffBaseMs: 500, idempotent: true, sideEffect: false, requiredPermission: "kb:read" },
  },
  review: {
    name: "review",
    version: "v1",
    description: "审校节点：客观指标 + LLM 质量复核（降级时确定性兜底）",
    argsSchema: {
      type: "object",
      properties: {
        markdown: { type: "string", minLength: 1 },
        target_word_count: { type: "number" },
      },
      required: ["markdown"],
    },
    returns: "{ review: { score, approved, issues, summary, metrics, source } }",
    policy: { timeoutMs: 120_000, maxAttempts: 2, backoffBaseMs: 500, idempotent: true, sideEffect: false, requiredPermission: "generate:write" },
  },
  llm_generate: {
    name: "llm_generate",
    version: "v1",
    description: "模型调用（经 Python LlmGateway：ModelGuard 网关 + 审计 + 成本观测）",
    argsSchema: {
      type: "object",
      properties: {
        purpose: { type: "string", minLength: 1, maxLength: 64 },
        prompt: { type: "string", minLength: 1 },
        json_mode: { type: "boolean" },
        temperature: { type: "number" },
        model: { type: "string" },
      },
      required: ["purpose", "prompt"],
    },
    returns: "{ ok, content, json, degraded, model, usage, cost_usd, latency_ms, error }",
    policy: { timeoutMs: 150_000, maxAttempts: 2, backoffBaseMs: 800, idempotent: true, sideEffect: false, requiredPermission: "generate:write" },
  },
  write_section: {
    name: "write_section",
    version: "v1",
    description: "章节写作（LLM 生成，带引用）",
    argsSchema: {
      type: "object",
      properties: {
        section_id: { type: "string", minLength: 1 },
        title: { type: "string", minLength: 1 },
        outline: { type: "string" },
        citations: { type: "string" },
      },
      required: ["section_id", "title"],
    },
    returns: "{ section_id, title, markdown, word_count }",
    policy: { timeoutMs: 120_000, maxAttempts: 2, backoffBaseMs: 500, idempotent: true, sideEffect: false, requiredPermission: "generate:write" },
  },
};

export function getTool(name: string): ToolDefinition | undefined {
  return TOOLS[name];
}

export function listTools(): ToolDefinition[] {
  return Object.values(TOOLS);
}

/** 按 Schema 校验业务参数（必填、类型、长度）；缺失必填返回 errors。 */
export function validateToolArgs(tool: ToolDefinition, args: Record<string, unknown>): string[] {
  const errors: string[] = [];
  const schema = tool.argsSchema;
  for (const required of schema.required) {
    const value = args[required];
    if (value === undefined || value === null || value === "") {
      errors.push(`missing required arg: ${required}`);
    }
  }
  for (const [key, prop] of Object.entries(schema.properties)) {
    const value = args[key];
    if (value === undefined || value === null) continue;
    const actualType = Array.isArray(value) ? "array" : typeof value;
    if (prop.type === "number" && actualType !== "number") {
      errors.push(`arg ${key} must be number`);
      continue;
    }
    if (prop.type === "boolean" && actualType !== "boolean") {
      errors.push(`arg ${key} must be boolean`);
      continue;
    }
    if (prop.type === "string") {
      if (actualType !== "string") {
        errors.push(`arg ${key} must be string`);
        continue;
      }
      const text = value as string;
      if (prop.minLength !== undefined && text.length < prop.minLength) errors.push(`arg ${key} too short`);
      if (prop.maxLength !== undefined && text.length > prop.maxLength) errors.push(`arg ${key} too long`);
    }
  }
  return errors;
}
