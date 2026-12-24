import { describe, expect, it } from "vitest";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

/**
 * worker 入口是 ESM（package.json "type": "module"），Workflow 打包路径必须用 import.meta.url 解析，
 * 不能使用 CommonJS 的 require.resolve——否则 node dist/worker.js 启动即 ReferenceError。
 * 这里只依赖源码与源码目录，不依赖 dist 构建产物（CI 顺序为 typecheck → test → build）。
 */
describe("worker entry (ESM)", () => {
  const srcPath = fileURLToPath(new URL("../src/worker.ts", import.meta.url));
  const srcWorkflowsEntry = fileURLToPath(new URL("../src/workflows/index.ts", import.meta.url));

  it("resolves the workflows bundle with import.meta.url instead of require.resolve", () => {
    const source = readFileSync(srcPath, "utf8");
    expect(source).not.toMatch(/require\.resolve\s*\(/);
    expect(source).toMatch(/workflowsPath:\s*fileURLToPath\(new URL\("\.\/workflows\/index\.js",\s*import\.meta\.url\)\)/);
  });

  it("workflows bundle entry source exists next to the worker", () => {
    expect(existsSync(srcWorkflowsEntry)).toBe(true);
    const entry = readFileSync(srcWorkflowsEntry, "utf8");
    expect(entry).toMatch(/export\s*\{[^}]*\benterpriseReviewWorkflow\b/);
    expect(entry).toMatch(/export\s*\{[^}]*\bpublishStagehandWorkflow\b/);
  });

  it("workerConfigFromEnv falls back to local Temporal defaults", async () => {
    const { workerConfigFromEnv } = await import("../src/worker.js");
    const cfg = workerConfigFromEnv();
    expect(cfg.taskQueue).toBe(process.env.TEMPORAL_TASK_QUEUE || "vibe-blog-workflows");
    expect(cfg.namespace).toBe(process.env.TEMPORAL_NAMESPACE || "default");
    expect(cfg.address).toBe(process.env.TEMPORAL_ADDRESS || "127.0.0.1:7233");
  });
});
