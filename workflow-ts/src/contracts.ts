/**
 * 共享契约类型（Workflow / Activity / HTTP 接口）。
 * 与 Python 侧 workflow_engine 的契约一致（docs/plans/2026-12-23-phase0-baseline-inventory.md §5）。
 */

export const SCHEMA_VERSION = "workflow/v1";
export const EVENT_SCHEMA_VERSION = "progress-event/v1";

export interface BlogTaskInput {
  task_id: string;
  workflow_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  /** 已补齐的业务参数（展平值，来源与 config_version 存于 params_meta） */
  params: Record<string, unknown>;
  /** 参数来源与版本（silent-input 契约） */
  params_meta?: Record<string, unknown>;
  config_version?: string;
  /** 是否交互式（等待大纲确认）；mini 或 OUTLINE_AUTO_CONFIRM 时自动确认 */
  interactive?: boolean;
  /** 审批超时（秒） */
  approval_timeout_seconds?: number;
  schema_version?: string;
}

export interface OutlineSection {
  id: string;
  title: string;
  content_outline?: string;
  target_words?: number;
}

export interface Outline {
  title: string;
  sections: OutlineSection[];
}

export interface ApprovalSignal {
  task_id: string;
  round: number;
  request_id: string;
  action: string; // accept | edit
  outline?: Partial<Outline> | null;
  actor?: string;
}

export interface Citation {
  chunk_id: string;
  document_id: string;
  title: string;
  content: string;
  score: number;
}

export interface RagRetrieveResult {
  results: Citation[];
  no_answer: boolean;
}

export interface WriteSectionResult {
  section_id: string;
  title: string;
  markdown: string;
  word_count: number;
}

export interface SectionDraft {
  section_id: string;
  title: string;
  markdown: string;
  word_count: number;
  citations: string[];
}

export interface BlogResultPayload {
  history_id?: string;
  result_ref?: string;
  topic: string;
  article_type: string;
  target_length: string;
  markdown_content: string;
  outline?: Outline;
  sections_count: number;
  word_count: number;
  citations: Citation[];
  images_count?: number;
  code_blocks_count?: number;
  review_score?: number;
  review_approved?: boolean;
  degraded?: boolean;
}

export interface ResearchResult {
  topic: string;
  queries: string[];
  queries_source: string;
  sources: string[];
  citations: Citation[];
  summary: string;
  key_points: string[];
  gaps: string[];
  digest_source: string;
  degraded: boolean;
}

export interface ReviewMetrics {
  word_count: number;
  target_word_count: number;
  completion_ratio: number;
  sections_total: number;
  sections_covered: number;
  section_coverage: number;
  citations_available: number;
  valid_citations: number;
  invalid_citations: string[];
  code_blocks: number;
  paragraphs: number;
}

export interface ReviewIssue {
  severity: "high" | "medium" | "low" | string;
  type: string;
  message: string;
}

export interface ReviewResult {
  score: number;
  approved: boolean;
  issues: ReviewIssue[];
  summary: string;
  source: string;
  metrics?: ReviewMetrics;
  degraded?: boolean;
}

export interface LlmGenerateResult {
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

export interface ProgressEvent {
  task_id: string;
  event_id: string;
  type: "progress" | "outline_ready" | "awaiting_approval" | "outline_confirmed" | "section_done" | "complete" | "cancelled" | "error" | "heartbeat";
  seq: number;
  data: Record<string, unknown>;
  ts: string;
}

// ── 阶段 4：企业审核流（TS Temporal 迁移）──

export interface EnterpriseReviewInput {
  run_id: string;
  workflow_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  template_id: string;
  name: string;
  input: Record<string, unknown>;
  approval_timeout_seconds?: number;
  max_rounds?: number;
  schema_version?: string;
}

export interface EnterpriseApprovalSignal {
  run_id: string;
  round: number;
  request_id: string;
  action: "approve" | "revise" | "reject";
  comment?: string;
  actor?: string;
}

export interface EnterpriseEvidence {
  document_id: string;
  chunk_id: string;
  title: string;
  content: string;
  score?: number;
}

export interface EnterpriseRetrieveResult {
  results: EnterpriseEvidence[];
  degraded?: boolean;
  generation_step?: string;
  quality_check_enabled?: boolean;
  required_sections?: string[];
  template_id?: string;
}

export interface EnterpriseDraftResult {
  draft: string;
  source?: string;
  citations?: EnterpriseEvidence[];
  degraded?: boolean;
  generation_step?: string;
  template_id?: string;
}

export interface EnterpriseQualityCheckCheck {
  name: string;
  passed: boolean;
  detail: string;
}

export interface EnterpriseQualityCheckResult {
  template_id?: string;
  status: string;
  skipped?: boolean;
  checks?: EnterpriseQualityCheckCheck[];
  issues?: string[];
  issue_count?: number;
  checked_at?: string;
}

// ── 阶段 4：Stagehand 浏览器发布（账号隔离 / 发布确认 / 远端回执对账）──

export interface PublishJobInput {
  job_id: string;
  workflow_id: string;
  tenant_id: string;
  workspace_id: string;
  user_id: string;
  platform: string;
  account_id?: string;
  title: string;
  content: string;
  tags?: string[];
  category?: string;
  article_type?: string;
  pub_type?: string;
  history_id?: string;
  approval_timeout_seconds?: number;
  max_attempts?: number;
  schema_version?: string;
}

export interface PublishConfirmationSignal {
  job_id: string;
  round: number;
  request_id: string;
  action: "approve" | "reject";
  actor?: string;
  comment?: string;
}

export interface PublishAccountResolution {
  ok: boolean;
  platform?: string;
  account_ref?: string;
  storage_state_path?: string;
  isolated?: boolean;
  error?: string;
  code?: string;
}

export interface PublishExecuteResult {
  success: boolean;
  url?: string;
  message?: string;
  remote_id?: string;
  receipt?: Record<string, unknown>;
  /** 结果未知（超时/网络中断等）：先核对远端状态，再决定重试或转人工 */
  uncertain?: boolean;
  already_published?: boolean;
  error?: string;
  code?: string;
}

export interface PublishReconcileResult {
  status: "published" | "not_published" | "unknown";
  url?: string;
  remote_id?: string;
  detail?: string;
  receipt?: Record<string, unknown>;
}
