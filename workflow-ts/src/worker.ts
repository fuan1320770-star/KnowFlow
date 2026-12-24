/**
 * Temporal Worker：注册 Workflow 与 Activity，监听 TEMPORAL_TASK_QUEUE。
 * 隔离环境使用独立 TEMPORAL_NAMESPACE（开发/测试/灰度分开）。
 */
import { NativeConnection, Worker } from "@temporalio/worker";
import { fileURLToPath } from "node:url";
import * as activities from "./activities.js";

export interface WorkerConfig {
  address: string;
  namespace: string;
  taskQueue: string;
}

export function workerConfigFromEnv(): WorkerConfig {
  return {
    address: process.env.TEMPORAL_ADDRESS || "127.0.0.1:7233",
    namespace: process.env.TEMPORAL_NAMESPACE || "default",
    taskQueue: process.env.TEMPORAL_TASK_QUEUE || "vibe-blog-workflows",
  };
}

export async function runWorker(cfg: WorkerConfig = workerConfigFromEnv()): Promise<void> {
  const connection = await NativeConnection.connect({ address: cfg.address });
  const worker = await Worker.create({
    connection,
    namespace: cfg.namespace,
    taskQueue: cfg.taskQueue,
    workflowsPath: fileURLToPath(new URL("./workflows/index.js", import.meta.url)),
    activities,
    maxConcurrentActivityTaskExecutions: Number(process.env.WORKFLOW_TS_ACTIVITY_CONCURRENCY || 8),
    maxConcurrentWorkflowTaskExecutions: Number(process.env.WORKFLOW_TS_WORKFLOW_CONCURRENCY || 16),
  });
  // eslint-disable-next-line no-console
  console.log(`[workflow-ts] worker ready address=${cfg.address} namespace=${cfg.namespace} queue=${cfg.taskQueue}`);
  await worker.run();
}

if (process.argv[1] && process.argv[1].endsWith("worker.js")) {
  runWorker().catch((err) => {
    // eslint-disable-next-line no-console
    console.error("[workflow-ts] worker crashed:", err);
    process.exit(1);
  });
}
