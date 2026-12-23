/**
 * Stagehand 浏览器发布 Workflow（方案 §7 阶段 4 / §8.3 阶段 4）：
 * 账号解析（租户/空间/用户/平台隔离）→ 显式发布确认（Signal，round + request_id 去重）→
 * 执行发布（browser_publish：Stagehand/Playwright 驱动，服务端核对确认与账号）→
 * 结果未知时先调用 publish_reconcile 核对远端状态，再决定重试（有剩余次数）或转人工（manual_review）。
 *
 * 发布是外部有副作用的操作：每次尝试沿用稳定调用标识 `job_id:attempt:<n>`；
 * 明确失败（sideEffect 不会重复）与不确定结果（必须先对账）走不同决策路径。
 */
import { ApplicationFailure, condition, defineQuery, defineSignal, proxyActivities, setHandler } from "@temporalio/workflow";
import type { ActivityOptions } from "@temporalio/workflow";
import type { PublishConfirmationSignal, PublishJobInput } from "../contracts.js";
import { acceptPublishSignal, decideAfterFailure, decideAfterUncertain, type PublishSignalState } from "./publish-rules.js";

import type * as Activities from "../activities.js";

export const publishConfirmationSignal = defineSignal<[PublishConfirmationSignal]>("approval");
export const publishCancelSignal = defineSignal<[Record<string, unknown>]>("cancel");
export const publishStateQuery = defineQuery<{
  awaiting_round: number;
  current_round: number;
  attempt: number;
  stage: string;
}>("state");

// 发布执行（有副作用）：单次尝试只调度一次，结果未知由 Activity 返回 uncertain 后进入对账（不靠 Activity 重试防重复发布）
const { publishExecuteActivity } = proxyActivities<Pick<typeof Activities, "publishExecuteActivity">>({
  startToCloseTimeout: "10 minutes",
  retry: { maximumAttempts: 1 },
});

const fastPublishActivities = proxyActivities<
  Pick<typeof Activities, "publishResolveAccountActivity" | "publishRecordConfirmationActivity" | "publishReconcileActivity" | "publishRecordOutcomeActivity">
>({
  startToCloseTimeout: "1 minute",
  retry: { maximumAttempts: 2, initialInterval: "1s", backoffCoefficient: 2 },
});

interface WorkflowState extends PublishSignalState {
  round: number;
  attempt: number;
  cancelRequested: boolean;
  stage: string;
}

export async function publishStagehandWorkflow(input: PublishJobInput): Promise<Record<string, unknown>> {
  const state: WorkflowState = {
    awaitingRound: 0,
    processedRequests: new Set(),
    pendingDecision: null,
    round: 0,
    attempt: 0,
    cancelRequested: false,
    stage: "starting",
  };

  setHandler(publishConfirmationSignal, (signal: PublishConfirmationSignal) => {
    acceptPublishSignal(state, {
      round: Number(signal.round || 0),
      request_id: String(signal.request_id || ""),
      action: String(signal.action || ""),
      actor: signal.actor || "",
      comment: signal.comment || "",
    });
  });
  setHandler(publishCancelSignal, () => {
    state.cancelRequested = true;
  });
  setHandler(publishStateQuery, () => ({
    awaiting_round: state.awaitingRound,
    current_round: state.round,
    attempt: state.attempt,
    stage: state.stage,
  }));

  const timeoutSeconds = Math.max(1, Number(input.approval_timeout_seconds || 1800));
  const maxAttempts = Math.max(1, Number(input.max_attempts || 2));

  const finish = async (outcome: {
    status: "published" | "failed" | "manual_review" | "cancelled" | "rejected" | "timeout";
    url?: string;
    remote_id?: string;
    error?: string;
    detail?: string;
    attempts: number;
    account_ref?: string;
  }) => {
    await fastPublishActivities.publishRecordOutcomeActivity({
      job_id: input.job_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      ...outcome,
    });
    return { status: outcome.status, job_id: input.job_id, url: outcome.url || "", attempts: outcome.attempts };
  };

  try {
    // 1. 账号解析：按租户/空间/用户/平台解析隔离登录态；未绑定直接失败（不创建发布会话）
    state.stage = "account_resolve";
    const account = await fastPublishActivities.publishResolveAccountActivity({
      job_id: input.job_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      platform: input.platform,
      account_id: input.account_id || "",
    });
    if (!account.ok) {
      return await finish({
        status: "failed",
        error: account.error || "account_not_bound",
        detail: account.error || "发布账号未绑定或不可用",
        attempts: 0,
      });
    }
    const accountRef = account.account_ref || "";

    // 2. 显式发布确认（Signal：人工确认后才允许执行副作用）
    state.round += 1;
    state.awaitingRound = state.round;
    state.stage = "awaiting_confirmation";
    const confirmed = await condition(
      () => state.pendingDecision !== null || state.cancelRequested,
      `${timeoutSeconds}s`,
    );
    if (state.cancelRequested) {
      return await finish({ status: "cancelled", detail: "发布确认前取消", attempts: 0, account_ref: accountRef });
    }
    const decision = (state.pendingDecision as unknown) as WorkflowState["pendingDecision"];
    if (!confirmed || decision === null) {
      return await finish({
        status: "timeout",
        error: "publish_confirmation_timeout",
        detail: "发布确认超时（未执行发布）",
        attempts: 0,
        account_ref: accountRef,
      });
    }
    if (decision.action !== "approve") {
      return await finish({ status: "rejected", detail: decision.comment || "发布被拒绝", attempts: 0, account_ref: accountRef });
    }
    await fastPublishActivities.publishRecordConfirmationActivity({
      job_id: input.job_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      round: state.round,
      request_id: decision.request_id,
      action: decision.action,
      actor: decision.actor,
      platform: input.platform,
      account_ref: accountRef,
    });

    // 3. 执行发布 + 结果未知对账
    for (;;) {
      if (state.cancelRequested) {
        return await finish({ status: "cancelled", detail: "发布执行前取消", attempts: state.attempt, account_ref: accountRef });
      }
      state.attempt += 1;
      const attempt = state.attempt;
      state.stage = "publishing";
      const idempotencyKey = `${input.job_id}:attempt:${attempt}`;
      const executed = await publishExecuteActivity({
        job_id: input.job_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        platform: input.platform,
        title: input.title,
        content: input.content,
        tags: input.tags || [],
        category: input.category || "",
        article_type: input.article_type || "original",
        pub_type: input.pub_type || "public",
        history_id: input.history_id || "",
        account_ref: accountRef,
        confirmation_request_id: decision.request_id,
        attempt,
        idempotency_key: idempotencyKey,
      });

      if (executed.success) {
        state.stage = "published";
        return await finish({
          status: "published",
          url: executed.url || "",
          remote_id: executed.remote_id || "",
          detail: executed.message || "发布成功",
          attempts: attempt,
          account_ref: accountRef,
        });
      }

      if (executed.uncertain) {
        // 结果未知（超时/连接中断）：先核对远端状态，再决定重试或转人工
        state.stage = "reconciling";
        const reconciled = await fastPublishActivities.publishReconcileActivity({
          job_id: input.job_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          platform: input.platform,
          title: input.title,
          account_ref: accountRef,
          idempotency_key: idempotencyKey,
        });
        const next = decideAfterUncertain(reconciled.status, attempt, maxAttempts);
        if (next === "complete") {
          state.stage = "published";
          return await finish({
            status: "published",
            url: reconciled.url || executed.url || "",
            remote_id: reconciled.remote_id || executed.remote_id || "",
            detail: reconciled.detail || "远端核对已发布",
            attempts: attempt,
            account_ref: accountRef,
          });
        }
        if (next === "retry") {
          await fastPublishActivities.publishRecordOutcomeActivity({
            job_id: input.job_id,
            tenant_id: input.tenant_id,
            workspace_id: input.workspace_id,
            user_id: input.user_id,
            status: "retrying",
            detail: "结果未知，远端核对未发布，允许重试",
            attempts: attempt,
            account_ref: accountRef,
          });
          continue;
        }
        state.stage = "manual_review";
        return await finish({
          status: "manual_review",
          error: executed.error || "publish_uncertain",
          detail: reconciled.detail || "发布结果未知且远端核对未能确认，转人工处理",
          attempts: attempt,
          account_ref: accountRef,
        });
      }

      // 明确失败：不可重试或次数用尽 → 转人工/失败
      const next = decideAfterFailure(executed.code !== "invalid_content" && executed.code !== "account_mismatch", attempt, maxAttempts);
      if (next === "retry") {
        await fastPublishActivities.publishRecordOutcomeActivity({
          job_id: input.job_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          status: "retrying",
          error: executed.error || "publish_failed",
          detail: "发布失败，准备重试",
          attempts: attempt,
          account_ref: accountRef,
        });
        continue;
      }
      state.stage = executed.code === "invalid_content" || executed.code === "account_mismatch" ? "failed" : "manual_review";
      return await finish({
        status: state.stage === "failed" ? "failed" : "manual_review",
        error: executed.error || executed.code || "publish_failed",
        detail: executed.message || "发布失败",
        attempts: attempt,
        account_ref: accountRef,
      });
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    state.stage = "failed";
    try {
      await fastPublishActivities.publishRecordOutcomeActivity({
        job_id: input.job_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        status: "failed",
        error: message.slice(0, 1000),
        detail: "发布工作流执行失败",
        attempts: state.attempt,
      });
    } catch {
      // ignore
    }
    throw ApplicationFailure.nonRetryable(message.slice(0, 500), "PublishWorkflowError");
  }
}
