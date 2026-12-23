/**
 * TypeScript 工作流服务（内部控制 API，服务间 HMAC 鉴权）。
 *
 * 接口（v1，见 docs/plans/2026-12-23-phase0-baseline-inventory.md §5.1）：
 * - POST /internal/workflows/blog                      启动博客生成 Workflow（task_id 幂等，稳定 workflow_id）
 * - POST /internal/workflows/<workflow_id>/signal/approval  审批 Signal（round + request_id 去重）
 * - POST /internal/workflows/<workflow_id>/cancel       取消（请求 Temporal 取消并等待确认）
 * - GET  /internal/workflows/<workflow_id>              查询状态
 * - GET  /internal/workflows/by-task/<task_id>          按 task_id 查询（启动结果未知时的查询入口）
 * - GET  /internal/workflows/health                     健康检查
 * - GET  /internal/tools                                工具注册表
 * 阶段 4：
 * - POST /internal/workflows/enterprise                 启动企业审核流 Workflow（run_id 幂等，稳定 workflow_id）
 * - POST /internal/workflows/enterprise/<workflow_id>/signal/approval  审批 Signal（round + request_id 去重）
 * - POST /internal/workflows/enterprise/<workflow_id>/cancel            取消
 * - GET  /internal/workflows/enterprise/<workflow_id>                   查询状态
 * - POST /internal/workflows/publish                    启动 Stagehand 发布 Workflow（job_id 幂等）
 * - POST /internal/workflows/publish/<workflow_id>/signal/confirmation  发布确认 Signal（round + request_id 去重）
 * - POST /internal/workflows/publish/<workflow_id>/cancel               取消
 * - GET  /internal/workflows/publish/<workflow_id>                      查询状态
 */
import http from "node:http";
import crypto from "node:crypto";
import { TemporalGateway } from "./temporal.js";
import { listTools } from "./tools.js";
import type {
  ApprovalSignal,
  BlogTaskInput,
  EnterpriseApprovalSignal,
  EnterpriseReviewInput,
  PublishConfirmationSignal,
  PublishJobInput,
} from "./contracts.js";
import { SCHEMA_VERSION } from "./contracts.js";

type GatewayLike = Pick<TemporalGateway, "startBlogWorkflow" | "describeWorkflow" | "signalApproval" | "cancelWorkflow"> &
  Partial<Pick<TemporalGateway,
    | "startEnterpriseWorkflow" | "signalEnterpriseApproval" | "describeEnterpriseWorkflow" | "cancelEnterpriseWorkflow"
    | "startPublishWorkflow" | "signalPublishConfirmation" | "describePublishWorkflow" | "cancelPublishWorkflow">>;

export interface ServerDeps {
  gateway?: GatewayLike;
  hmacSecret?: string;
  timestampWindowSeconds?: number;
}

interface VerifiedRequest {
  body: string;
  json: Record<string, unknown>;
}

function verifyRequest(method: string, path: string, body: string, headers: http.IncomingHttpHeaders, secret: string, windowSeconds: number): boolean {
  const service = String(headers["x-vb-service"] || "");
  const ts = String(headers["x-vb-timestamp"] || "");
  const sig = String(headers["x-vb-signature"] || "");
  if (!service || !ts || !sig) return false;
  if (service !== "python-backend") return false;
  const tsInt = Number(ts);
  if (!Number.isFinite(tsInt)) return false;
  if (Math.abs(Math.floor(Date.now() / 1000) - tsInt) > windowSeconds) return false;
  const digest = crypto.createHash("sha256").update(body || "").digest("hex");
  const payload = `${ts}\n${method.toUpperCase()}\n${path}\n${digest}`;
  const expected = crypto.createHmac("sha256", secret).update(payload).digest("hex");
  const a = Buffer.from(sig);
  const b = Buffer.from(expected);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function readBody(req: http.IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    req.on("error", reject);
  });
}

function sendJson(res: http.ServerResponse, status: number, payload: unknown): void {
  const body = JSON.stringify(payload);
  res.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Content-Length": Buffer.byteLength(body) });
  res.end(body);
}

/** workflow_id -> task_id 的本地索引（describe 查询不到时按 task 映射兜底；重启后由 TS 侧按 ID 约定重建）。 */
const taskIndex = new Map<string, string>();

function workflowIdForTask(taskId: string, prefix = "blog"): string {
  return `${prefix}-${String(taskId || "").trim() || "unknown"}`;
}

/** 企业审核流/发布 Workflow 的网关方法在旧 FakeGateway 中可能缺失：缺失时返回 503（调用方按结果未知处理）。 */
function requireGatewayMethod<K extends keyof TemporalGateway>(gateway: GatewayLike, method: K): TemporalGateway[K] {
  const fn = (gateway as unknown as Record<string, unknown>)[method as string];
  if (typeof fn !== "function") {
    throw Object.assign(new Error(`gateway method unavailable: ${String(method)}`), { unavailable: true });
  }
  return fn as TemporalGateway[K];
}

export function createServer(deps: ServerDeps = {}): http.Server {
  const gateway = deps.gateway || new TemporalGateway();
  const secret = deps.hmacSecret || process.env.WORKFLOW_TS_HMAC_SECRET || process.env.SECRET_KEY || "vibe-blog-workflow-dev-secret";
  const windowSeconds = deps.timestampWindowSeconds ?? 300;

  return http.createServer(async (req, res) => {
    const method = (req.method || "GET").toUpperCase();
    const url = new URL(req.url || "/", "http://localhost");
    const path = url.pathname;
    try {
      // 健康检查与工具注册表不需要 HMAC（只读公开元数据）
      if (method === "GET" && path === "/internal/workflows/health") {
        return sendJson(res, 200, { status: "ok", service: "workflow-ts", schema_version: SCHEMA_VERSION });
      }
      const body = await readBody(req);
      if (!verifyRequest(method, path, body, req.headers, secret, windowSeconds)) {
        return sendJson(res, 401, { success: false, error: "internal auth failed" });
      }
      let json: Record<string, unknown> = {};
      if (body) {
        try {
          json = JSON.parse(body) as Record<string, unknown>;
        } catch {
          return sendJson(res, 400, { success: false, error: "invalid json" });
        }
      }

      if (method === "GET" && path === "/internal/tools") {
        return sendJson(res, 200, { success: true, tools: listTools() });
      }

      if (method === "POST" && path === "/internal/workflows/blog") {
        const input = json as unknown as BlogTaskInput;
        if (!input.task_id) return sendJson(res, 400, { success: false, error: "task_id is required" });
        if (!input.workflow_id) input.workflow_id = workflowIdForTask(input.task_id);
        if (!input.schema_version) input.schema_version = SCHEMA_VERSION;
        if (!input.params) input.params = {};
        const result = await gateway.startBlogWorkflow(input);
        taskIndex.set(input.task_id, result.workflow_id);
        return sendJson(res, 202, { success: true, ...result });
      }

      if (method === "GET" && path.startsWith("/internal/workflows/by-task/")) {
        const taskId = decodeURIComponent(path.slice("/internal/workflows/by-task/".length));
        const workflowId = taskIndex.get(taskId) || workflowIdForTask(taskId);
        const info = await gateway.describeWorkflow(workflowId);
        if (!info) return sendJson(res, 404, { success: false, error: "workflow not found" });
        return sendJson(res, 200, { success: true, workflow: { ...info, task_id: taskId } });
      }

      // query: /internal/workflows/<id>
      const approvalMatch = path.match(/^\/internal\/workflows\/([^/]+)\/signal\/approval$/);
      if (method === "POST" && approvalMatch) {
        const workflowId = decodeURIComponent(approvalMatch[1]);
        const signal: ApprovalSignal = {
          task_id: String(json.task_id || ""),
          round: Number(json.round || 0),
          request_id: String(json.request_id || ""),
          action: String(json.action || "accept"),
          outline: (json.outline as ApprovalSignal["outline"]) || null,
          actor: String(json.actor || ""),
        };
        if (!signal.request_id) return sendJson(res, 400, { success: false, error: "request_id is required" });
        try {
          const out = await gateway.signalApproval(workflowId, signal);
          return sendJson(res, 202, { success: true, ...out });
        } catch (err) {
          // Workflow 不存在：404；其余 503（调用方保留 delivered=0 以便对账补投）
          const message = (err as Error).message || "";
          if (/not found|NotFound/i.test(message)) return sendJson(res, 404, { success: false, error: message });
          return sendJson(res, 503, { success: false, error: message });
        }
      }

      const cancelMatch = path.match(/^\/internal\/workflows\/([^/]+)\/cancel$/);
      if (method === "POST" && cancelMatch) {
        const workflowId = decodeURIComponent(cancelMatch[1]);
        const out = await gateway.cancelWorkflow(workflowId, json);
        return sendJson(res, 202, { success: true, ...out });
      }

      // ── 阶段 4：企业审核流 ──
      if (method === "POST" && path === "/internal/workflows/enterprise") {
        const input = json as unknown as EnterpriseReviewInput;
        if (!input.run_id) return sendJson(res, 400, { success: false, error: "run_id is required" });
        if (!input.workflow_id) input.workflow_id = workflowIdForTask(input.run_id, "enterprise");
        if (!input.schema_version) input.schema_version = SCHEMA_VERSION;
        if (!input.input) input.input = {};
        try {
          const result = await requireGatewayMethod(gateway, "startEnterpriseWorkflow").call(gateway, input);
          taskIndex.set(input.run_id, result.workflow_id);
          return sendJson(res, 202, { success: true, ...result });
        } catch (err) {
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: (err as Error).message });
          throw err;
        }
      }
      const entApprovalMatch = path.match(/^\/internal\/workflows\/enterprise\/([^/]+)\/signal\/approval$/);
      if (method === "POST" && entApprovalMatch) {
        const workflowId = decodeURIComponent(entApprovalMatch[1]);
        const signal: EnterpriseApprovalSignal = {
          run_id: String(json.run_id || ""),
          round: Number(json.round || 0),
          request_id: String(json.request_id || ""),
          action: String(json.action || "approve") as EnterpriseApprovalSignal["action"],
          comment: String(json.comment || ""),
          actor: String(json.actor || ""),
        };
        if (!signal.request_id) return sendJson(res, 400, { success: false, error: "request_id is required" });
        if (!["approve", "revise", "reject"].includes(signal.action)) {
          return sendJson(res, 400, { success: false, error: "action must be approve, revise or reject" });
        }
        try {
          const out = await requireGatewayMethod(gateway, "signalEnterpriseApproval").call(gateway, workflowId, signal);
          return sendJson(res, 202, { success: true, ...out });
        } catch (err) {
          const message = (err as Error).message || "";
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: message });
          if (/not found|NotFound/i.test(message)) return sendJson(res, 404, { success: false, error: message });
          return sendJson(res, 503, { success: false, error: message });
        }
      }
      const entCancelMatch = path.match(/^\/internal\/workflows\/enterprise\/([^/]+)\/cancel$/);
      if (method === "POST" && entCancelMatch) {
        const workflowId = decodeURIComponent(entCancelMatch[1]);
        try {
          const out = await requireGatewayMethod(gateway, "cancelEnterpriseWorkflow").call(gateway, workflowId, json);
          return sendJson(res, 202, { success: true, ...out });
        } catch (err) {
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: (err as Error).message });
          throw err;
        }
      }
      const entDescribeMatch = path.match(/^\/internal\/workflows\/enterprise\/([^/]+)$/);
      if (method === "GET" && entDescribeMatch) {
        const workflowId = decodeURIComponent(entDescribeMatch[1]);
        const info = await requireGatewayMethod(gateway, "describeEnterpriseWorkflow").call(gateway, workflowId);
        if (!info) return sendJson(res, 404, { success: false, error: "workflow not found" });
        return sendJson(res, 200, { success: true, workflow: info, status: info.status, pending_approval_round: info.pending_approval_round || 0 });
      }

      // ── 阶段 4：Stagehand 浏览器发布 ──
      if (method === "POST" && path === "/internal/workflows/publish") {
        const input = json as unknown as PublishJobInput;
        if (!input.job_id) return sendJson(res, 400, { success: false, error: "job_id is required" });
        if (!input.workflow_id) input.workflow_id = workflowIdForTask(input.job_id, "publish");
        if (!input.schema_version) input.schema_version = SCHEMA_VERSION;
        try {
          const result = await requireGatewayMethod(gateway, "startPublishWorkflow").call(gateway, input);
          taskIndex.set(input.job_id, result.workflow_id);
          return sendJson(res, 202, { success: true, ...result });
        } catch (err) {
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: (err as Error).message });
          throw err;
        }
      }
      const pubConfirmMatch = path.match(/^\/internal\/workflows\/publish\/([^/]+)\/signal\/confirmation$/);
      if (method === "POST" && pubConfirmMatch) {
        const workflowId = decodeURIComponent(pubConfirmMatch[1]);
        const signal: PublishConfirmationSignal = {
          job_id: String(json.job_id || ""),
          round: Number(json.round || 0),
          request_id: String(json.request_id || ""),
          action: String(json.action || "approve") as PublishConfirmationSignal["action"],
          actor: String(json.actor || ""),
          comment: String(json.comment || ""),
        };
        if (!signal.request_id) return sendJson(res, 400, { success: false, error: "request_id is required" });
        if (signal.action !== "approve" && signal.action !== "reject") {
          return sendJson(res, 400, { success: false, error: "action must be approve or reject" });
        }
        try {
          const out = await requireGatewayMethod(gateway, "signalPublishConfirmation").call(gateway, workflowId, signal);
          return sendJson(res, 202, { success: true, ...out });
        } catch (err) {
          const message = (err as Error).message || "";
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: message });
          if (/not found|NotFound/i.test(message)) return sendJson(res, 404, { success: false, error: message });
          return sendJson(res, 503, { success: false, error: message });
        }
      }
      const pubCancelMatch = path.match(/^\/internal\/workflows\/publish\/([^/]+)\/cancel$/);
      if (method === "POST" && pubCancelMatch) {
        const workflowId = decodeURIComponent(pubCancelMatch[1]);
        try {
          const out = await requireGatewayMethod(gateway, "cancelPublishWorkflow").call(gateway, workflowId, json);
          return sendJson(res, 202, { success: true, ...out });
        } catch (err) {
          if ((err as { unavailable?: boolean }).unavailable) return sendJson(res, 503, { success: false, error: (err as Error).message });
          throw err;
        }
      }
      const pubDescribeMatch = path.match(/^\/internal\/workflows\/publish\/([^/]+)$/);
      if (method === "GET" && pubDescribeMatch) {
        const workflowId = decodeURIComponent(pubDescribeMatch[1]);
        const info = await requireGatewayMethod(gateway, "describePublishWorkflow").call(gateway, workflowId);
        if (!info) return sendJson(res, 404, { success: false, error: "workflow not found" });
        return sendJson(res, 200, { success: true, workflow: info, status: info.status, pending_approval_round: info.pending_approval_round || 0 });
      }

      const describeMatch = path.match(/^\/internal\/workflows\/([^/]+)$/);
      if (method === "GET" && describeMatch) {
        const workflowId = decodeURIComponent(describeMatch[1]);
        const info = await gateway.describeWorkflow(workflowId);
        if (!info) return sendJson(res, 404, { success: false, error: "workflow not found" });
        return sendJson(res, 200, { success: true, workflow: info, status: info.status, pending_approval_round: info.pending_approval_round || 0 });
      }

      return sendJson(res, 404, { success: false, error: "not found" });
    } catch (err) {
      return sendJson(res, 500, { success: false, error: (err as Error).message });
    }
  });
}

export function startServer(port = Number(process.env.WORKFLOW_TS_PORT || 8787), deps: ServerDeps = {}): http.Server {
  const server = createServer(deps);
  server.listen(port, () => {
    // eslint-disable-next-line no-console
    console.log(`[workflow-ts] http server listening on :${port}`);
  });
  return server;
}

if (process.argv[1] && process.argv[1].endsWith("server.js")) {
  startServer();
}
