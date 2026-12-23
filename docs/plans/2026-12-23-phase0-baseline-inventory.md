# 阶段 0 基线报告：TypeScript + Temporal 迁移接入点盘点

> 对应方案：`docs/plans/2026-12-23-durable-workflow-stagehand-plan.md` §7 阶段 0 / §8.3 阶段 0 / §10 阶段 0。
> 目的：冻结试点接入点、内部 API 与事件契约、状态转换表、配置与兼容矩阵，作为阶段 1 实现的输入。

## 1. 版本基线

| 项 | 记录 |
| --- | --- |
| 仓库 | `https://github.com/fuan1320770-star/vibe-blog.git` |
| 统一主干 | `master`（`fuan/main` 已合入，合并提交 `273b2a4`；上一提交 `7c68a18` 方案定稿） |
| 合并基线（fuan/main） | `ae56a4a`（Phase D 部署/压测/CI），Phase A–H 合并前置提交 `d23541c` |
| 现网状态 | 无线上运行实例（方案 §10.3 已拍板），本报告为隔离分支基线 |
| 生产主库 | MySQL 8.0（本地开发保留 SQLite 降级），Temporal 独立使用 `temporal-postgres` |
| CI | `test-backend` / `test-frontend` / `build-frontend` 已补监 `master` |

## 2. 现有入口与接口清单（盘点范围）

### 2.1 任务创建与入队

| 入口 | 说明 | 迁移归属 |
| --- | --- | --- |
| `POST /api/blog/generate` | 博客生成主入口；`QUEUE_BACKEND=redis` 时经 `task_dispatcher.submit_task` 写 `task_queue` + XADD | Python 保留入口；新任务按引擎路由到 Temporal |
| `POST /api/blog/generate/mini` | mini 快速模式（自动确认大纲） | 同上 |
| `POST /api/blog/generate/sync` | 同步生成（本地/测试路径） | 保留 Python |
| `POST /api/generate` | 书生成入口 | 保留 Python |
| `POST /api/chat/session/<id>/generate` | 对话式写作生成 | 首期保留 Python |
| `POST /api/xhs/*` | 小红书生成 | 首期保留 Python |
| `POST /api/workflows/runs` | 企业审核流 | 阶段 4 独立扩展 |
| `POST /api/tasks/<task_id>/resume`、`POST /api/tasks/<task_id>/confirm-outline` | 大纲确认（`accept` / `edit`） | Python 按任务映射转发到 Temporal Signal（审批轮次 + 请求 ID 去重） |
| `POST /api/tasks/<task_id>/cancel` | 取消 | Python 请求 Temporal Cancel + 等待确认 |
| `GET /api/tasks/<task_id>` | 任务状态查询 | Python 读权威状态；Temporal 任务按映射查询 |
| `GET /api/tasks/<task_id>/stream`（SSE） | 进度流 + `Last-Event-ID` / `last_id` 续传 | Python SSE 投影（Redis Stream `vb:stream:<task_id>`） |
| `GET /api/tasks/<task_id>/tool-calls` | 工具调用审计 | Python 保留 |

### 2.2 鉴权 / 配额 / 产物

| 能力 | 位置 | 说明 |
| --- | --- | --- |
| 用户身份 | `services/auth/context.py` | Bearer HMAC token / `X-User-Id` / `user_id` 参数；`USER_AUTH_REQUIRED` 默认 false |
| 配额 | `services/auth/quotas.py` | `user_quotas` 表 + Redis/MySQL 计数，`ACTIVE_TASK_STATUSES=(queued,assigned,running,interrupted)` |
| 签名输出 | `services/auth/signatures.py` | `OUTPUTS_SIGNED_URL=true` 时 `/outputs/...?exp=&sig=&u=` |
| 任务权威表 | `services/task_queue/db.py` + `schema.sql` | `task_queue` / `scheduled_tasks` / `execution_history` / `cron_jobs` |
| Redis 队列/事件 | `services/queue_redis.py` | `vb:queue:{high\|normal\|low}`、消费组 `vb-workers`、`vb:stream:<task_id>`、`vb:cancel:<id>`、`vb:resume:<worker>` |
| 工具调用审计 | `tool_calls` 表（`services/db/schema.py`），`services/blog_generator/tools/invoke.py` | 唯一键 `(task_id, step, tool, args_hash)` 幂等 |

### 2.3 RAG / 业务存储（Python 保留）

| 模块 | 职责 |
| --- | --- |
| `services/document_hybrid_retrieval_service.py`、`document_vector_store_service.py`、`elasticsearch_retrieval_service.py` | 重排、向量/关键词混合召回 |
| `services/knowledge_service.py`、`retrieval_pipeline_service.py` | 权限过滤后的知识合并与引用 |
| `services/database_service.py` | 文档/知识块/历史/书籍等 13 表（SQLite/MySQL 同一路径） |
| `services/notifications/outbox.py`（`notification_outbox`） | 通知 Outbox |
| `services/memory/*`（`memory_facts` 等） | 长期记忆 |
| `services/archive/*` | 会话热/温/冷归档 |

## 3. 生成主链路节点盘点（TS 迁移目标 vs 保留 Python）

`services/blog_generator/generator.py` 当前 LangGraph 节点：

| 节点 | Agent | 依赖 | TS 迁移阶段 |
| --- | --- | --- | --- |
| `researcher` | `ResearcherAgent` | 搜索工具（zhipu/serper/sogou/arxiv/scholar）、抓取 | 阶段 2 |
| `planner` | `PlannerAgent` | LLM；交互式 `interrupt(confirm_outline)` | 阶段 1（试点） |
| `writer` | `WriterAgent` | LLM + 章节并行 | 阶段 1（试点核心：`write_section`） |
| `check_knowledge` / `refine_search` / `enhance_with_knowledge` | — | RAG 检索（Python 保留） | 阶段 1 通过 `rag_retrieve` 版本化接口调用 |
| `questioner` / `deepen_content` | `QuestionerAgent` | LLM | 阶段 2 |
| `coder_and_artist` | `CoderAgent` / `ArtistAgent` | LLM + 图片生成 | 阶段 2 |
| `cross_section_dedup` / `consistency_check` | — | LLM | 阶段 2 |
| `section_evaluate` / `section_improve` / `reviewer` / `revision` | `ReviewerAgent` | LLM | 阶段 2 |
| `factcheck` / `text_cleanup` / `humanizer` | `FactCheckAgent` / `HumanizerAgent` | LLM | 阶段 2 |
| `wait_for_images` / `assembler` / `summary_generator` | `AssemblerAgent` / `SummaryGeneratorAgent` | 组装、摘要 | 阶段 2 |

工具清单（`tool_config.yaml`）：`zhipu_search`、`serper_search`、`sogou_search`、`arxiv_search`、`scholar_search`（group=search）；`jina_reader`、`httpx_scraper`（group=crawl）；`knowledge` 组。工具策略 `tool_policies`：`search` 为 required（`researcher` 节点必须至少成功一次），`crawl` 为 optional。

模型调用入口：`services/llm_service.py`、`services/blog_generator/llm_proxy.py`、`integrations/modelguard/`（阶段 F 插件，`MODELGUARD_ENABLED` 默认 false）。

## 4. 状态转换表（冻结）

任务状态 `QueueStatus`：`queued` → `assigned` → `running` →（`interrupted`）→ `completed` | `failed` | `cancelled`。

| 当前状态 | 触发 | 目标状态 | 约束 |
| --- | --- | --- | --- |
| queued | Worker 认领（`claim_task`） | assigned/running | 乐观锁 + 租约 `lease_expires_at` |
| queued/assigned/interrupted | 取消请求（排队期） | cancelled | `vb:cancel:<id>` 标记，终态唯一 |
| running | 大纲待确认（interrupt） | interrupted | 释放执行槽；`interrupt_worker`/`interrupt_expires_at` 记录归属 |
| interrupted | 审批 `accept`/`edit` | running | 同一审批轮次只生效一次（`round` + `request_id` 去重） |
| running | 执行完成 | completed | 终态回写与配额结算同事务边界 |
| running | 执行异常且重试耗尽 | failed | `attempts > max_attempts` |
| running | 取消请求 | cancelled | 请求 Temporal Cancel 并等待确认后再写终态 |
| completed/failed/cancelled | 任何操作 | — | 终态不可变（幂等：重复终态写入按业务结果登记） |

企业审核流（`enterprise_workflow_runs`）：`queued` → `running` → `pending_review` →（`approve` → `completed` / `reject` → `rejected` / `revise` → `running`）；非终态可 `cancel` → `cancelled`。

## 5. 内部 API 与事件契约（v1，冻结首批）

### 5.1 TS 内部控制接口（`workflow-ts`，服务间 HMAC 鉴权）

| 接口 | 请求要点 | 响应 |
| --- | --- | --- |
| `POST /internal/workflows/blog` | `task_id`、`workflow_id`（稳定）、`tenant_id`、`workspace_id`、`user_id`、`explicit_params`、`silent_input`、`config_version` | `202 {workflow_id, run_id}`；幂等键 `task_id` |
| `POST /internal/workflows/<workflow_id>/signal/approval` | `round`、`request_id`、`action`（accept/edit）、`outline`、`actor` | `202`；重复 `(round, request_id)` 去重 |
| `POST /internal/workflows/<workflow_id>/cancel` | `request_id` | `202`；等待 Temporal 取消确认后回写 |
| `GET /internal/workflows/<workflow_id>` | — | `{status, current_step, pending_approval_round, result_ref}` |
| `GET /internal/tools` | — | 工具注册表（名称、版本、Schema、权限、超时、重试、幂等策略） |

### 5.2 进度事件（应用事件，供 Python 投影 → Redis SSE）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `task_id` | string | 任务 ID |
| `event_id` | string | 稳定事件 ID（幂等键：`task_id + logical_step + attempt + seq`） |
| `type` | string | `progress` / `outline_ready` / `section_done` / `complete` / `error` / `cancelled` / `heartbeat` |
| `seq` | int | 按任务单调递增顺序号（Python 按 `event_id` 去重、按 `seq` 拒绝倒退） |
| `data` | object | 事件负载；终态事件含 `status`、`result_ref` |
| `ts` | string | ISO8601 |

### 5.3 错误契约

| 场景 | HTTP / 事件 | 约定 |
| --- | --- | --- |
| 未认证 | 401 | `{success:false, error}` |
| 跨租户/越权 | 403 | 归属校验失败不泄露资源存在性 |
| 任务不存在 | 404 | — |
| 重复审批 / 冲突终态 | 409 或 200 幂等 | 以当前待审批版本为准；唯一业务终态 |
| 上游不可用 | 503 | 携带 `Retry-After` |
| 重试约定 | — | 调用方与被调用方一致：`TOOL_RETRY_ATTEMPTS=3`、指数退避 `TOOL_RETRY_BASE_SECONDS=1`、`Idempotency-Key` / `X-Request-Id` 贯穿 |

### 5.4 服务间鉴权（新增环境变量，阶段 1 启用）

| 变量 | 说明 |
| --- | --- |
| `WORKFLOW_TS_URL` | TS 服务地址（默认 `http://workflow-ts:8787`） |
| `WORKFLOW_TS_HMAC_SECRET` | Python ↔ TS 内部请求 HMAC 密钥 |
| `WORKFLOW_ENGINE` | 新任务默认引擎：`python`（默认，回滚安全）\| `temporal` |
| `TEMPORAL_ADDRESS` / `TEMPORAL_NAMESPACE` / `TEMPORAL_TASK_QUEUE` | Temporal 连接与隔离环境资源 |
| `TEMPORAL_ALLOW_COMPAT_ACTIVITIES` | 是否允许兼容 Activity 调用未迁移的 Python 步骤（默认 `true`） |

## 6. 静默输入契约（§8.2）

- **业务参数**（显式） > **结构化静默业务输入** > **从用户文本/允许抽取的静默文本中提取** > **契约默认值**。
- **系统字段由服务端解析**：`user_id`、`tenant_id`、`task_id`、`workspace_id`、权限均由 Python 从认证会话与任务映射确定；模型参数、用户正文里的身份字段不得参与授权。
- 资源标识（如“上次使用的知识库”）由服务端按任务归属查询并校验可访问性后返回；缺必填或多匹配 → `awaiting_input` 待补充。
- 已采用的参数值、来源（`source: explicit|silent|extracted|default`）和 `config_version` 持久化；重试复用解析结果，业务数据访问按当前权限复核。

## 7. 兼容矩阵

| 维度 | 旧版本（当前主干） | 阶段 1 新版本 | 兼容策略 |
| --- | --- | --- | --- |
| 任务入口 | `/api/blog/generate` → Redis → Worker → LangGraph | 同入口 → `task_queue.engine` 分派 → Temporal | 新字段 `engine` 默认 `python`；回滚切回默认路由，已启动 Temporal 任务继续收尾 |
| 事件/SSE | 本地 `queue.Queue` 或 `vb:stream:<task_id>`（`id/event/data`） | 投影事件 → 同一 Redis Stream 格式 | 事件字段只增不改；前端 `Last-Event-ID`/`last_id` 续传不变 |
| 审批恢复 | `POST /api/tasks/<id>/resume` / `confirm-outline` → `interrupt_worker` 转发 | 同入口，按任务映射转发 Temporal Signal | 旧任务（无映射）走原通道；`round + request_id` 去重 |
| 取消 | `POST /api/tasks/<id>/cancel` → `vb:cancel:<id>` | 同入口 → Temporal Cancel + 等待确认 | 排队期取消立即；运行期以 Temporal 确认为准 |
| 存储 | SQLite（本地）/ MySQL 8（生产） | 同一存储层，新增 `task_engine` 映射与 `pending_events` 表 | 先扩结构、回填、核对；MySQL 8.0 方言兼容已修复 |
| 企业工作流 | Postgres 存储（`psycopg`） | 统一 SQL 存储层（默认 SQLite / `DB_BACKEND=mysql` 走 MySQL） | 已移除独立 PostgreSQL 依赖 |
| 前端 | 现有路由/组件 | 阶段 3 增量提供空间查询与路由 | 旧入口保持可用 |
| Temporal Namespace | 无 | 隔离环境独立 Namespace/任务队列/测试数据 | 生产灰度多空间共用一个 Namespace，应用校验归属 |

## 8. 现有测试覆盖与基线口径

| 范围 | 命令 | 当前结果 |
| --- | --- | --- |
| 部署配置 / 方言 / 数据库服务 / 配额 / 任务队列 | `pytest --no-cov tests/test_deploy_config.py tests/unit/test_db_dialect.py tests/unit/test_database_service.py tests/test_knowledge_base_v1.py tests/test_user_quota.py tests/test_task_queue` | 阶段 0 修复后重跑记录见提交说明；b 既有失败为环境依赖缺失（`langgraph`/`docx`/`pptx`）与任务队列管线既有断言 |
| 后端全量 | `pytest -m "not llm"` | CI 运行（本机最小依赖环境未完整安装 LLM/文档解析依赖） |
| 前端 | `npm --prefix frontend test -- --run` | CI 运行 |

**基线口径（待实测冻结）**：延迟 P95、完成率、单篇成本、RPO/RTO 与回退阈值在完成 `ae56a4a` 合并与首轮隔离环境基线跑通后按实测数据冻结（§10.3 待定项）。质量回归样本复用仓库现有 15 篇评测文档与 120 条 Gold Query（`backend/eval/`）。

## 9. 阶段 0 已完成的代码改动

1. `master` 合入 `fuan/main`（`273b2a4`），冲突解决：`README.md`、`docker/docker-compose.yml`（保留 MySQL 8 + Redis 7 + Worker，并重新挂回 Chroma/Elasticsearch 供知识库检索）。
2. CI（`test-backend.yml`、`test-frontend.yml`、`build-frontend.yml`）补充监听 `master`。
3. MySQL 8.0 方言兼容修复：
   - `services/db/dialect.py`：`ON CONFLICT ... DO UPDATE ... excluded.x` 改写为 `INSERT ... AS _new ON DUPLICATE KEY UPDATE x=_new.x`；表级 `UNIQUE(...)` 约束列纳入索引列降级收集（避免 LONGTEXT 建唯一索引）；新增 `mysql_column_decl()`。
   - `services/database_service.py`：迁移路径移除 `PRAGMA table_info` 与裸 `CREATE INDEX IF NOT EXISTS`，统一走方言层 `ensure_column` / `ensure_index`。
   - `services/chat/writing_session.py`：DDL 经 `apply_ddl` 执行；补列经 `mysql_column_decl`。
   - `routes/feishu_routes.py`：两处直连 `sqlite3` 改为 `connection_scope()`。
   - `services/published_article_service.py`：直连 `sqlite3` 改为统一连接层。
   - `vibe_reviewer/models/reviewer_models.py`：迁移补列走 `ensure_column`。
4. 移除独立 PostgreSQL：`services/enterprise_workflow.py` 用 `SqlWorkflowStore`（统一连接层）替换 `PostgresWorkflowStore`；`requirements.txt` 移除 `psycopg[binary]`。
5. `docker/docker-compose.yml` 新增 `temporal-postgres` / `temporal` / `temporal-ui` 本地自建服务与 `temporal-postgres-data` 卷。
