# VibeBlog · 博客生成平台 + 企业知识库

vibe-blog 是一个基于多 Agent 工作流的长文内容生成项目，目标是把资料检索、内容规划、章节写作、代码生成、配图生成、质量审核和导出流程串成一个可运行的系统；同时集成企业知识库与混合检索（Hybrid RAG）平台，为写作提供权限感知的检索与引用能力。

## 核心能力

- 多 Agent 协作：研究、规划、写作、追问、审校、组装分工明确
- 检索增强：支持联网检索、知识补全、来源筛选和引用整理
- 内容生成：支持长文、代码块、Mermaid 图表和 AI 配图
- 前后端联动：提供实时进度、Markdown 预览和多格式导出
- 扩展模块：包含知识库检索、教程评估、图文内容和发布相关能力

## Enterprise Knowledge Base & Hybrid RAG

An enterprise-oriented knowledge-base platform for multi-format document ingestion, permission-aware retrieval, cited answers, connector synchronization, retrieval observability, and reproducible evaluation.

- Ingests PDF, Word, PowerPoint, Markdown, and TXT documents.
- Parses documents into structured content, parent-child chunks, summaries, and image evidence.
- Combines BM25, vector, and image retrieval with Reciprocal Rank Fusion (RRF).
- Supports optional Cross-Encoder reranking and parent-child context expansion.
- Applies tenant, user, role, group, and role-inheritance permissions before retrieval.
- Supports local-directory and Feishu connectors with checksum/revision-based incremental sync, retries, asynchronous jobs, and webhook-triggered refresh.
- Returns citations, source metadata, retrieval traces, latency, permission-filtering information, and `NOT_FOUND` for unsupported questions.
- Provides RAG Debug, index status, health/readiness checks, audit logs, and JSON/Markdown evaluation reports.

### Architecture

```text
Documents / Connectors
        ↓
Parsing and normalization
        ↓
Structured chunks + document/image embeddings
        ↓
Permission filtering
        ↓
BM25 + vector + image recall
        ↓
RRF fusion → optional Cross-Encoder reranking
        ↓
Parent-child context expansion
        ↓
Cited answer or NOT_FOUND
        ↓
Audit logs and evaluation reports
```

The backend supports OpenAI-compatible embeddings, local sentence-transformer models, and a deterministic local-hash provider for offline evaluation. The default offline evaluator uses SQLite and local-hash embeddings.

## 技术栈

### 后端

- Python 3.10+
- Flask
- LangGraph
- Jinja2
- Server-Sent Events
- MySQL 8.0（本地开发保留 SQLite 降级）+ Redis 7 + 独立 Worker

### 前端

- Vue 3
- Vite
- TypeScript
- Mermaid
- Vitest

### 相关服务

- OpenAI 兼容模型接口
- 智谱搜索
- 图像生成服务
- Langfuse 链路追踪
- Chroma / Elasticsearch（知识库检索）

## 快速开始

### 方式一：Docker

```bash
cp backend/.env.example backend/.env
docker compose -f docker/docker-compose.yml up -d
```

compose 默认包含 `mysql`、`redis`、`backend`（gunicorn `API_WORKERS × API_THREADS`）、`worker`（独立任务 Worker）、`frontend`、`nginx`，以及知识库使用的 `chroma`、`elasticsearch`。
不配置 `DB_BACKEND`/`QUEUE_BACKEND` 时默认走 MySQL + Redis + Worker；本地回退可在 `backend/.env` 设 `DB_BACKEND=sqlite`、`QUEUE_BACKEND=local`。
部署、压测、归档、多用户与 ModelGuard 插件说明见 [docs/high-concurrency-deploy.md](./docs/high-concurrency-deploy.md)。

启动后访问：

- 前端：`http://localhost:3000`
- API：`http://localhost:5000`

### 方式二：本地开发

1. 克隆仓库

```bash
git clone https://github.com/sdbfhbw/vibe-blog
cd vibe-blog
```

2. 创建虚拟环境并安装依赖

```bash
python -m venv .venv
pip install -r requirements-dev.txt
npm run install:frontend
```

3. 配置环境变量

```bash
cp backend/.env.example backend/.env
```

4. 启动后端

```bash
cd backend
python app.py
```

5. 启动前端

```bash
cd frontend
npm run dev
```

本地开发默认访问：

- 前端：`http://localhost:5173`
- API：`http://localhost:5001/api`

> Windows PowerShell 下也可用 `npm.cmd` / `.\.venv\Scripts\python.exe backend/app.py` 的方式启动，后端地址为 `http://127.0.0.1:5001`。

## 环境变量

完整配置见 [backend/.env.example](./backend/.env.example)。常用变量如下：

| 变量 | 说明 |
| --- | --- |
| `OPENAI_API_KEY` | OpenAI 兼容接口密钥 |
| `OPENAI_API_BASE` | OpenAI 兼容接口地址 |
| `TEXT_MODEL` | 文本生成模型 |
| `ZAI_SEARCH_API_KEY` | 智谱搜索密钥 |
| `NANO_BANANA_API_KEY` | 图像生成服务密钥 |
| `TRACE_ENABLED` | 是否启用 Langfuse 链路追踪 |
| `DB_BACKEND` / `DATABASE_URL` | 存储后端：`sqlite`（默认）/ `mysql` 及连接串 |
| `QUEUE_BACKEND` / `REDIS_URL` | 队列后端：`local`（默认）/ `redis`（Redis Streams + 独立 Worker） |
| `API_WORKERS` / `API_THREADS` | gunicorn 进程数/线程数（SSE 长连接占线程） |
| `RATE_LIMIT_BACKEND` | 限流后端：`local` / `redis` |
| `MEMORY_ENABLED` | 长期记忆（MySQL/SQLite + Chroma + Outbox + 混合召回）开关，默认关闭 |
| `ARCHIVE_ENABLED` | 会话归档（热/温/冷）开关，默认关闭 |
| `USER_AUTH_REQUIRED` / `USER_ADMIN_IDS` | 多用户身份与管理员；默认兼容 `X-User-Id` |
| `MODELGUARD_ENABLED` | ModelGuard 插件（网关/ToolGate/审计事件）开关，默认关闭 |

## 项目结构

```text
vibe-blog/
├── backend/
│   ├── app.py                         # Flask 应用入口
│   ├── worker.py                      # 独立任务 Worker 入口
│   ├── routes/                        # API 路由（博客、知识库、队列、任务、发布…）
│   ├── services/
│   │   ├── blog_generator/            # 多 Agent 博客生成核心
│   │   │   ├── agents/                # Writer、Planner、Reviewer 等 Agent
│   │   │   ├── orchestrator/          # 工作流编排
│   │   │   ├── services/              # 搜索、抓取、来源筛选等能力
│   │   │   ├── tools/                 # Agent 工具封装
│   │   │   └── workflow_configs/      # 工作流配置
│   │   ├── chat/                      # 聊天与写作会话
│   │   ├── db/                        # SQLite / MySQL 适配层与方言
│   │   ├── task_queue/                # Redis Streams 队列、定时任务与 Worker 运行时
│   │   ├── auth/                      # 多用户身份、配额与签名输出
│   │   ├── memory/                    # 长期记忆（双写 + Outbox + 混合召回）
│   │   ├── archive/                   # 会话热/温/冷归档
│   │   ├── notifications/             # 通知 Outbox
│   │   ├── publishers/                # 发布平台适配
│   │   └── …                          # 解析、嵌入、检索、ACL、连接器等
│   ├── migrations/mysql/              # MySQL 初始化迁移脚本
│   ├── eval/                          # 检索评估脚本与数据
│   ├── tests/                         # 后端测试
│   └── vibe_reviewer/                 # 教程质量评估模块
├── frontend/
│   ├── src/
│   │   ├── components/                # 页面组件
│   │   ├── composables/               # 组合式逻辑
│   │   ├── services/                  # 前端 API 封装
│   │   ├── stores/                    # 状态管理
│   │   └── views/                     # 页面视图
│   └── __tests__/                     # 前端测试
├── docker/                            # Docker Compose 与部署配置
├── docs/                              # 设计、部署和迁移方案文档
├── tests/                             # 端到端与跨模块测试
├── requirements.txt                   # 后端运行依赖入口
├── requirements-dev.txt               # 后端开发与测试依赖入口
└── package.json                       # 前端命令入口
```

## 测试

```bash
# 后端
pytest

# 前端
npm run test:frontend
```

## Five-minute demo

```powershell
.\.venv\Scripts\python.exe backend/demo_data/generate_demo_assets.py
```

1. Upload a Markdown, TXT, PDF, Word, or PowerPoint document in the knowledge-base console.
2. Wait for parsing and indexing to move the document from `pending` to `ready`.
3. Run a local-directory connector sync and modify a source file to demonstrate checksum-based refresh.
4. Query with different tenant/user/role/group headers to verify permission filtering.
5. Inspect citations, source metadata, retrieval traces, and `NOT_FOUND` behavior.
6. Open RAG Debug and RAG Eval to inspect retrieval stages and failed cases.

## Reproducible evaluation

The repository contains a deterministic Gold Query evaluation workflow:

- 15 evaluation documents;
- 197 generated chunks;
- 120 Gold Queries: 115 positive cases and 5 no-answer cases;
- text, code, table, image, parent-child, document-recall, generation-topic, and no-answer categories.

Run the evaluation with:

```powershell
.\.venv\Scripts\python.exe backend/eval/run_gold_retrieval_eval.py
```

The current checked-in result reports:

| Metric | Result |
| --- | ---: |
| Document Hit@5 | 0.6174 |
| Chunk Hit@5 | 0.5913 |
| MRR | 0.5230 |
| No-answer accuracy | 1.0000 |

An additional ablation workflow compares vector-only, BM25-only, RRF, Cross-Encoder reranking, parent-child context, and multimodal retrieval:

```powershell
.\.venv\Scripts\python.exe backend/eval/run_ablation_report.py --top-k 10 --output-dir backend/eval/reports
```

These numbers describe the checked-in reproducible evaluation corpus. They are not claims about the size or accuracy of a production enterprise corpus. Use the latest generated report when presenting results.

## API health checks

```text
GET /health
GET /ready
GET /api/knowledge-base/indices/status
```

## 相关文档

- [高并发部署指南（MySQL + Redis + Worker）](./docs/high-concurrency-deploy.md)
- [TypeScript + Temporal 博客生成迁移方案](./docs/plans/2026-12-23-durable-workflow-stagehand-plan.md)
- [MySQL/Redis 高并发改造方案](./docs/plans/2026-12-23-mysql-redis-concurrency.md)
- [V2 demo playbook](docs/v2-demo-playbook.md)
- [Evaluation workflow](backend/eval/README.md)
- [Testing guide](TESTING.md)
- [CHANGELOG.md](./CHANGELOG.md)
- [CONTRIBUTING.md](./CONTRIBUTING.md)
- [SECURITY.md](./SECURITY.md)

## License

[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)
