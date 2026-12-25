<div align="center">

# KnowFlow

**面向企业协作的持久化多 Agent 写作与权限感知知识库（Hybrid RAG）平台**

<p>
  <a href="./docs/workflow-workbench.md"><img src="https://img.shields.io/badge/Workflow-Temporal_%2B_TypeScript-6366f1?style=flat-square" alt="Temporal + TypeScript" /></a>
  <img src="https://img.shields.io/badge/Backend-Python_3.10%2B_%7C_Flask-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python Flask" />
  <img src="https://img.shields.io/badge/Frontend-Vue_3_%7C_Vite-42b883?style=flat-square&logo=vuedotjs&logoColor=white" alt="Vue 3" />
  <img src="https://img.shields.io/badge/Storage-MySQL_8.0_%7C_Redis_7-00758f?style=flat-square" alt="MySQL & Redis" />
  <img src="https://img.shields.io/badge/RAG-Chroma_%7C_Elasticsearch-ff6f00?style=flat-square" alt="Hybrid RAG" />
  <a href="https://creativecommons.org/licenses/by-nc-sa/4.0/"><img src="https://img.shields.io/badge/License-CC_BY--NC--SA_4.0-lightgrey?style=flat-square" alt="License" /></a>
</p>

<p>
  <a href="#核心能力">核心能力</a> ·
  <a href="#架构概览">架构概览</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#环境变量">环境变量</a> ·
  <a href="#离线评测">离线评测</a> ·
  <a href="#文档索引">文档索引</a>
</p>

</div>

---

**KnowFlow** 将多 Agent 长文内容生产与企业级知识库检索融为一体，打通 **「文档入库与混合检索 → 持久化工作流编排与人工审批 → 飞书 SSO 与组织权限隔离 → 受控发布与回执对账」** 全链路。

## 核心能力

| 模块 | 核心特性 |
| :--- | :--- |
| **持久化多 Agent 工作流** | 采用 **Python（数据面）+ TypeScript / Temporal（控制面）** 双层架构，兼容原 LangGraph 引擎；支持多章节并发写作、`Signal` 长周期人工审批与修订循环。业务产物先落库再回报引用 ID，配合幂等键防止重试重复写入，前端通过快照与 **SSE `last_id`** 断线续传。 |
| **企业知识库与 Hybrid RAG** | 支持 PDF / Word / PowerPoint / Markdown / TXT **对象存储优先入库**（本地目录 / 阿里云 OSS），Docling / MinerU 解析并内置本地 `pypdf` 兜底；检索链路为 **Pre-Filter 权限过滤 → BM25 + 向量 + 图片多路召回 → RRF 融合 → 可选 Cross-Encoder 重排 → 父子上下文扩展**，支持引用溯源与无答案拒答（`NOT_FOUND`）。 |
| **多模态长文与工作台** | 研究、规划、写作、追问、审校、组装分工协作；支持长文、代码块、Mermaid 图表、AI 配图、实时进度与多格式导出。`/dashboard` 统一管理生成任务与定时任务，`/workflows` 提供「检索 → 草稿 → 人工审核」企业审核编排台：企业审核流按模板执行——知识问答 / 方案提案 / 文档审查各有独立的生成提示词、步骤链与必需章节，方案提案与文档审查带质量检查，返工意见与上一轮质量问题会带回下一轮生成；`/knowledge-base/evaluations` 集成知识库问答与评测报告。 |
| **飞书 SSO 与组织隔离** | 接入飞书 OAuth2 与通用企业 OIDC 登录，支持飞书部门树 → 团队工作空间同步、本地目录与飞书连接器增量同步（校验和 / 版本 / Webhook 刷新）；每次检索、审批与任务访问实时复核当前成员权限，避免调岗/离职后越权。 |
| **受控发布与安全闭环** | 面向第三方平台发布提供账号目录物理隔离、显式人工确认与远端回执对账，超时不盲目重试，防止重复发文；内置模型网关 / `ModelGuard` 审计开关与 Langfuse 链路追踪。 |
| **高并发与运维可观测** | 基于 **MySQL 8.0 + Redis Streams + 独立 Worker** 解耦（本地开发保留 SQLite 降级）；提供白名单与分桶灰度切流、健康/就绪探针、RAG Debug、索引状态、审计日志与任务诊断接口。 |

## 架构概览

```mermaid
flowchart LR
  FE["Vue 3 前端<br/>工作台 / 任务中心 / 知识库"] -->|"HTTP / SSE"| API["Flask API (Python)<br/>业务数据面 · ACL · RAG · 审计"]
  API -->|"启动 / Signal / 查询"| WTS["workflow-ts (TypeScript)<br/>控制面服务 :8787"]
  WTS --> TMP["Temporal Server :7233<br/>UI :8088"]
  TMP --> WKR["workflow-worker-ts<br/>Durable Workflows & Activities"]
  WKR -->|"内部 HTTP (先落库后报完成)"| API

  API --> MYSQL["MySQL 8.0 (knowflow)<br/>本地开发可选 SQLite"]
  API --> REDIS["Redis 7 (Streams / 限流)"]
  API --> OBJ["对象存储<br/>本地目录 / OSS"]
  API --> IDX["Chroma + Elasticsearch<br/>向量 / BM25 / 图片索引"]
  REDIS --> PYW["Python Workers<br/>队列任务 / 工作流"]
  TMP --> TPG["temporal-postgres<br/>仅存 Temporal 事件历史"]
```

### Hybrid RAG 检索流水线

```text
文档上传 / 连接器同步 (本地目录 / 飞书)
  → KB 对象存储 (按租户 / 归属人 / 文档作用域存储并携带 ACL 元数据)
  → 解析与归一化 (Docling / MinerU / 本地 pypdf 兜底)
  → 结构化父子分块 + 摘要 + 文档/图片向量
  → Pre-Filter 权限过滤 (租户 / 用户 / 角色 / 组 / 继承关系)
  → BM25 + 向量 + 图片多路召回 → RRF 融合 → 可选 Cross-Encoder 重排
  → 父子上下文扩展 → 带引用回答 或 NOT_FOUND
  → 审计日志与离线评测报告
```

> 嵌入模型支持 OpenAI 兼容接口、本地 Sentence-Transformers，以及用于离线可复现评测的确定性 `local-hash` 提供商。

## 技术栈

- **控制面 / 工作流**：TypeScript 5.6、Temporal (`@temporalio/*` 1.14)、LangGraph（兼容引擎）
- **后端 / 数据面**：Python 3.10+、Flask、Gunicorn、Jinja2、Server-Sent Events
- **前端**：Vue 3、Vite、TypeScript、Pinia、Tailwind CSS、TipTap、Mermaid、KaTeX、Vitest
- **存储与检索**：MySQL 8.0（本地开发保留 SQLite 降级）、Redis 7（Streams）、Chroma、Elasticsearch、PostgreSQL（仅用于 Docker 内 Temporal 服务端）
- **AI 与可观测**：OpenAI 兼容模型接口、智谱搜索、图像生成服务、Langfuse、ModelGuard

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
cp backend/.env.example backend/.env
docker compose -f docker/docker-compose.yml up -d
```

Compose 默认编排：`mysql`、`redis`、`chroma`、`elasticsearch`、`backend`、`worker`、`workflow-worker`、`frontend`、`nginx`，以及本地自建的持久化工作流栈 `temporal-postgres`、`temporal`、`temporal-ui`、`workflow-ts`、`workflow-worker-ts`。

默认不配置 `DB_BACKEND` / `QUEUE_BACKEND` 时走 **MySQL + Redis + Worker**；如需本地轻量回退，可在 `backend/.env` 中设置 `DB_BACKEND=sqlite`、`QUEUE_BACKEND=local`。

| 服务 | 默认地址 |
| :--- | :--- |
| 前端工作台 | `http://localhost:3000` |
| Flask API | `http://localhost:5000` |
| `workflow-ts` 控制面 | `http://localhost:8787` |
| Temporal Web UI | `http://localhost:8088` |

### 方式二：本地开发

```bash
# 1. 克隆仓库
git clone https://github.com/fuan1320770-star/KnowFlow.git
cd KnowFlow

# 2. 安装 Python 与前端依赖
python -m venv .venv
pip install -r requirements-dev.txt
npm run install:frontend

# 3. 如需启用 TypeScript + Temporal 工作流
cd workflow-ts && npm install && cd ..

# 4. 配置环境变量
cp backend/.env.example backend/.env

# 5. 启动后端 (默认 :5001)
cd backend && python app.py

# 6. 新终端启动前端 (默认 :5173)
cd frontend && npm run dev
```

> Windows PowerShell 下可使用 `npm.cmd` 和 `.\.venv\Scripts\python.exe backend/app.py` 启动，后端默认地址为 `http://127.0.0.1:5001`。

### 5 分钟体验企业知识库

```powershell
.\.venv\Scripts\python.exe backend/demo_data/generate_demo_assets.py
```

1. 在知识库控制台上传 Markdown / TXT / PDF / Word / PPT，原始文件先写入对象存储（可通过 `GET /api/knowledge-base/storage/status` 查看后端），再回读解析至 `ready`。
2. 在目录树打开文档，查看 **AI 概览**、结论出处与相似度、正文/分块、在线编辑（生成新版本并重索引）、版本历史、下载、移动分类或删除；失败的 PDF 可点击「重新解析」或调用 `POST /api/knowledge-base/documents/<id>/reparse`。
3. 运行本地目录连接器同步，修改源文件验证基于校验和的增量刷新。
4. 切换不同租户 / 用户 / 角色 / 组请求头，在评测页（`/knowledge-base/evaluations`）内的问答面板验证 ACL 权限过滤、引用溯源与 `NOT_FOUND` 拒答。
5. 打开 **RAG Debug**（`/knowledge-base/debug`）与 **RAG Eval**（`/knowledge-base/evaluations`）查看检索链路与失败用例。

## 环境变量

完整列表见 [backend/.env.example](./backend/.env.example)，常用项如下：

| 分类 | 变量 | 说明 |
| :--- | :--- | :--- |
| **模型与搜索** | `OPENAI_API_KEY` / `OPENAI_API_BASE` / `TEXT_MODEL` | OpenAI 兼容模型接口与默认文本模型 |
| | `ZAI_SEARCH_API_KEY` / `NANO_BANANA_API_KEY` | 智谱搜索与图像生成服务密钥 |
| | `TRACE_ENABLED` | 是否启用 Langfuse 链路追踪 |
| **存储与并发** | `DB_BACKEND` / `DATABASE_URL` | 存储后端：`sqlite` / `mysql` 及连接串 |
| | `QUEUE_BACKEND` / `REDIS_URL` | 队列后端：`local` / `redis`（Redis Streams + Worker） |
| | `API_WORKERS` / `API_THREADS` / `RATE_LIMIT_BACKEND` | Gunicorn 并发参数（SSE 占线程）与限流后端 |
| **知识库与解析** | `KB_STORAGE_BACKEND` / `KB_OBJECT_STORAGE_DIR` | 对象存储后端：`auto`（默认）/ `local` / `oss` |
| | `KB_OSS_PREFIX` / `KB_DEFAULT_VISIBILITY` | OSS key 前缀及默认可见性（`private` / `tenant` / `restricted`） |
| | `MINERU_TOKEN` / `MINERU_API_BASE` / `PDF_MAX_PAGES` | 可选 MinerU PDF 解析；未配置时自动降级本地 `pypdf` 文本提取 |
| **工作流与安全** | `ENTERPRISE_WORKFLOW_ENGINE` | 企业审核流引擎：`python`（默认）/ `temporal` |
| | `USER_AUTH_REQUIRED` / `USER_ADMIN_IDS` | 多用户身份与管理员配置（默认兼容 `X-User-Id`） |
| | `MEMORY_ENABLED` / `ARCHIVE_ENABLED` / `MODELGUARD_ENABLED` | 长期记忆、会话冷热归档与 ModelGuard 审计开关（默认关闭） |

## 项目结构

```text
knowflow/
├── backend/
│   ├── app.py                         # Flask 应用入口
│   ├── worker.py                      # 独立任务 Worker 入口
│   ├── routes/                        # API 路由（博客、知识库、工作流、工作空间、飞书、运维、发布…）
│   ├── services/
│   │   ├── blog_generator/            # 多 Agent 博客生成核心（agents / orchestrator / tools）
│   │   ├── workflow_engine/           # 工作流引擎适配与状态投影
│   │   ├── db/ task_queue/ auth/      # SQLite/MySQL 适配、Redis Streams 队列、SSO 与权限
│   │   ├── memory/ archive/           # 长期记忆（Outbox + 混合召回）与会话冷热归档
│   │   ├── kb_object_storage.py       # 知识库对象存储抽象（本地目录 / OSS）
│   │   ├── document_ingest_service.py # 对象存储优先入库与解析流水线
│   │   ├── kb_overview_service.py     # AI 概览与结论出处引用
│   │   └── publishers/ notifications/ # 受控发布平台适配与通知 Outbox
│   ├── migrations/mysql/              # MySQL 初始化迁移脚本
│   ├── eval/                          # 离线 Gold Query 检索评测与消融脚本
│   ├── tests/                         # 后端单元测试与集成测试
│   └── vibe_reviewer/                 # 教程质量评估模块
├── workflow-ts/                       # TypeScript + Temporal 持久化工作流控制面
│   ├── src/workflows/                 # 博客生成、企业审核、Stagehand 发布隔离与规则
│   ├── src/agents/ adapters/          # TS Agent、工具契约与 Python 内部接口适配
│   ├── src/server.ts worker.ts        # 控制面 HTTP 服务与 Temporal Worker 入口
│   └── test/                          # Vitest 工作流与契约测试
├── frontend/                          # Vue 3 + Vite + TypeScript Web 工作台与测试
├── docker/                            # Docker Compose 与部署配置
├── docs/                              # 设计、部署、对象存储、工作流台与阶段验收文档
└── tests/                             # 端到端与跨模块测试
```

## 离线评测

仓库内置确定性 Gold Query 检索评测集，覆盖 **15 篇文档 / 197 个分块 / 120 条查询**（115 条正例 + 5 条无答案用例），涵盖文本、代码、表格、图片、父子上下文、文档召回、写作主题与拒答场景：

```powershell
# 运行 Gold Query 评测
.\.venv\Scripts\python.exe backend/eval/run_gold_retrieval_eval.py

# 运行消融实验（Vector / BM25 / RRF / Rerank / Parent-Child / Multimodal）
.\.venv\Scripts\python.exe backend/eval/run_ablation_report.py --top-k 10 --output-dir backend/eval/reports
```

仓库当前基线评测结果：

| 指标 | 结果 |
| :--- | ---: |
| Document Hit@5 | `0.6174` |
| Chunk Hit@5 | `0.5913` |
| MRR | `0.5230` |
| No-answer accuracy | `1.0000` |

> 上述指标来自仓库内置的可复现离线评测语料，不代表生产规模语料表现。

## 测试与健康检查

```bash
# 后端
pytest

# 前端
npm run test:frontend

# TypeScript 工作流
cd workflow-ts && npm test
```

```text
GET /health
GET /ready
GET /api/knowledge-base/indices/status
```

## 文档索引

- [高并发部署指南（MySQL + Redis + Worker）](./docs/high-concurrency-deploy.md)
- [知识库对象存储、文档浏览与 PDF 解析说明](./docs/knowledge-base-object-storage.md)
- [知识库可答性门禁、二次检索与忠实度评测说明](./docs/knowledge-base-answerability-gate.md)
- [工作流编排台说明](./docs/workflow-workbench.md)
- [飞书部署指南](./docs/feishu-deploy.md)
- [TypeScript + Temporal 持久化工作流迁移方案](./docs/plans/2026-12-23-durable-workflow-stagehand-plan.md)
- [MySQL/Redis 高并发改造方案](./docs/plans/2026-12-23-mysql-redis-concurrency.md)
- [阶段验收报告（Phase 2 / 3 / 4）](./docs/plans/2026-12-24-phase4-acceptance-report.md)
- [V2 Demo Playbook](./docs/v2-demo-playbook.md) · [评测说明](./backend/eval/README.md) · [测试指南](./TESTING.md) · [更新日志](./CHANGELOG.md)

## License

[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)
