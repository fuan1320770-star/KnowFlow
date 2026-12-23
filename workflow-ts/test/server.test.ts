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
