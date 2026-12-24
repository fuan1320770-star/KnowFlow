/**
 * 企业审核流 Workflow（方案 §7 阶段 4 / §8.3 阶段 4）：替代 Python LangGraph
 * `enterprise_workflow_executor`（retrieve → 生成（按模板提示词）→ 可选 quality_check → human_review，
 * 审批/修订/驳回/取消/修订轮次）。
 *
 * - 模板决定步骤：knowledge_qa = retrieve → answer → human_review；
 *   solution_proposal = retrieve → draft → quality_check → human_review；
 *   document_review = retrieve → analyze → quality_check → human_review；
 * - 提示词由 Python 按模板配置生成（draft Activity 携带 template_id）；质量检查是确定性规则，
 *   结果写回运行实例的 input.quality_check，供人工审核查看；
 * - Workflow 只做确定性调度；检索/生成/状态写回与通知都在 Activity 内完成；
 * - 审批 Signal 按 (round, request_id) 去重，旧轮次忽略（与博客主链路同一审批契约）；
 * - 修订（revise）产生新轮次重新生成并（若模板有 quality_check）重新检查，再次等待审批，超过 max_rounds 转失败；
 * - 取消：cancel Signal 或 Temporal 取消（等待审批期间直接回写 cancelled 终态）。
 */
import { ApplicationFailure, condition, defineQuery, defineSignal, proxyActivities, setHandler } from "@temporalio/workflow";
import type { ActivityOptions } from "@temporalio/workflow";
import type { EnterpriseApprovalSignal, EnterpriseReviewInput } from "../contracts.js";
import {
  acceptEnterpriseSignal,
  canRevise,
  resolveTemplatePlan,
  ENTERPRISE_ACTIONS,
  type EnterpriseSignalState,
  type EnterpriseTemplatePlan,
} from "./enterprise-rules.js";

// 只在类型上引用 Activity 模块（workflow bundle 不会加载其实现）
import type * as Activities from "../activities.js";

export const enterpriseApprovalSignal = defineSignal<[EnterpriseApprovalSignal]>("approval");
export const enterpriseCancelSignal = defineSignal<[Record<string, unknown>]>("cancel");
export const enterpriseStateQuery = defineQuery<{
  awaiting_round: number;
  current_round: number;
  revision_round: number;
  stage: string;
}>("state");

const {
  enterpriseRetrieveActivity,
  enterpriseDraftActivity,
  enterpriseQualityCheckActivity,
  enterpriseRecordAwaitingActivity,
  enterpriseApplyDecisionActivity,
  enterpriseBeginRevisionActivity,
  enterpriseFailActivity,
  enterpriseCancelActivity,
} = proxyActivities<typeof Activities>({
  startToCloseTimeout: "5 minutes",
  retry: { maximumAttempts: 3, initialInterval: "1s", backoffCoefficient: 2 },
});

interface WorkflowState extends EnterpriseSignalState {
  round: number;
  revisionRound: number;
  cancelRequested: boolean;
  stage: string;
}

export async function enterpriseReviewWorkflow(input: EnterpriseReviewInput): Promise<Record<string, unknown>> {
  const state: WorkflowState = {
    awaitingRound: 0,
    processedRequests: new Set(),
    pendingDecision: null,
    round: 0,
    revisionRound: 0,
    cancelRequested: false,
    stage: "starting",
  };

  setHandler(enterpriseApprovalSignal, (signal: EnterpriseApprovalSignal) => {
    if (!ENTERPRISE_ACTIONS.includes(signal.action)) return;
    acceptEnterpriseSignal(state, {
      round: Number(signal.round || 0),
      request_id: String(signal.request_id || ""),
      action: signal.action,
      comment: signal.comment || "",
      actor: signal.actor || "",
    });
  });
  setHandler(enterpriseCancelSignal, () => {
    state.cancelRequested = true;
  });
  setHandler(enterpriseStateQuery, () => ({
    awaiting_round: state.awaitingRound,
    current_round: state.round,
    revision_round: state.revisionRound,
    stage: state.stage,
  }));

  const topic = String(input.input?.topic || input.name || "");
  const department = String(input.input?.department || "");
  const draftStep = String(input.input?.draft || "");
  const timeoutSeconds = Math.max(1, Number(input.approval_timeout_seconds || 1800));
  const maxRounds = Math.max(1, Number(input.max_rounds || 3));
  let plan: EnterpriseTemplatePlan = resolveTemplatePlan(String(input.template_id || ""));
  const generationStep = () => plan.generationStep || "draft";

  try {
    // 1. 检索授权知识（按运行所属部门 + 显式文档 ID，服务端核验）
    state.stage = "retrieve";
    const retrieved = await enterpriseRetrieveActivity({
      run_id: input.run_id,
      workflow_id: input.workflow_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      template_id: input.template_id,
      topic,
      department,
    });
    plan = resolveTemplatePlan(String(input.template_id || ""), {
      steps: plan.steps,
      generationStep: retrieved.generation_step || plan.generationStep,
      qualityCheck: retrieved.quality_check_enabled !== undefined ? Boolean(retrieved.quality_check_enabled) : plan.qualityCheck,
    });

    // 2. 生成（按模板提示词，draft/answer/analyze 同一 Activity；首轮 + 每次修订轮次）
    state.stage = generationStep();
    let draft = await enterpriseDraftActivity({
      run_id: input.run_id,
      workflow_id: input.workflow_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      template_id: input.template_id,
      topic,
      revision_round: state.revisionRound,
      evidence: retrieved.results || [],
    });
    let draftText = String(draft.draft || draftStep || "");

    for (;;) {
      const round = state.round + 1;

      // 3. 可选质量检查（仅 quality_check 步骤的模板：方案提案 / 文档审查）
      if (plan.qualityCheck) {
        state.stage = "quality_check";
        await enterpriseQualityCheckActivity({
          run_id: input.run_id,
          workflow_id: input.workflow_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          template_id: input.template_id,
          draft: draftText,
          citations: retrieved.results || [],
          round,
          revision_round: state.revisionRound,
        });
      }

      // 4. 等待人工审核
      state.round = round;
      state.awaitingRound = round;
      state.pendingDecision = null;
      state.stage = "human_review";
      await enterpriseRecordAwaitingActivity({
        run_id: input.run_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        round,
        revision_round: state.revisionRound,
        draft: draftText,
        citations: retrieved.results || [],
      });

      const decided = await condition(
        () => state.pendingDecision !== null || state.cancelRequested,
        `${timeoutSeconds}s`,
      );

      if (state.cancelRequested) {
        state.stage = "cancelled";
        await enterpriseCancelActivity({
          run_id: input.run_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          round,
          detail: "等待审核期间取消",
        });
        return { status: "cancelled", run_id: input.run_id };
      }

      const decision = (state.pendingDecision as unknown) as WorkflowState["pendingDecision"];
      if (!decided || decision === null) {
        state.stage = "failed";
        await enterpriseFailActivity({
          run_id: input.run_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          error: "enterprise review approval timeout",
          detail: "人工审核超时",
          draft: draftText,
          citations: retrieved.results || [],
        });
        return { status: "failed", run_id: input.run_id, error: "approval_timeout" };
      }

      const applied = await enterpriseApplyDecisionActivity({
        run_id: input.run_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        round,
        revision_round: state.revisionRound,
        action: decision.action,
        comment: decision.comment,
        actor: decision.actor,
        request_id: decision.request_id,
      });
      if (applied.status === "completed" || applied.status === "rejected") {
        state.stage = applied.status;
        return { status: applied.status, run_id: input.run_id, round, action: decision.action };
      }
      if (applied.status === "revision_exhausted") {
        state.stage = "failed";
        return { status: "failed", run_id: input.run_id, error: "revision_exhausted" };
      }
      // approve/revise 且状态为继续修订：新轮次重新生成（并重新质量检查）
      if (!canRevise(state.revisionRound, maxRounds)) {
        state.stage = "failed";
        await enterpriseFailActivity({
          run_id: input.run_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          error: "revision limit reached",
          detail: "修订轮次超限",
          draft: draftText,
          citations: retrieved.results || [],
        });
        return { status: "failed", run_id: input.run_id, error: "revision_limit" };
      }
      state.revisionRound += 1;
      state.stage = generationStep();
      await enterpriseBeginRevisionActivity({
        run_id: input.run_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        revision_round: state.revisionRound,
        comment: decision.comment,
      });
      draft = await enterpriseDraftActivity({
        run_id: input.run_id,
        workflow_id: input.workflow_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        template_id: input.template_id,
        topic,
        revision_round: state.revisionRound,
        evidence: retrieved.results || [],
        feedback: decision.comment,
      });
      draftText = String(draft.draft || draftText);
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    state.stage = "failed";
    try {
      await enterpriseFailActivity({
        run_id: input.run_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        error: message.slice(0, 1000),
        detail: "企业审核流执行失败",
      });
    } catch {
      // ignore
    }
    throw ApplicationFailure.nonRetryable(message.slice(0, 500), "EnterpriseWorkflowError");
  }
}
