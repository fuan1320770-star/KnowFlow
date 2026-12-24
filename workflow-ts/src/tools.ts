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
  /** 显式确认：有副作用的高影响工具执行前必须完成人工确认（阶段 4：发布确认） */
  confirmationRequired?: boolean;
  /** 结果未知时先核对远端状态，再决定重试或转人工（阶段 4：发布回执对账） */
  reconcileBeforeRetry?: boolean;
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
  // ── 阶段 4：企业审核流（统一工具契约；权限/参数来源/步骤幂等由服务端核验）──
  enterprise_retrieve: {
    name: "enterprise_retrieve",
    version: "v1",
    description: "企业审核流检索：按运行所属部门与显式文档 ID 加载授权知识（受权限约束）",
    argsSchema: {
      type: "object",
      properties: {
        run_id: { type: "string", minLength: 1, maxLength: 128 },
        topic: { type: "string", maxLength: 512 },
        department: { type: "string", maxLength: 128 },
      },
      required: ["run_id"],
    },
    returns: "{ results: [{ document_id, chunk_id, title, content, score }], degraded }",
    policy: { timeoutMs: 60_000, maxAttempts: 2, backoffBaseMs: 500, idempotent: true, sideEffect: false, requiredPermission: "kb:read" },
  },
  enterprise_draft: {
    name: "enterprise_draft",
    version: "v1",
    description: "企业审核流内容生成：按模板提示词（知识问答/方案提案/文档审查）仅依据授权资料生成带 [document_id:chunk_id] 引用的结构化内容（可追溯回退）",
    argsSchema: {
      type: "object",
      properties: {
        run_id: { type: "string", minLength: 1, maxLength: 128 },
        template_id: { type: "string", maxLength: 64 },
        topic: { type: "string", maxLength: 512 },
        evidence: { type: "string", maxLength: 200_000 },
      },
      required: ["run_id", "topic"],
    },
    returns: "{ draft, source, citations, degraded, generation_step, template_id }",
    policy: { timeoutMs: 150_000, maxAttempts: 2, backoffBaseMs: 800, idempotent: true, sideEffect: false, requiredPermission: "generate:write" },
  },
  enterprise_quality_check: {
    name: "enterprise_quality_check",
    version: "v1",
    description: "企业审核流质量检查（确定性规则）：必需章节、引用标记、最小长度；仅对含 quality_check 步骤的模板生效",
    argsSchema: {
      type: "object",
      properties: {
        run_id: { type: "string", minLength: 1, maxLength: 128 },
        draft: { type: "string", maxLength: 200_000 },
        round: { type: "number" },
      },
      required: ["run_id"],
    },
    returns: "{ template_id, status, skipped, checks: [{ name, passed, detail }], issues, issue_count }",
    policy: { timeoutMs: 30_000, maxAttempts: 2, backoffBaseMs: 300, idempotent: true, sideEffect: false, requiredPermission: "generate:write" },
  },
  // ── 阶段 4：浏览器发布（账号隔离 / 显式确认 / 远端回执对账）──
  publish_account_resolve: {
    name: "publish_account_resolve",
    version: "v1",
    description: "发布账号解析：按租户/空间/用户/平台解析隔离的账号登录态（不信任调用方传入路径）",
    argsSchema: {
      type: "object",
      properties: {
        platform: { type: "string", minLength: 1, maxLength: 64 },
        account_id: { type: "string", maxLength: 128 },
        job_id: { type: "string", maxLength: 128 },
      },
      required: ["platform"],
    },
    returns: "{ ok, platform, account_ref, storage_state_path, isolated, error, code }",
    policy: { timeoutMs: 15_000, maxAttempts: 2, backoffBaseMs: 300, idempotent: true, sideEffect: false, requiredPermission: "publish:write" },
  },
  publish_confirm: {
    name: "publish_confirm",
    version: "v1",
    description: "发布确认：记录显式确认（人工确认回执），发布执行前必须完成；未确认不得执行 browser_publish",
    argsSchema: {
      type: "object",
      properties: {
        job_id: { type: "string", minLength: 1, maxLength: 128 },
        round: { type: "number" },
        request_id: { type: "string", minLength: 1, maxLength: 128 },
        action: { type: "string", minLength: 1, maxLength: 32 },
        actor: { type: "string", maxLength: 128 },
        platform: { type: "string", maxLength: 64 },
        account_ref: { type: "string", maxLength: 128 },
      },
      required: ["job_id", "request_id", "action"],
    },
    returns: "{ recorded, job_id, round, request_id, action, actor, scope }",
    policy: { timeoutMs: 15_000, maxAttempts: 2, backoffBaseMs: 300, idempotent: true, sideEffect: false, requiredPermission: "publish:confirm" },
  },
  browser_publish: {
    name: "browser_publish",
    version: "v1",
    description: "浏览器发布（Stagehand/Playwright 配置驱动）：按解析后的隔离账号执行一次发布；结果未知时进入回执对账",
    argsSchema: {
      type: "object",
      properties: {
        job_id: { type: "string", minLength: 1, maxLength: 128 },
        platform: { type: "string", minLength: 1, maxLength: 64 },
        title: { type: "string", minLength: 1, maxLength: 300 },
        content: { type: "string", minLength: 1 },
        account_ref: { type: "string", maxLength: 128 },
        confirmation_request_id: { type: "string", minLength: 1, maxLength: 128 },
        attempt: { type: "number" },
      },
      required: ["job_id", "platform", "title", "content", "confirmation_request_id"],
    },
    returns: "{ success, url, remote_id, message, receipt, uncertain, already_published, error, code }",
    policy: {
      timeoutMs: 180_000,
      maxAttempts: 1,
      backoffBaseMs: 0,
      idempotent: true,
      sideEffect: true,
      requiredPermission: "publish:write",
      confirmationRequired: true,
      reconcileBeforeRetry: true,
    },
  },
  publish_reconcile: {
    name: "publish_reconcile",
    version: "v1",
    description: "发布回执对账：查询远端平台是否已有本次发布（按幂等调用标识/标题匹配），决定重试或转人工",
    argsSchema: {
      type: "object",
      properties: {
        job_id: { type: "string", minLength: 1, maxLength: 128 },
        platform: { type: "string", minLength: 1, maxLength: 64 },
        title: { type: "string", minLength: 1, maxLength: 300 },
        account_ref: { type: "string", maxLength: 128 },
        idempotency_key: { type: "string", maxLength: 200 },
      },
      required: ["job_id", "platform", "title"],
    },
    returns: "{ status: published|not_published|unknown, url, remote_id, detail, receipt }",
    policy: { timeoutMs: 60_000, maxAttempts: 2, backoffBaseMs: 500, idempotent: true, sideEffect: false, requiredPermission: "publish:write" },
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
