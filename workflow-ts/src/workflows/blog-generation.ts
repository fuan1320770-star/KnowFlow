/**
 * 博客生成主链路 Workflow（阶段 1 试点，方案 §8.3）。
 *
 * 生成大纲 → 人工确认（Signal 审批，轮次/请求 ID 去重）→ 章节写作（rag_retrieve + write_section 工具分派）→
 * 组装成稿 → 终态回写。
 *
 * 设计要点：
 * - Workflow 代码仅做确定性调度（步骤、审批、分支、并发、重试由 Temporal 持久化）；
 * - 模型与工具执行都在 Activity 内，重放时复用已记录结果；
 * - 审批等待期间不占执行槽（等待审批计入未完成任务额度，由 Python 配额口径保证）；
 * - 章节并发受全局与单任务预算约束（MAX_CONCURRENT_SECTIONS）。
 */
import { ApplicationFailure, condition, defineQuery, defineSignal, proxyActivities, setHandler } from "@temporalio/workflow";
import type { ActivityOptions } from "@temporalio/workflow";
import type {
  ApprovalSignal,
  BlogResultPayload,
  BlogTaskInput,
  Citation,
  Outline,
  ProgressEvent,
  ReviewResult,
  ResearchResult,
  SectionDraft,
} from "../contracts.js";

// 只在类型上引用 Activity 模块（workflow bundle 不会加载其实现）
import type * as Activities from "../activities.js";

export const approvalSignal = defineSignal<[ApprovalSignal]>("approval");
export const cancelSignal = defineSignal<[Record<string, unknown>]>("cancel");
export const stateQuery = defineQuery<{ awaiting_round: number; current_round: number; stage: string }>("state");

const {
  emitProgress,
  planOutline,
  planOutlineNative,
  researchActivity,
  ragRetrieveActivity,
  writeSectionActivity,
  assembleBlogActivity,
  reviewActivity,
  reportTerminalActivity,
  recordNodeAudit,
} = proxyActivities<typeof Activities>({
  startToCloseTimeout: "5 minutes",
  retry: { maximumAttempts: 3, initialInterval: "1s", backoffCoefficient: 2 },
} satisfies ActivityOptions);

const fastActivities = proxyActivities<Pick<typeof Activities, "emitProgress">>({
  startToCloseTimeout: "30 seconds",
  retry: { maximumAttempts: 3, initialInterval: "500ms", backoffCoefficient: 2 },
});

interface WorkflowState {
  task_id: string;
  seq: number;
  outline: Outline | null;
  currentRound: number;
  /** 审批轮次对应的待确认大纲快照（以当前待审批版本为准） */
  roundOutline: Map<number, Outline>;
  processedRequests: Set<string>;
  pendingDecision: { round: number; action: string; outline?: Partial<Outline> | null; request_id: string } | null;
  awaitingRound: number;
  cancelRequested: boolean;
  cancelled: boolean;
  pendingActivities: string[];
  research: ResearchResult | null;
  review: ReviewResult | null;
  degraded: boolean;
}

async function emit(state: WorkflowState, type: ProgressEvent["type"], data: Record<string, unknown>, eventIdSuffix?: string): Promise<void> {
  state.seq += 1;
  const seq = state.seq;
  const eventId = eventIdSuffix ? `${state.task_id}:${eventIdSuffix}` : `${state.task_id}:${type}:${seq}`;
  try {
    await fastActivities.emitProgress({
      task_id: state.task_id,
      event_id: eventId,
      type,
      seq,
      data,
    });
  } catch {
    // 展示型事件失败不阻塞业务步骤（事件可由 Python 从业务状态补报）
  }
}

function applyApprovalOutline(base: Outline, edited?: Partial<Outline> | null): Outline {
  if (!edited) return base;
  return {
    title: edited.title || base.title,
    sections: (edited.sections && edited.sections.length ? edited.sections : base.sections).map((s, idx) => ({
      id: s.id || base.sections[idx]?.id || `s${idx + 1}`,
      title: s.title || base.sections[idx]?.title || `Section ${idx + 1}`,
      content_outline: s.content_outline ?? base.sections[idx]?.content_outline ?? "",
      target_words: s.target_words ?? base.sections[idx]?.target_words,
    })),
  };
}

export async function blogGenerationWorkflow(input: BlogTaskInput): Promise<Record<string, unknown>> {
  const state: WorkflowState = {
    task_id: input.task_id,
    seq: 0,
    outline: null,
    currentRound: 0,
    roundOutline: new Map(),
    processedRequests: new Set(),
    pendingDecision: null,
    awaitingRound: 0,
    cancelRequested: false,
    cancelled: false,
    pendingActivities: [],
    research: null,
    review: null,
    degraded: false,
  };

  setHandler(approvalSignal, (signal: ApprovalSignal) => {
    const key = `${signal.round}:${signal.request_id}`;
    if (state.processedRequests.has(key)) return; // 同轮次请求 ID 去重：只生效一次
    if (signal.round !== state.awaitingRound) return; // 以当前待审批版本为准，旧轮次 Signal 忽略
    state.processedRequests.add(key);
    state.pendingDecision = {
      round: signal.round,
      action: signal.action,
      outline: signal.outline ?? null,
      request_id: signal.request_id,
    };
  });

  setHandler(cancelSignal, () => {
    state.cancelRequested = true;
  });

  let stage = "starting";
  setHandler(stateQuery, () => ({ awaiting_round: state.awaitingRound, current_round: state.currentRound, stage }));

  const topic = String(input.params.topic || "");
  const articleType = String(input.params.article_type || "tutorial");
  const targetLength = String(input.params.target_length || "medium");
  const interactive = Boolean(input.interactive) && String(input.params.draft_mode || "") !== "auto";
  // 阶段 2：剩余生成节点（大纲/调研/审校）默认走 TS 主链路；compat_outline=true 时回退兼容 Activity
  const useCompatOutline = input.params.compat_outline === true;
  const enableResearch = input.params.research !== false;
  const enableReview = input.params.review !== false;

  try {
    await emit(state, "progress", { stage: "planner", message: "正在生成大纲", progress: 10 });

    stage = "planning";
    // ── 1. 大纲（TS 原生节点：模型经统一网关 + 审计/成本；兼容模式走 Python 兼容 Activity）──
    let outline: Outline;
    if (useCompatOutline) {
      outline = await planOutline({
        task_id: input.task_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        topic,
        article_type: articleType,
        target_length: targetLength,
        approval_timeout_seconds: input.approval_timeout_seconds,
      });
    } else {
      const planned = await planOutlineNative({
        task_id: input.task_id,
        tenant_id: input.tenant_id,
        workspace_id: input.workspace_id,
        user_id: input.user_id,
        topic,
        article_type: articleType,
        target_length: targetLength,
        approval_timeout_seconds: input.approval_timeout_seconds,
      });
      outline = planned.outline;
      if (planned.usage.degraded) state.degraded = true;
    }
    state.outline = outline;
    await emit(state, "outline_ready", {
      stage: "planner",
      message: "大纲已生成",
      progress: 25,
      outline,
    });

    // ── 2. 人工确认（交互式）──
    stage = "outline_review";
    if (interactive) {
      state.currentRound += 1;
      const round = state.currentRound;
      state.awaitingRound = round;
      state.pendingDecision = null;
      state.currentRound = round;
      // 每次新轮次记录当前待审批版本
      state.roundOutline.set(round, outline);
      await emit(state, "awaiting_approval", {
        stage: "outline_review",
        message: "等待确认大纲",
        progress: 30,
        round,
        outline,
      }, `${input.task_id}:awaiting:${round}`);

      const timeoutSeconds = Math.max(1, Number(input.approval_timeout_seconds || 1800));
      const approved = await condition(
        () => state.pendingDecision !== null || state.cancelRequested,
        `${timeoutSeconds}s`,
      );

      if (state.cancelRequested) {
        state.cancelled = true;
        await emit(state, "cancelled", { stage: "cancelled", message: "任务在等待大纲确认期间被取消" }, `${input.task_id}:cancelled`);
        await reportTerminalActivity({ task_id: input.task_id, status: "cancelled", detail: "等待大纲确认期间取消" });
        return { status: "cancelled", task_id: input.task_id };
      }
      // TS 控制流分析看不到 Signal handler 对 state.pendingDecision 的写入，经 unknown 断言打断收窄
      const decision = (state.pendingDecision as unknown) as WorkflowState["pendingDecision"];
      if (!approved || decision === null) {
        // 审批超时：任务失败，已生成的草稿（大纲）可见；用户重试起点 = 重新提交任务
        await emit(state, "error", {
          stage: "outline_review",
          message: "大纲确认超时",
          recoverable: false,
          outline,
        }, `${input.task_id}:approval_timeout`);
        await reportTerminalActivity({
          task_id: input.task_id,
          status: "failed",
          error: "outline approval timeout",
          detail: "大纲确认超时",
        });
        return { status: "failed", task_id: input.task_id, error: "outline approval timeout" };
      }
      if (decision.action === "edit" && decision.outline) {
        state.outline = applyApprovalOutline(outline, decision.outline);
      }
      await emit(state, "outline_confirmed", {
        stage: "outline_confirmed",
        message: decision.action === "edit" ? "大纲已修改，开始写作" : "大纲已确认，开始写作",
        progress: 35,
        round,
        request_id: decision.request_id,
      }, `${input.task_id}:confirmed:${round}`);
    }

    const activeOutline = state.outline as Outline;

    // ── 2.5 调研（TS 原生节点：检索词 → 权限受限 RAG 引用 → 摘要蒸馏）──
    if (enableResearch) {
      stage = "researching";
      await emit(state, "progress", { stage: "researcher", message: "正在调研资料", progress: 33 });
      try {
        const researched = await researchActivity({
          task_id: input.task_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          topic,
          article_type: articleType,
          target_audience: String(input.params.target_audience || "intermediate"),
          outline: activeOutline,
        });
        state.research = researched.research;
        if (researched.usage.degraded || researched.research.degraded) state.degraded = true;
        await emit(state, "progress", {
          stage: "researcher",
          message: `调研完成：${researched.research.citations.length} 条引用`,
          progress: 34,
          citations_count: researched.research.citations.length,
          queries: researched.research.queries,
          degraded: researched.research.degraded,
        }, `${input.task_id}:research:done`);
      } catch (err) {
        // 调研失败不阻塞主链路（降级为无调研）
        state.degraded = true;
        await recordNodeAudit({
          task_id: input.task_id, node: "research", logical_step_id: "research", status: "degraded", degraded: true,
          error: err instanceof Error ? err.message.slice(0, 300) : String(err),
        });
      }
    }

    // ── 3. 章节写作（rag_retrieve → write_section），受限并发 ──
    stage = "writing";
    // 章节并发预算（由服务端配置传入，Workflow 内不读取 process.env —— 保证重放确定性）
    const maxConcurrent = Math.max(1, Math.min(Number(input.params.max_concurrent_sections || 3), 8));
    const sections: SectionDraft[] = [];
    const allCitations: Citation[] = [...((state.research?.citations as Citation[]) || [])];
    const sectionList = activeOutline.sections || [];
    let previousSummary = "";

    for (let i = 0; i < sectionList.length; i += maxConcurrent) {
      if (state.cancelRequested) {
        state.cancelled = true;
        break;
      }
      const batch = sectionList.slice(i, i + maxConcurrent);
      const batchResults = await Promise.all(
        batch.map(async (section, idx) => {
          const query = [topic, section.title, section.content_outline || ""].filter(Boolean).join(" ");
          let citations: Citation[] = [];
          try {
            const retrieve = await ragRetrieveActivity({
              task_id: input.task_id,
              tenant_id: input.tenant_id,
              workspace_id: input.workspace_id,
              user_id: input.user_id,
              section_id: section.id,
              query,
              top_k: 6,
            });
            citations = retrieve.results || [];
          } catch {
            // 检索降级：无引用继续写作（与旧链的 fail-open 一致）
            citations = [];
          }
          const written = await writeSectionActivity({
            task_id: input.task_id,
            tenant_id: input.tenant_id,
            workspace_id: input.workspace_id,
            user_id: input.user_id,
            section,
            outline: activeOutline,
            topic,
            article_type: articleType,
            citations,
            previous_summary: i === 0 && idx === 0 ? "" : previousSummary,
            research_summary: state.research ? `${state.research.summary} ${(state.research.key_points || []).slice(0, 4).join("；")}` : "",
          });
          return { written, citations };
        }),
      );
      for (const { written, citations } of batchResults) {
        sections.push(written);
        allCitations.push(...citations);
        await emit(state, "section_done", {
          stage: "writer",
          message: `章节完成：${written.title}`,
          progress: 35 + Math.round(((sections.length) / Math.max(1, sectionList.length)) * 45),
          section_id: written.section_id,
          title: written.title,
          word_count: written.word_count,
        }, `${input.task_id}:section:${written.section_id}`);
      }
      previousSummary = sections.slice(-2).map((s) => `${s.title}: ${s.markdown.slice(0, 200)}`).join(" | ");
    }

    if (state.cancelled || state.cancelRequested) {
      await emit(state, "cancelled", { stage: "cancelled", message: "任务已取消" }, `${input.task_id}:cancelled`);
      await reportTerminalActivity({ task_id: input.task_id, status: "cancelled", detail: "写作过程中取消" });
      return { status: "cancelled", task_id: input.task_id };
    }

    // ── 4. 组装 ──
    stage = "assembling";
    await emit(state, "progress", { stage: "assembler", message: "正在组装成稿", progress: 85 });
    const result: BlogResultPayload = await assembleBlogActivity({
      task_id: input.task_id,
      tenant_id: input.tenant_id,
      workspace_id: input.workspace_id,
      user_id: input.user_id,
      topic,
      article_type: articleType,
      target_length: targetLength,
      outline: activeOutline,
      sections,
      citations: dedupeCitations(allCitations),
    });

    // ── 4.5 审校（TS 原生节点：客观指标 + LLM 复核，降级确定性兜底）──
    let review: ReviewResult | null = null;
    if (enableReview) {
      stage = "reviewing";
      await emit(state, "progress", { stage: "reviewer", message: "正在审校成稿", progress: 90 });
      try {
        let targetWordCount = Number(input.params.target_word_count || 0);
        if (!targetWordCount) {
          const perSection = activeOutline.sections.reduce((sum, sec) => sum + Number(sec.target_words || 0), 0);
          targetWordCount = perSection || result.word_count;
        }
        const reviewed = await reviewActivity({
          task_id: input.task_id,
          tenant_id: input.tenant_id,
          workspace_id: input.workspace_id,
          user_id: input.user_id,
          markdown: result.markdown_content,
          outline: activeOutline,
          citations: result.citations,
          target_word_count: targetWordCount,
        });
        review = reviewed.review;
        state.review = review;
        if (review.degraded || reviewed.usage.degraded) state.degraded = true;
        await emit(state, "progress", {
          stage: "reviewer",
          message: `审校完成：得分 ${review.score}`,
          progress: 95,
          review_score: review.score,
          review_approved: review.approved,
          issues: review.issues.length,
          review_source: review.source,
        }, `${input.task_id}:review:done`);
      } catch (err) {
        state.degraded = true;
        await recordNodeAudit({
          task_id: input.task_id, node: "review", logical_step_id: "review", status: "degraded", degraded: true,
          error: err instanceof Error ? err.message.slice(0, 300) : String(err),
        });
      }
    }
    if (review) {
      result.review_score = review.score;
      result.review_approved = review.approved;
      result.degraded = state.degraded;
    }

    // ── 5. 终态回写（Python 幂等结算配额）──
    stage = "settling";
    await reportTerminalActivity({
      task_id: input.task_id,
      status: "completed",
      result_ref: result.result_ref,
      result_payload: result,
      output_word_count: result.word_count,
    });
    await emit(state, "complete", {
      stage: "done",
      message: "任务完成",
      progress: 100,
      result_ref: result.result_ref,
      word_count: result.word_count,
      sections_count: result.sections_count,
      review_score: review?.score,
      review_approved: review?.approved,
      degraded: state.degraded,
    }, `${input.task_id}:complete`);
    return { status: "completed", task_id: input.task_id, result_ref: result.result_ref, word_count: result.word_count };
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    // 终态失败回写（best-effort：非终态错误由 Temporal 重试耗尽后进入此分支）
    try {
      await reportTerminalActivity({
        task_id: input.task_id,
        status: "failed",
        error: message.slice(0, 1000),
        detail: "工作流执行失败",
      });
    } catch {
      // ignore
    }
    await emit(state, "error", { stage: "failed", message: message.slice(0, 500), recoverable: false }, `${input.task_id}:error`);
    throw ApplicationFailure.nonRetryable(message.slice(0, 500), "BlogWorkflowError");
  }
}

function dedupeCitations(citations: Citation[]): Citation[] {
  const seen = new Map<string, Citation>();
  for (const c of citations) {
    if (!c || !c.chunk_id) continue;
    const existing = seen.get(c.chunk_id);
    if (!existing || (c.score ?? 0) > (existing.score ?? 0)) seen.set(c.chunk_id, c);
  }
  return [...seen.values()].sort((a, b) => (b.score ?? 0) - (a.score ?? 0)).slice(0, 30);
}

