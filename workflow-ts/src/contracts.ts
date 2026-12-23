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
