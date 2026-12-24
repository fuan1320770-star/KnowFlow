import { describe, expect, it } from "vitest";
import {
  acceptEnterpriseSignal,
  buildStepsForReview,
  canRevise,
  nonReviewSteps,
  resolveTemplatePlan,
  ENTERPRISE_TEMPLATE_PLANS,
  type EnterpriseSignalState,
} from "../src/workflows/enterprise-rules.js";
import {
  acceptPublishSignal,
  classifyRemoteReceipt,
  decideAfterFailure,
  decideAfterUncertain,
  type PublishSignalState,
} from "../src/workflows/publish-rules.js";

describe("enterprise review rules", () => {
  it("deduplicates approval signals by round + request_id and rejects stale rounds", () => {
    const state: EnterpriseSignalState = { awaitingRound: 2, processedRequests: new Set(), pendingDecision: null };
    expect(acceptEnterpriseSignal(state, { round: 1, request_id: "req-old", action: "approve" })).toBe(false);
    expect(state.pendingDecision).toBeNull();
    expect(acceptEnterpriseSignal(state, { round: 2, request_id: "req-1", action: "approve", actor: "mgr" })).toBe(true);
    expect(acceptEnterpriseSignal(state, { round: 2, request_id: "req-1", action: "reject" })).toBe(false);
    expect(state.pendingDecision?.action).toBe("approve");
    expect(acceptEnterpriseSignal(state, { round: 2, request_id: "req-2", action: "bogus" })).toBe(false);
  });

  it("requires revision room before starting another draft round", () => {
    expect(canRevise(0, 3)).toBe(true);
    expect(canRevise(2, 3)).toBe(true);
    expect(canRevise(3, 3)).toBe(false);
    expect(nonReviewSteps(["intake", "retrieve", "draft", "human_review"])).toEqual(["intake", "retrieve", "draft"]);
    const steps = buildStepsForReview(["intake", "retrieve", "draft", "human_review"], 1);
    expect(steps.filter((s) => s.status === "completed").map((s) => s.name)).toEqual(["intake", "retrieve", "draft"]);
    expect(steps[steps.length - 1]).toEqual({ name: "human_review", status: "pending" });
  });

  it("resolves per-template plans (generation step + quality check) and falls back for unknown templates", () => {
    expect(resolveTemplatePlan("knowledge_qa")).toMatchObject({ generationStep: "answer", qualityCheck: false, steps: ["intake", "retrieve", "answer", "human_review"] });
    expect(resolveTemplatePlan("solution_proposal")).toMatchObject({ generationStep: "draft", qualityCheck: true });
    expect(resolveTemplatePlan("document_review")).toMatchObject({ generationStep: "analyze", qualityCheck: true, steps: ["intake", "retrieve", "analyze", "quality_check", "human_review"] });
    // 未知模板回落默认方案模板，保证旧数据可继续执行
    expect(resolveTemplatePlan("legacy_custom")).toMatchObject({ generationStep: "draft", qualityCheck: true });
    // 服务端（retrieve 返回）的提示优先于本地计划
    expect(resolveTemplatePlan("knowledge_qa", { generationStep: "draft", qualityCheck: true }).qualityCheck).toBe(true);
    // 修订轮次步骤构建不依赖硬编码 draft：问答模板的生成步骤是 answer
    const answerSteps = buildStepsForReview(ENTERPRISE_TEMPLATE_PLANS.knowledge_qa.steps, 1, "answer");
    expect(answerSteps.find((s) => s.name === "answer")?.status).toBe("completed");
    expect(answerSteps[answerSteps.length - 1]).toEqual({ name: "human_review", status: "pending" });
  });
});

describe("publish decision rules", () => {
  it("deduplicates confirmation signals and rejects stale rounds", () => {
    const state: PublishSignalState = { awaitingRound: 1, processedRequests: new Set(), pendingDecision: null };
    expect(acceptPublishSignal(state, { round: 2, request_id: "r1", action: "approve" })).toBe(false);
    expect(acceptPublishSignal(state, { round: 1, request_id: "r1", action: "approve", actor: "u1" })).toBe(true);
    expect(acceptPublishSignal(state, { round: 1, request_id: "r1", action: "reject" })).toBe(false);
    expect(acceptPublishSignal(state, { round: 1, request_id: "r2", action: "maybe" })).toBe(false);
    expect(state.pendingDecision?.action).toBe("approve");
  });

  it("reconciles remote state before retrying an uncertain publish", () => {
    // published → complete (no duplicate publish)
    expect(decideAfterUncertain("published", 1, 3)).toBe("complete");
    // not_published and attempts remain → retry
    expect(decideAfterUncertain("not_published", 1, 3)).toBe("retry");
    // not_published but attempts exhausted → manual
    expect(decideAfterUncertain("not_published", 3, 3)).toBe("manual");
    // unknown remote state → manual (never blindly retry)
    expect(decideAfterUncertain("unknown", 1, 3)).toBe("manual");
  });

  it("decides retry vs manual for explicit failures", () => {
    expect(decideAfterFailure(true, 1, 2)).toBe("retry");
    expect(decideAfterFailure(true, 2, 2)).toBe("manual");
    expect(decideAfterFailure(false, 1, 2)).toBe("manual");
  });

  it("classifies remote receipts strictly", () => {
    expect(classifyRemoteReceipt({ status: "published", title: "T", url: "https://x" }, { title: "T" })).toBe("published");
    expect(classifyRemoteReceipt({ status: "not_found" }, { title: "T" })).toBe("not_published");
    expect(classifyRemoteReceipt({ found: false }, { title: "T" })).toBe("not_published");
    expect(classifyRemoteReceipt({ status: "published", title: "other", url: "https://x" }, { title: "T" })).toBe("unknown");
    expect(classifyRemoteReceipt({ url: "https://x", idempotency_key: "other" }, { title: "T", idempotencyKey: "k1" })).toBe("unknown");
    expect(classifyRemoteReceipt(null, { title: "T" })).toBe("unknown");
    expect(classifyRemoteReceipt({}, { title: "T" })).toBe("unknown");
  });

  it("models the publish workflow outcome sequences end to end (rules reused by the workflow)", () => {
    // 1) 结果未知 → 对账：远端 confirmed not_published → 第 2 次尝试成功
    const state: PublishSignalState = { awaitingRound: 1, processedRequests: new Set(), pendingDecision: null };
    expect(acceptPublishSignal(state, { round: 1, request_id: "c1", action: "approve", actor: "approver" })).toBe(true);
    let attempts = 0;
    let done: string | null = null;
    let url = "";
    const runAttempt = (outcome: { success: boolean; uncertain?: boolean; url?: string }) => {
      for (;;) {
        attempts += 1;
        if (outcome.success) { done = "published"; url = outcome.url || ""; return; }
        if (outcome.uncertain) {
          const rec = classifyRemoteReceipt({ status: "not_found" }, { title: "T" });
          const next = decideAfterUncertain(rec, attempts, 2);
          if (next === "complete") { done = "published"; return; }
          if (next === "retry") return; // 外层再次调用
          done = "manual_review";
          return;
        }
        const next = decideAfterFailure(true, attempts, 2);
        if (next === "manual") { done = "manual_review"; return; }
        return;
      }
    };
    runAttempt({ success: false, uncertain: true });
    expect(done).toBeNull();
    runAttempt({ success: true, url: "https://x/2" });
    expect(done).toBe("published");
    expect(url).toBe("https://x/2");
    expect(attempts).toBe(2);

    // 2) 结果未知 → 对账 unknown → 转人工，不再执行
    expect(decideAfterUncertain(classifyRemoteReceipt({}, { title: "T" }), 1, 2)).toBe("manual");
    // 3) 结果未知 → 对账 published → 完成（不重复发布）
    expect(decideAfterUncertain(classifyRemoteReceipt({ status: "published", url: "https://x/1", title: "T" }, { title: "T" }), 1, 2)).toBe("complete");
  });
});
