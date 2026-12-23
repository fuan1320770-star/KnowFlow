/**
 * 发布侧确定性规则（Workflow 与测试共用）：
 * - 发布确认 Signal 去重（round + request_id）；
 * - 结果未知（超时/网络中断）时的对账决策：先核对远端状态，再决定重试或转人工；
 * - 远端回执分类：published / not_published / unknown。
 */
export type PublishDecision = "retry" | "manual" | "complete";

export interface PublishSignalState {
  awaitingRound: number;
  processedRequests: Set<string>;
  pendingDecision: { round: number; action: string; request_id: string; actor: string; comment: string } | null;
}

export function acceptPublishSignal(state: PublishSignalState, signal: {
  round: number;
  request_id: string;
  action: string;
  actor?: string;
  comment?: string;
}): boolean {
  const key = `${signal.round}:${signal.request_id}`;
  if (!signal.request_id) return false;
  if (signal.action !== "approve" && signal.action !== "reject") return false;
  if (state.processedRequests.has(key)) return false;
  if (signal.round !== state.awaitingRound) return false;
  state.processedRequests.add(key);
  state.pendingDecision = {
    round: signal.round,
    action: signal.action,
    request_id: signal.request_id,
    actor: signal.actor || "",
    comment: signal.comment || "",
  };
  return true;
}

/**
 * 结果未知后的决策（方案 §7 阶段 4：发布超时且结果未知时，先核对远端状态，再决定重试或转人工）。
 * @param reconcileStatus 远端核对结果
 * @param attemptsDone 已执行尝试次数
 * @param maxAttempts 允许的最大尝试次数
 */
export function decideAfterUncertain(reconcileStatus: string, attemptsDone: number, maxAttempts: number): PublishDecision {
  if (reconcileStatus === "published") return "complete";
  if (reconcileStatus === "not_published") {
    return attemptsDone < Math.max(1, maxAttempts) ? "retry" : "manual";
  }
  return "manual";
}

/** 明确失败（非结果未知）后的决策：可重试且仍有次数 → 重试，否则转人工。 */
export function decideAfterFailure(retryable: boolean, attemptsDone: number, maxAttempts: number): PublishDecision {
  return retryable && attemptsDone < Math.max(1, maxAttempts) ? "retry" : "manual";
}

/** 远端回执分类（纯函数，供 PythonBridge / Stagehand 驱动的回执解析复用）。 */
export function classifyRemoteReceipt(receipt: unknown, expected: { title: string; idempotencyKey?: string }): "published" | "not_published" | "unknown" {
  if (!receipt || typeof receipt !== "object") return "unknown";
  const r = receipt as Record<string, unknown>;
  const status = String(r.status || r.state || "").toLowerCase();
  if (r.idempotency_key && expected.idempotencyKey && String(r.idempotency_key) !== expected.idempotencyKey) {
    // 幂等标识不一致：不能视为同一次发布
    return status === "published" && r.url ? "published" : "unknown";
  }
  if (r.found === false || status === "not_found" || status === "not_published") return "not_published";
  if (r.url || r.remote_id || status === "published" || status === "found") {
    if (expected.title && r.title && String(r.title) !== expected.title) return "unknown";
    return "published";
  }
  return "unknown";
}
