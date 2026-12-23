import http from "node:http";
import { afterEach, describe, expect, it } from "vitest";
import { createServer } from "../src/server.js";
import { signInternalRequest } from "../src/adapters/python.js";
import type { ApprovalSignal, BlogTaskInput } from "../src/contracts.js";

const SECRET = "test-secret";

class FakeGateway {
  started: BlogTaskInput[] = [];
  signals: { workflowId: string; signal: ApprovalSignal }[] = [];
  cancelled: string[] = [];
  status = "running";
  async startBlogWorkflow(input: BlogTaskInput) {
    const existing = this.started.find((i) => i.workflow_id === input.workflow_id);
    this.started.push(input);
    return { workflow_id: input.workflow_id, run_id: "run-1", already_exists: Boolean(existing) };
  }
  async describeWorkflow(workflowId: string) {
    return { workflow_id: workflowId, run_id: "run-1", status: this.status, pending_approval_round: 1 };
  }
  async signalApproval(workflowId: string, signal: ApprovalSignal) {
    this.signals.push({ workflowId, signal });
    return { delivered: true };
  }
  async cancelWorkflow(workflowId: string) {
    this.cancelled.push(workflowId);
    return { cancelled: true, status: "cancelled" };
  }
  enterpriseStarted: unknown[] = [];
  enterpriseSignals: { workflowId: string; signal: unknown }[] = [];
  publishStarted: unknown[] = [];
  publishSignals: { workflowId: string; signal: unknown }[] = [];
  async startEnterpriseWorkflow(input: { workflow_id: string }) {
    this.enterpriseStarted.push(input);
    return { workflow_id: input.workflow_id, run_id: "run-e1", already_exists: false };
  }
  async signalEnterpriseApproval(workflowId: string, signal: unknown) {
    this.enterpriseSignals.push({ workflowId, signal });
    return { delivered: true };
  }
  async describeEnterpriseWorkflow(workflowId: string) {
    return { workflow_id: workflowId, run_id: "run-e1", status: "running", pending_approval_round: 1 };
  }
  async cancelEnterpriseWorkflow(workflowId: string, _payload: unknown) {
    this.cancelled.push(workflowId);
    return { cancelled: true, status: "cancelled" };
  }
  async startPublishWorkflow(input: { workflow_id: string }) {
    this.publishStarted.push(input);
    return { workflow_id: input.workflow_id, run_id: "run-p1", already_exists: false };
  }
  async signalPublishConfirmation(workflowId: string, signal: unknown) {
    this.publishSignals.push({ workflowId, signal });
    return { delivered: true };
  }
  async describePublishWorkflow(workflowId: string) {
    return { workflow_id: workflowId, run_id: "run-p1", status: "running", pending_approval_round: 1 };
  }
  async cancelPublishWorkflow(workflowId: string, _payload: unknown) {
    this.cancelled.push(workflowId);
    return { cancelled: true, status: "cancelled" };
  }
}

async function request(server: http.Server, method: string, path: string, payload?: unknown, opts: { signed?: boolean; timestamp?: number } = {}) {
  const address = server.address();
  const port = typeof address === "object" && address ? address.port : 0;
  const body = payload === undefined ? "" : JSON.stringify(payload);
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (opts.signed !== false) {
    Object.assign(headers, signInternalRequest(method, path, body, SECRET, "python-backend", opts.timestamp));
  }
  const resp = await fetch(`http://127.0.0.1:${port}${path}`, { method, headers, body: payload === undefined ? undefined : body });
  const text = await resp.text();
  return { status: resp.status, json: text ? JSON.parse(text) : null };
}

describe("workflow-ts internal API", () => {
  let server: http.Server;
  let gateway: FakeGateway;

  async function setup() {
    gateway = new FakeGateway();
    server = createServer({ gateway: gateway as never, hmacSecret: SECRET });
    await new Promise<void>((resolve) => server.listen(0, resolve));
  }

  afterEach(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  it("health endpoint is public and reports schema version", async () => {
    await setup();
    const resp = await request(server, "GET", "/internal/workflows/health", undefined, { signed: false });
    expect(resp.status).toBe(200);
    expect(resp.json.service).toBe("workflow-ts");
  });

  it("rejects unsigned or stale internal requests", async () => {
    await setup();
    const unsigned = await request(server, "POST", "/internal/workflows/blog", { task_id: "t1" }, { signed: false });
    expect(unsigned.status).toBe(401);
    const stale = await request(server, "POST", "/internal/workflows/blog", { task_id: "t1" }, { timestamp: Math.floor(Date.now() / 1000) - 3600 });
    expect(stale.status).toBe(401);
    expect(gateway.started.length).toBe(0);
  });

  it("starts workflow with stable workflow id and is idempotent per task", async () => {
    await setup();
    const input = { task_id: "t1", tenant_id: "t", workspace_id: "w", user_id: "u", params: { topic: "x" } };
    const first = await request(server, "POST", "/internal/workflows/blog", input);
    expect(first.status).toBe(202);
    expect(first.json.workflow_id).toBe("blog-t1");
    expect(first.json.already_exists).toBe(false);
    const second = await request(server, "POST", "/internal/workflows/blog", input);
    expect(second.json.already_exists).toBe(true);
  });

  it("delivers approval signal to Temporal gateway", async () => {
    await setup();
    const resp = await request(server, "POST", "/internal/workflows/blog-t1/signal/approval", {
      task_id: "t1", round: 1, request_id: "req-1", action: "edit", outline: { title: "edited" },
    });
    expect(resp.status).toBe(202);
    expect(gateway.signals[0].workflowId).toBe("blog-t1");
    expect(gateway.signals[0].signal.round).toBe(1);
    expect(gateway.signals[0].signal.action).toBe("edit");
  });

  it("cancels workflow and reports confirmation", async () => {
    await setup();
    const resp = await request(server, "POST", "/internal/workflows/blog-t1/cancel", { task_id: "t1", request_id: "c1" });
    expect(resp.status).toBe(202);
    expect(resp.json.cancelled).toBe(true);
    expect(gateway.cancelled).toEqual(["blog-t1"]);
  });

  it("exposes describe + by-task lookup", async () => {
    await setup();
    await request(server, "POST", "/internal/workflows/blog", { task_id: "t2", tenant_id: "t", workspace_id: "w", user_id: "u", params: {} });
    const byTask = await request(server, "GET", "/internal/workflows/by-task/t2");
    expect(byTask.status).toBe(200);
    expect(byTask.json.workflow.workflow_id).toBe("blog-t2");
    const desc = await request(server, "GET", "/internal/workflows/blog-t2");
    expect(desc.json.status).toBe("running");
    expect(desc.json.pending_approval_round).toBe(1);
  });
});
describe("workflow-ts internal API — phase 4 (enterprise review + stagehand publish)", () => {
  let server: http.Server;
  let gateway: FakeGateway;

  async function setup() {
    gateway = new FakeGateway();
    server = createServer({ gateway: gateway as never, hmacSecret: SECRET });
    await new Promise<void>((resolve) => server.listen(0, resolve));
  }

  afterEach(async () => {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  it("starts an enterprise review workflow with stable id and rejects unsigned calls", async () => {
    await setup();
    const input = { run_id: "wf_abc", template_id: "knowledge_qa", name: "n", input: { topic: "t" } };
    const unsigned = await request(server, "POST", "/internal/workflows/enterprise", input, { signed: false });
    expect(unsigned.status).toBe(401);
    const resp = await request(server, "POST", "/internal/workflows/enterprise", input);
    expect(resp.status).toBe(202);
    expect(resp.json.workflow_id).toBe("enterprise-wf_abc");
    expect(gateway.enterpriseStarted.length).toBe(1);
  });

  it("delivers enterprise approval signal and validates action", async () => {
    await setup();
    const bad = await request(server, "POST", "/internal/workflows/enterprise/enterprise-wf_abc/signal/approval", {
      run_id: "wf_abc", round: 1, request_id: "r1", action: "maybe",
    });
    expect(bad.status).toBe(400);
    const resp = await request(server, "POST", "/internal/workflows/enterprise/enterprise-wf_abc/signal/approval", {
      run_id: "wf_abc", round: 1, request_id: "r1", action: "revise", comment: "tighten",
    });
    expect(resp.status).toBe(202);
    expect(gateway.enterpriseSignals[0].workflowId).toBe("enterprise-wf_abc");
    expect((gateway.enterpriseSignals[0].signal as { action: string }).action).toBe("revise");
    const desc = await request(server, "GET", "/internal/workflows/enterprise/enterprise-wf_abc");
    expect(desc.status).toBe(200);
    expect(desc.json.pending_approval_round).toBe(1);
  });

  it("starts a publish workflow and delivers confirmation signals only with approve/reject", async () => {
    await setup();
    const input = { job_id: "job_1", platform: "csdn", title: "t", content: "c" };
    const started = await request(server, "POST", "/internal/workflows/publish", input);
    expect(started.status).toBe(202);
    expect(started.json.workflow_id).toBe("publish-job_1");
    const bad = await request(server, "POST", "/internal/workflows/publish/publish-job_1/signal/confirmation", {
      job_id: "job_1", round: 1, request_id: "c1", action: "confirm",
    });
    expect(bad.status).toBe(400);
    const ok = await request(server, "POST", "/internal/workflows/publish/publish-job_1/signal/confirmation", {
      job_id: "job_1", round: 1, request_id: "c1", action: "approve", actor: "u1",
    });
    expect(ok.status).toBe(202);
    expect(gateway.publishSignals[0].workflowId).toBe("publish-job_1");
    const cancelled = await request(server, "POST", "/internal/workflows/publish/publish-job_1/cancel", { job_id: "job_1" });
    expect(cancelled.status).toBe(202);
    expect(gateway.cancelled).toContain("publish-job_1");
  });

  it("reports 503 when the gateway lacks phase 4 methods (older gateway contracts)", async () => {
    const minimal = new FakeGateway();
    server = createServer({
      gateway: {
        startBlogWorkflow: minimal.startBlogWorkflow.bind(minimal),
        describeWorkflow: minimal.describeWorkflow.bind(minimal),
        signalApproval: minimal.signalApproval.bind(minimal),
        cancelWorkflow: minimal.cancelWorkflow.bind(minimal),
      } as never,
      hmacSecret: SECRET,
    });
    await new Promise<void>((resolve) => server.listen(0, resolve));
    const resp = await request(server, "POST", "/internal/workflows/publish", { job_id: "j2", platform: "csdn", title: "t", content: "c" });
    expect(resp.status).toBe(503);
  });
});
