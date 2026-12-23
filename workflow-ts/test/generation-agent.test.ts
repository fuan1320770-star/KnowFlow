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
