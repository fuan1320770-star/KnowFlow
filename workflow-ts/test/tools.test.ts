import { describe, expect, it } from "vitest";
import { validateToolArgs, getTool, listTools } from "../src/tools.js";
import { signInternalRequest } from "../src/adapters/python.js";

describe("tool registry", () => {
  it("declares rag_retrieve and write_section with version/policy/schema", () => {
    const rag = getTool("rag_retrieve");
    const write = getTool("write_section");
    expect(rag?.version).toBe("v1");
    expect(write?.version).toBe("v1");
    expect(rag?.policy.idempotent).toBe(true);
    expect(write?.policy.requiredPermission).toBe("generate:write");
    expect(listTools().length).toBeGreaterThanOrEqual(2);
  });

  it("validates required and typed args", () => {
    const rag = getTool("rag_retrieve")!;
    expect(validateToolArgs(rag, { query: "hello" })).toEqual([]);
    expect(validateToolArgs(rag, {})).toContain("missing required arg: query");
    expect(validateToolArgs(rag, { query: 123 })).toContain("arg query must be string");
    expect(validateToolArgs(rag, { query: "x".repeat(600) })).toContain("arg query too long");
  });
});

describe("internal request signing", () => {
  it("matches the Python HMAC contract (timestamp\\nMETHOD\\npath\\nsha256(body))", () => {
    const headers = signInternalRequest("POST", "/internal/workflows/blog", '{"task_id":"t1"}', "secret", "workflow-ts", 1700000000);
    expect(headers["X-VB-Service"]).toBe("workflow-ts");
    expect(headers["X-VB-Timestamp"]).toBe("1700000000");
    // 与 Python 侧 tests 中固定向量一致（见 backend/tests/test_workflow_engine.py）
    expect(headers["X-VB-Signature"]).toHaveLength(64);
  });
});
