/**
 * 企业审核流状态机的确定性规则（Workflow 与测试共用；不依赖任何运行时 API）。
 * 审批 Signal 去重：同一 (round, request_id) 只生效一次；旧轮次 Signal 忽略。
 */
export type EnterpriseAction = "approve" | "revise" | "reject";

export interface EnterpriseDecision {
  round: number;
  action: string;
  comment: string;
  actor: string;
  request_id: string;
}

export interface EnterpriseSignalState {
  awaitingRound: number;
  processedRequests: Set<string>;
  pendingDecision: EnterpriseDecision | null;
}

export const ENTERPRISE_ACTIONS: ReadonlyArray<string> = ["approve", "revise", "reject"];

/** 处理审批 Signal：返回是否被接受（去重/旧轮次返回 false）。 */
export function acceptEnterpriseSignal(state: EnterpriseSignalState, signal: {
  round: number;
  request_id: string;
  action: string;
  comment?: string;
  actor?: string;
}): boolean {
  const key = `${signal.round}:${signal.request_id}`;
  if (!signal.request_id) return false;
  if (!ENTERPRISE_ACTIONS.includes(signal.action)) return false;
  if (state.processedRequests.has(key)) return false;
  if (signal.round !== state.awaitingRound) return false;
  state.processedRequests.add(key);
  state.pendingDecision = {
    round: signal.round,
    action: signal.action,
    comment: signal.comment || "",
    actor: signal.actor || "",
    request_id: signal.request_id,
  };
  return true;
}

/** 非人工审核步骤（与旧执行器一致：intake/retrieve/draft/analyze/quality_check 完成后等待人工审核）。 */
export function nonReviewSteps(steps: string[]): string[] {
  return steps.filter((s) => s !== "human_review");
}

export function buildStepsForReview(steps: string[], revisionRound: number): Array<{ name: string; status: string }> {
  return steps.map((name) => {
    if (name === "human_review") return { name, status: "pending" };
    if (name === "draft" && revisionRound > 0) return { name, status: "completed" };
    return { name, status: "completed" };
  });
}

/** 修订轮次是否已达上限（超过则转失败/人工）。 */
export function canRevise(revisionRound: number, maxRounds: number): boolean {
  return revisionRound < Math.max(1, maxRounds);
}
