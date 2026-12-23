# workflow-ts — TypeScript + Temporal 博客生成主链路

方案：`docs/plans/2026-12-23-durable-workflow-stagehand-plan.md`（阶段 1 隔离环境试点）。
Python 后端仍是业务数据、鉴权、配额、RAG 与产物存储的权威；本服务负责博客生成的持久化编排：

- `src/workflows/blog-generation.ts`：Temporal Workflow（大纲 → 人工确认 Signal → 章节写作 → 组装 → 终态回写）
- `src/activities.ts`：Activity（调用 Python 兼容/内部接口，事件上报）
- `src/agents/generation-agent.ts` + `src/tools.ts`：工具注册表（`rag_retrieve` / `write_section`）与生成 Agent 的工具分派、重试策略
- `src/server.ts`：内部 HTTP 控制面（v1，服务间 HMAC 鉴权）
- `src/worker.ts`：Temporal Worker

## 本地开发

```bash
cd workflow-ts
npm install
npm run typecheck
npm test
npm run build
```

启动（需先运行 Temporal，可用 `docker/docker-compose.yml` 中的 `temporal` 服务）：

```bash
# HTTP 控制面（Python 调用）
WORKFLOW_TS_HMAC_SECRET=dev-secret TEMPORAL_ADDRESS=127.0.0.1:7233 npm start
# Temporal Worker
WORKFLOW_TS_HMAC_SECRET=dev-secret PYTHON_BACKEND_URL=http://127.0.0.1:5001 npm run worker
```

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WORKFLOW_TS_PORT` | `8787` | HTTP 控制面端口 |
| `WORKFLOW_TS_HMAC_SECRET` | `SECRET_KEY` 或 dev 值 | 与 Python `WORKFLOW_TS_HMAC_SECRET` 一致 |
| `TEMPORAL_ADDRESS` | `127.0.0.1:7233` | Temporal Server 地址 |
| `TEMPORAL_NAMESPACE` | `default` | 隔离环境使用独立 Namespace |
| `TEMPORAL_TASK_QUEUE` | `vibe-blog-workflows` | Task Queue |
| `PYTHON_BACKEND_URL` | `http://127.0.0.1:5001` | Python 后端内部接口地址（compose 内 `http://backend:5000`） |
| `PYTHON_INTERNAL_TIMEOUT_MS` | `60000` | 调 Python 内部接口超时 |
| `WORKFLOW_TS_ACTIVITY_CONCURRENCY` | `8` | Activity 并发 |
| `WORKFLOW_TS_WORKFLOW_CONCURRENCY` | `16` | Workflow 并发 |

## 内部接口（v1）

请求头：`X-VB-Service: python-backend`、`X-VB-Timestamp`（秒）、`X-VB-Signature`
（签名串 `"{ts}\n{METHOD}\n{path}\n{sha256(body)}"`，HMAC-SHA256，时间窗 300s）。

- `GET  /internal/workflows/health`（公开）
- `GET  /internal/tools`
- `POST /internal/workflows/blog` 启动（`task_id` 幂等，稳定 `workflow_id = blog-<task_id>`）
- `GET  /internal/workflows/by-task/<task_id>` 按任务查询
- `GET  /internal/workflows/<workflow_id>` 查询状态（含 `pending_approval_round`）
- `POST /internal/workflows/<workflow_id>/signal/approval` 审批 Signal（`round` + `request_id` 去重）
- `POST /internal/workflows/<workflow_id>/cancel` 取消（请求 Temporal 取消并等待确认）

接口契约与 Python 侧 `backend/services/workflow_engine/` 配套，详见 `docs/plans/2026-12-23-phase0-baseline-inventory.md`。
