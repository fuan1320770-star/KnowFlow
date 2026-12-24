import { describe, expect, it, vi } from "vitest";
import { invokeTool } from "../src/agents/generation-agent.js";
import type { AdapterConfig } from "../src/adapters/python.js";

const cfg: AdapterConfig = { baseUrl: "http://python.local", hmacSecret: "s", timeoutMs: 5000 };

function identity(permissions: string[]) {
  return { task_id: "t1", tenant_id: "tenant", workspace_id: "ws", user_id: "u1", permissions };
}

describe("tool dispatcher (generation agent)", () => {
  it("rejects invalid args without calling Python", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      invokeTool("rag_retrieve", { query: "" }, { identity: identity(["kb:read"]), logicalStepId: "s1:retrieve", idempotencyKey: "k1", cfg }),
    ).rejects.toMatchObject({ record: { status: "rejected" } });
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("rejects when caller lacks the required permission", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      invokeTool("write_section", { section_id: "s1", title: "t" }, { identity: identity(["kb:read"]), logicalStepId: "s1:write", idempotencyKey: "k2", cfg }),
    ).rejects.toMatchObject({ record: { status: "rejected", error: "permission denied: generate:write" } });
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("calls versioned rag retrieve endpoint and returns citations", async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ results: [{ chunk_id: "c1", document_id: "d1", title: "Doc", content: "text", score: 0.9 }], no_answer: false }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const { result, record } = await invokeTool<{ results: unknown[] }>(
      "rag_retrieve",
      { query: "what is x", top_k: 3 },
      { identity: identity(["kb:read"]), logicalStepId: "s1:retrieve", idempotencyKey: "k3", cfg },
    );
    expect(record.status).toBe("ok");
    expect(record.attempts).toBe(1);
    expect(result.results).toHaveLength(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("http://python.local/internal/workflow/rag/retrieve");
    expect((init.headers as Record<string, string>)["X-VB-Service"]).toBe("workflow-ts");
    expect((init.headers as Record<string, string>)["X-Request-Id"]).toBe("k3");
    vi.unstubAllGlobals();
  });

  it("retries on 5xx with exponential backoff and keeps the stable idempotency key", async () => {
    let calls = 0;
    const fetchMock = vi.fn(async () => {
      calls += 1;
      if (calls === 1) return new Response("boom", { status: 503 });
      return new Response(JSON.stringify({ section_id: "s1", title: "T", markdown: "## T\nbody", word_count: 2 }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const sleeps: number[] = [];
    const { record } = await invokeTool(
      "write_section",
      { section_id: "s1", title: "T" },
      { identity: identity(["generate:write"]), logicalStepId: "s1:write", idempotencyKey: "stable-key", cfg, sleep: async (ms) => { sleeps.push(ms); } },
    );
    expect(record.status).toBe("ok");
    expect(record.attempts).toBe(2);
    expect(sleeps).toEqual([500]);
    const calls_ = fetchMock.mock.calls as unknown as [string, RequestInit][];
    expect((calls_[0][1].headers as Record<string, string>)["X-Request-Id"]).toBe("stable-key");
    expect((calls_[1][1].headers as Record<string, string>)["X-Request-Id"]).toBe("stable-key");
    vi.unstubAllGlobals();
  });

  it("does not retry 4xx business rejections", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ error: "bad" }), { status: 400 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      invokeTool("rag_retrieve", { query: "q" }, { identity: identity(["kb:read"]), logicalStepId: "s1", idempotencyKey: "k", cfg }),
    ).rejects.toMatchObject({ record: { status: "failed", attempts: 1 } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });
});
describe("phase 4 tools (enterprise review + publish)", () => {
  it("declares confirmationRequired and reconcileBeforeRetry on browser_publish", async () => {
    const { getTool } = await import("../src/tools.js");
    const tool = getTool("browser_publish");
    expect(tool?.policy.sideEffect).toBe(true);
    expect(tool?.policy.confirmationRequired).toBe(true);
    expect(tool?.policy.reconcileBeforeRetry).toBe(true);
    expect(tool?.policy.maxAttempts).toBe(1);
    expect(tool?.policy.requiredPermission).toBe("publish:write");
    expect(getTool("publish_confirm")?.policy.requiredPermission).toBe("publish:confirm");
    expect(getTool("enterprise_draft")?.policy.requiredPermission).toBe("generate:write");
    expect(getTool("enterprise_quality_check")?.policy.requiredPermission).toBe("generate:write");
    expect(getTool("publish_account_resolve")?.policy.sideEffect).toBe(false);
  });

  it("dispatches enterprise_retrieve, enterprise_draft (with template_id) and enterprise_quality_check to internal python endpoints", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/enterprise/retrieve")) return new Response(JSON.stringify({ results: [{ document_id: "d1", chunk_id: "c1", title: "T", content: "x" }], generation_step: "analyze", quality_check_enabled: true }), { status: 200 });
      if (url.endsWith("/enterprise/quality-check")) return new Response(JSON.stringify({ status: "needs_revision", checks: [{ name: "required_sections", passed: false, detail: "缺少必需章节：风险" }], issues: ["required_sections：缺少必需章节：风险"], issue_count: 1 }), { status: 200 });
      return new Response(JSON.stringify({ draft: "draft [d1:c1]", source: "fallback", generation_step: "analyze", template_id: "document_review" }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = await invokeTool<{ results: unknown[]; generation_step?: string }>(
      "enterprise_retrieve",
      { run_id: "wf_1", topic: "t", template_id: "document_review" },
      { identity: identity(["kb:read"]), logicalStepId: "retrieve", idempotencyKey: "wf_1:retrieve", cfg },
    );
    expect(result.results).toHaveLength(1);
    expect(result.generation_step).toBe("analyze");
    const drafted = await invokeTool<{ draft: string; generation_step?: string }>(
      "enterprise_draft",
      { run_id: "wf_1", template_id: "document_review", topic: "t", evidence: "e" },
      { identity: identity(["generate:write"]), logicalStepId: "analyze", idempotencyKey: "wf_1:draft:0", cfg },
    );
    expect(drafted.result.draft).toContain("[d1:c1]");
    expect(drafted.result.generation_step).toBe("analyze");
    const checked = await invokeTool<{ status: string; issues: string[] }>(
      "enterprise_quality_check",
      { run_id: "wf_1", draft: "draft [d1:c1]", round: 1 },
      { identity: identity(["generate:write"]), logicalStepId: "quality_check", idempotencyKey: "wf_1:quality:1", cfg },
    );
    expect(checked.result.status).toBe("needs_revision");
    expect(checked.result.issues[0]).toContain("required_sections");
    const urls = (fetchMock.mock.calls as unknown as [string, { body?: string }][]).map((c) => c[0]);
    expect(urls[0]).toBe("http://python.local/internal/workflow/enterprise/retrieve");
    expect(urls[1]).toBe("http://python.local/internal/workflow/enterprise/draft");
    expect(urls[2]).toBe("http://python.local/internal/workflow/enterprise/quality-check");
    const draftBody = JSON.parse(String(fetchMock.mock.calls[1][1]?.body || "{}"));
    expect(draftBody.template_id).toBe("document_review");
    vi.unstubAllGlobals();
  });

  it("requires publish:write permission for browser_publish and publish_reconcile without calling Python", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      invokeTool("browser_publish", { job_id: "j1", platform: "csdn", title: "t", content: "c", confirmation_request_id: "r1" },
        { identity: identity(["kb:read"]), logicalStepId: "publish", idempotencyKey: "j1:attempt:1", cfg }),
    ).rejects.toMatchObject({ record: { status: "rejected", error: "permission denied: publish:write" } });
    await expect(
      invokeTool("publish_confirm", { job_id: "j1", request_id: "r1", action: "approve" },
        { identity: identity(["publish:write"]), logicalStepId: "confirm", idempotencyKey: "j1:confirm:1:r1", cfg }),
    ).rejects.toMatchObject({ record: { status: "rejected", error: "permission denied: publish:confirm" } });
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("does not retry browser_publish on 5xx (single attempt; workflow reconciles instead)", async () => {
    const fetchMock = vi.fn(async () => new Response("boom", { status: 503 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      invokeTool("browser_publish", { job_id: "j1", platform: "csdn", title: "t", content: "c", confirmation_request_id: "r1" },
        { identity: identity(["publish:write"]), logicalStepId: "publish", idempotencyKey: "j1:attempt:1", cfg }),
    ).rejects.toMatchObject({ record: { status: "failed", attempts: 1 } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    vi.unstubAllGlobals();
  });
});
