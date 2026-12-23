/** Temporal Client 封装：启动/查询/取消/发 Signal（Workflow ID 稳定，重复启动返回既有实例）。 */
import { Client, Connection } from "@temporalio/client";
import type { Client as TemporalClient } from "@temporalio/client";
import { blogGenerationWorkflow, approvalSignal, cancelSignal } from "./workflows/index.js";
import type { ApprovalSignal, BlogTaskInput } from "./contracts.js";

export interface TemporalConfig {
  address: string;
  namespace: string;
  taskQueue: string;
}

export function temporalConfigFromEnv(): TemporalConfig {
  return {
    address: process.env.TEMPORAL_ADDRESS || "127.0.0.1:7233",
    namespace: process.env.TEMPORAL_NAMESPACE || "default",
    taskQueue: process.env.TEMPORAL_TASK_QUEUE || "vibe-blog-workflows",
  };
}

export interface WorkflowInfo {
  workflow_id: string;
  run_id: string;
  status: string;
  pending_approval_round?: number;
}

export class TemporalGateway {
  private clientPromise: Promise<TemporalClient> | null = null;
  constructor(private readonly cfg: TemporalConfig = temporalConfigFromEnv()) {}

  async client(): Promise<TemporalClient> {
    if (!this.clientPromise) {
      this.clientPromise = (async () => {
        const connection = await Connection.connect({ address: this.cfg.address });
        return new Client({ connection, namespace: this.cfg.namespace });
      })();
    }
    return this.clientPromise;
  }

  /** 稳定 ID 启动：已存在则返回既有实例信息（交接成功），避免重复 Workflow。 */
  async startBlogWorkflow(input: BlogTaskInput): Promise<{ workflow_id: string; run_id: string; already_exists: boolean }> {
    const client = await this.client();
    const workflowId = input.workflow_id;
    try {
      const existing = client.workflow.getHandle(workflowId);
      const desc = await existing.describe();
      return { workflow_id: workflowId, run_id: desc.runId, already_exists: true };
    } catch {
      // 不存在 → 启动
    }
    try {
      const handle = await client.workflow.start(blogGenerationWorkflow, {
        taskQueue: this.cfg.taskQueue,
        workflowId,
        args: [input],
        workflowIdReusePolicy: "ALLOW_DUPLICATE_FAILED_ONLY",
        workflowExecutionTimeout: "6 hours",
        retry: { maximumAttempts: 1 },
      });
      return { workflow_id: handle.workflowId, run_id: handle.firstExecutionRunId, already_exists: false };
    } catch (err) {
      // 竞争：另一个请求已用同一 ID 启动
      const handle = client.workflow.getHandle(workflowId);
      const desc = await handle.describe();
      return { workflow_id: workflowId, run_id: desc.runId, already_exists: true };
    }
  }

  async describeWorkflow(workflowId: string): Promise<WorkflowInfo | null> {
    const client = await this.client();
    try {
      const handle = client.workflow.getHandle(workflowId);
      const desc = await handle.describe();
      let pendingRound = 0;
      try {
        const state = await handle.query<{ awaiting_round?: number; current_round?: number }>("state");
        pendingRound = Number(state?.awaiting_round || 0);
      } catch {
        // 查询未注册或已结束：忽略
      }
      return { workflow_id: workflowId, run_id: desc.runId, status: String(desc.status?.name || desc.status || "").toLowerCase(), pending_approval_round: pendingRound };
    } catch {
      return null;
    }
  }

  async signalApproval(workflowId: string, payload: ApprovalSignal): Promise<{ delivered: boolean }> {
    const client = await this.client();
    const handle = client.workflow.getHandle(workflowId);
    await handle.signal(approvalSignal, payload);
    return { delivered: true };
  }

  async cancelWorkflow(workflowId: string, _payload: Record<string, unknown>): Promise<{ cancelled: boolean; status: string }> {
    const client = await this.client();
    const handle = client.workflow.getHandle(workflowId);
    try {
      await handle.signal(cancelSignal, _payload);
    } catch {
      // Signal 失败时退回直接 cancel
    }
    // 请求取消并等待 Temporal 确认（describe 状态变为 CANCELED）
    try {
      await handle.cancel();
    } catch {
      // 已结束或无法取消：describe 决定结果
    }
    for (let i = 0; i < 10; i++) {
      const desc = await handle.describe().catch(() => null);
      const status = String(desc?.status?.name || desc?.status || "").toLowerCase();
      if (status === "canceled" || status === "cancelled" || status === "terminated") {
        return { cancelled: true, status: "cancelled" };
      }
      if (status === "completed" || status === "failed") {
        return { cancelled: false, status };
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    return { cancelled: false, status: "pending" };
  }
}

export { Connection };
