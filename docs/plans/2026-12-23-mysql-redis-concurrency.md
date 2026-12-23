# vibe-blog 高并发改造方案：MySQL + Redis + 独立 Worker

> 状态：已确认，已实施（阶段 A、B、C、G、H、E、F、D 全部完成）
> 日期：2026-12-23
> 目标：在不改变前端接口契约、不重写 Agent/工作流的前提下，把「单进程 + 内存队列 + SQLite」的架构升级为「多进程 API + Redis 任务队列 + MySQL 持久化 + 独立 Worker」，并保留 SQLite/内存模式作为本地开发与测试的默认回退。

---

## 1. 现状与瓶颈

### 1.1 已确认的事实（代码级）

| # | 瓶颈 | 证据 |
| --- | --- | --- |
| 1 | **只能单进程部署** | `backend/Dockerfile` 固定 `gunicorn --workers 1 --threads 4`，注释写明原因：任务状态在进程内存里（`TaskManager` 单例的 `tasks`/`queues`）。多进程时 SSE 订阅请求落到进程 B，而事件在进程 A 的 `queue.Queue` 里，直接丢事件。 |
| 2 | **队列引擎实际未启用** | `services/task_queue/manager.py` 有 `asyncio.PriorityQueue` + Worker 循环，但 `start_worker()` 只在测试里被调用。生产路径是 `BlogService.generate_async()` 每请求起一个 `threading.Thread`，**无并发上限、无排队、无背压**；重启时 `_recover_queued_tasks` 把 running/queued 一律标成 FAILED（不可恢复）。 |
| 3 | **数据层全是 SQLite** | ① `services/database_service.py`：13 张表，裸 `sqlite3` + `?` 占位符 + `PRAGMA table_info` 迁移；② `services/task_queue/db.py`：aiosqlite + `INSERT OR REPLACE`；③ `services/chat/writing_session.py`：单连接 `check_same_thread=False`；④ `vibe_reviewer`：`AUTOINCREMENT`、视图。SQLite 单写者模型，并发下 `database is locked`，且无法多实例共享。 |
| 4 | **每个 HTTP 请求 `asyncio.run()`** | `routes/queue_routes.py`、`routes/scheduler_routes.py`、`routes/blog_routes.py::_record_task_to_queue`、`services/blog_generator/queue_bridge.py` 都在同步上下文临时新建/销毁事件循环；与常驻 Worker 的事件循环模型冲突，且高频请求下有开销。 |
| 5 | **限流器是进程内的** | `utils/rate_limiter.py` 单例 + `threading.Lock` + `time.monotonic`。N 个 API 进程 = N 倍上游 RPM，容易触发模型/搜索 API 的 429。 |
| 6 | **交互式大纲确认绑定进程** | `BlogService._interrupted_tasks`（内存 dict）+ LangGraph `MemorySaver` checkpointer。`POST /api/tasks/<id>/resume` 必须打到「持有该中断任务的那个进程」。 |

### 1.2 目标形态

```mermaid
flowchart LR
    C[前端 Vue / 飞书 / 定时任务] --> N[Nginx]
    N --> A1[API 进程 1]
    N --> A2[API 进程 N]
    A1 --> R[(Redis)]
    A2 --> R
    A1 --> M[(MySQL)]
    A2 --> M
    R --> W1[Worker 1]
    R --> W2[Worker N]
    W1 --> M
    W2 --> M
    W1 --> L[LLM / 搜索 / 图片服务]
    W2 --> L
    A1 -. SSE 转发 .-> R
```

| 组件 | 职责 | 扩容方式 |
| --- | --- | --- |
| API 进程 | 鉴权、参数校验、入队、查询、SSE 转发；**不持有业务任务状态** | 水平加 `gunicorn` worker 数 |
| Redis | 任务队列（Streams + 消费组）、SSE 事件流（按 task_id 的 Stream）、分布式限流计数、Cron 选主租约 | 单实例够用，后续可哨兵/集群 |
| MySQL | 任务表、执行历史、文档/知识块/历史记录/书籍、写作会话、reviewer 数据 | 单主 + 读写分离可选 |
| Worker 进程 | 从 Redis 认领任务，执行 LangGraph 生成，写事件流与任务状态；**并发上限由进程内线程池控制** | 水平加 Worker 进程数（`WORKER_CONCURRENCY` 控制单进程并发） |

---

## 2. 设计要点

### 2.1 存储适配层（SQLite ↔ MySQL，默认 SQLite）

不引入 ORM，保留现有 SQL 字符串，只在驱动层做**方言适配**，把影响面压到一个新模块：

- 新增 `backend/services/db/dialect.py`：把 `?` 占位符转换为 `%s`（MySQL），提供 `insert_or_replace(table, columns)` 的两种生成（SQLite `INSERT OR REPLACE` / MySQL `INSERT ... ON DUPLICATE KEY UPDATE`），`table_columns(conn, table)`（SQLite `PRAGMA table_info` / MySQL `information_schema.columns`），以及 `AUTOINCREMENT` → `AUTO_INCREMENT`、`INSERT OR IGNORE` → `INSERT IGNORE` 等 DDL 文本转换。
- 新增 `backend/services/db/connection.py`：统一 `connect()` / `get_connection()` 上下文管理器。SQLite 走 `sqlite3`（保留 `Row` 行对象语义）；MySQL 走 `pymysql`（`cursorclass=DictCursor`，返回 dict 与 `dict(row)` 兼容），连接池用 `DBUtils.PooledDB` 或轻量自建池。
- 改造点：`database_service.py`（13 表 + 迁移）、`task_queue/db.py`（aiosqlite 部分改同步封装在线程池执行，或直接用 pymysql 异步包装）、`chat/writing_session.py`、`vibe_reviewer/models/reviewer_models.py`、`scripts/reembed_document_chunks.py`、`eval/import_eval_corpus.py`。
- 选择依据只有环境变量：`DB_BACKEND=sqlite|mysql`、`DATABASE_URL=mysql+pymysql://...`。**未配置时一律 SQLite**，测试与本地开发零变化。
- MySQL DDL 单独维护：`backend/migrations/mysql/001_init.sql`（由 SQLite schema 转换生成并人工校对），附带一次性数据迁移脚本 `backend/scripts/migrate_sqlite_to_mysql.py`（逐表 `SELECT` → 分批 `INSERT`，幂等 upsert）。

#### 阶段 A 实现落点（已完成）

- `backend/services/db/dialect.py`：`SqlDialect`（SQLite 原样）/ `MysqlDialect`（`?`→`%s`，有参数时字面 `%`→`%%`；`INSERT OR REPLACE`→`ON DUPLICATE KEY UPDATE`、`INSERT OR IGNORE`→`INSERT IGNORE`；DDL 翻译：`AUTOINCREMENT`→`AUTO_INCREMENT`、`INTEGER/BOOLEAN/REAL`、`TEXT` 按主键/唯一/FK/被索引/带字面默认降级 `VARCHAR`，其余 `LONGTEXT`，`CREATE INDEX IF NOT EXISTS` 去 `IF NOT EXISTS`、`CREATE VIEW IF NOT EXISTS`→`CREATE OR REPLACE VIEW`、视图布尔字面量 `FALSE/TRUE`→`0/1`）；`apply_ddl`（SQLite `executescript` / MySQL 逐条 + 索引存在性守护）、`ensure_column` / `ensure_index`（幂等补列/补索引）。
- `backend/services/db/connection.py`：`SqliteConnection`（WAL + `busy_timeout`）/ `MysqlConnection`（`pymysql` + `DBUtils.PooledDB`，按 DSN 缓存池）；行对象 `DictRow` 同时兼容 `row["col"]` 与 `row[0]`；值归一化（ISO 时间/`datetime` 参数 → MySQL `DATETIME`，`Decimal`→`int/float`，MySQL `datetime`→ISO 字符串，使上层按 SQLite 文本时间写的代码无差异）；`ping()`、`resolve_db_config()`、`is_mysql_backend()`。`DB_POOL_SIZE` 默认 10。
- `backend/services/db/schema.py`：基础设施表 SQL（`tool_calls`、`notification_outbox`、`user_memories`、`memory_facts`、`memory_vector_outbox`、`memory_extract_runs`、`archive_runs`）；`OWNERSHIP_COLUMNS`（业务表 `user_id`，阶段 H 生效前先建列）、`ARCHIVE_COLUMNS`（`history_records.archived_at/archive_uri/storage_tier`、`documents.vector_archived/last_retrieved_at`）、`TASK_QUEUE_EXTRA_COLUMNS`（阶段 B 用）；`build_mysql_init_ddl()` 生成 `migrations/mysql/001_init.sql`（单测校验文件与生成器一致）。
- 改造点：`database_service.py`（`PRAGMA table_info`→`_table_columns()`；`apply_ddl` 建表；启动时补基础设施表 + 归属/归档列；`status = "ready"` 改单引号）；`task_queue/db.py`（保留 async 接口，同步驱动调用经线程池执行；`date('now')`→方言 `today_condition()`）；`chat/writing_session.py`（单连接改 `SqliteConnection/MysqlConnection`，`PRAGMA`→`table_columns`）；`vibe_reviewer/models/reviewer_models.py`（`apply_ddl` 建表/视图、`AUTOINCREMENT` 在 MySQL 下翻译、连接按后端选择）。
- `backend/scripts/migrate_sqlite_to_mysql.py`：自动发现 `backend/data/*.db` 或 `--sqlite`，逐表分批 upsert，`--dry-run`、`--create-database`（`CREATE DATABASE IF NOT EXISTS`）；源库只读。
- 测试：`tests/unit/test_db_dialect.py`（46 项：占位符/转义/upsert 改写、DDL 翻译、fake driver 的 MySQL 连接包装、参数与行转换、DDL 文件一致性、迁移脚本 helpers；`TEST_MYSQL_URL` 设置时同一套 CRUD 在真实 MySQL 复跑）。
- 已知边界：MySQL 连接路径需真实 MySQL 实例才能端到端验证（本机当前无 MySQL，CI 以 service container + `TEST_MYSQL_URL` 跑）；SQLite 默认路径全部既有测试（unit/task_queue）通过。

#### 阶段 B 实现落点（已完成）

- **Redis 队列 / 事件流** `services/redis_client.py`（按 URL 缓存客户端，日志隐藏密码；`set_redis()` 供测试注入 fakeredis）、`services/queue_redis.py`：`RedisTaskQueue`（`vb:queue:{high|normal|low}`、消费组 `vb-workers`、`claim` 按优先级、`autoclaim` 崩溃接管、`ack`、取消标记 `vb:cancel:<id>`、任务锁 `vb:task:<id>:lock`、心跳 `vb:worker:<id>`、`publish_resume/read_resume`）、`RedisEventStream`（`vb:stream:<task_id>`，事件字段 `{id,ts,event,data}`，终态事件后 `EXPIRE` TTL、`replay` 续传）、`RedisCronLock`（`vb:cron:leader` NX PX 租约 + Lua 续期）、`RedisTokenBucket`（Lua 令牌桶，阶段 C 限流用）。
- **Worker** `services/task_queue/worker_runtime.py`（`WorkerRuntime`：认领循环 / XAUTOCLAIM 恢复循环 / 心跳续租循环 / resume 指令监听、线程池并发 = `WORKER_CONCURRENCY`、优雅停机、`run_once` 测试驱动；`default_executor` 按 `kind` 分发 blog/xhs/chat 并保证终态落库）、`backend/worker.py`（独立进程入口：`--concurrency/--worker-id/--once`、信号处理、内置 Outbox 分发器线程、`CronLeaderRunner` Cron 选主）。
- **权威状态与状态机**：`task_queue` 表补列 `kind/attempts/worker_id/lease_expires_at/heartbeat_at/cancel_requested_at/idempotency_key/session_id/error/interrupt_worker/interrupt_expires_at`（`schema.sql` + `TaskDB.init` 幂等迁移）；`QueueStatus` 增加 `assigned/interrupted`；`TaskDB` 新增乐观锁方法 `claim_task/renew_lease/update_progress_fields/finish_task/mark_interrupted/clear_interrupt/get_task_by_idempotency_key/get_tasks_by_statuses/save_task_if_status`；`BlogTask` 增加持久化字段与 `payload`。
- **API 入队**：`services/task_dispatcher.py::submit_task`（先写 `task_queue` 行再 `XADD`，`idempotency_key` 幂等）；`blog_routes`（generate/mini）、`xhs_routes`、`chat_routes` 在 `QUEUE_BACKEND=redis` 时改走入队；`/api/tasks/<id>/resume` 查 `interrupt_worker` 后 `XADD vb:resume:<worker>`（本地中断记 `__local__` 走本地恢复，租约过期 409）。
- **SSE 跨进程转发**：`routes/task_routes.py` SSE 端点在 Redis 模式读 `vb:stream:<task_id>`：`replay(Last-Event-ID|last_id)` 历史回放 + `read BLOCK 10s` + 10s 心跳，事件 id 用 Redis Stream ID；`SSE_ENABLED=false` 时 503；`GET /api/tasks/<id>`、`POST /api/tasks/<id>/cancel` 在 Redis 模式回落到 MySQL 权威表 / 取消标记。
- **工具层（§2.6）**：`services/blog_generator/tools/invoke.py`（`ToolValidationError`、`normalize_query`、`normalize_max_results`、`validate_crawl_url`（SSRF：仅 http/https、内网/回环/元数据/保留端口拒绝、可选 DNS 解析）、`validate_tool_args`（JSON Schema + 业务校验 + `auto_fix`/`clamp`）、`ToolCallStore`（`tool_calls` 唯一键幂等读写、`record_rejected`）、`run_tool_with_retry`（校验失败不外呼记 rejected；命中缓存返回 `cached=True`；指数退避重试；失败记 failed）、`tool_policy_for/policy_allows_call`）；`tool_config.yaml` 增 `tool_policies`/`tool_overrides`；`ToolRegistry.get_policy/execute`；`ResearcherAgent._search_queries_parallel`（子查询并行 + 校验 + 幂等 + 重试 + SSE 事件，`TOOL_CALL_LAYER_ENABLED` 默认 true，`RESEARCHER_TOOL_MAX_WORKERS=4`）；`GET /api/tasks/<id>/tool-calls` 审计查询接口（`result_ref` 只返回长度）。
- **通知 Outbox（§2.9）**：`services/notifications/outbox.py`（`NotificationOutbox` enqueue 幂等/dedupe、`claim_batch`（SQLite 条件 UPDATE / MySQL `SKIP LOCKED`）、mark_sent/mark_retry(指数退避 30s→1h)/mark_dead、replay、stats、list_items；`OutboxDispatcher` 线程 + 单次 `process_once`；`feishu_sender` 支持 `webhook`/`feishu_text`/`feishu_card`/`task_terminal`（终态通知发给该任务的飞书订阅 chat））；`queue_bridge.update_queue_status` 在 Worker 模式写终态同时写 `task_terminal` Outbox；飞书 `_start_progress_watcher/_poll_task_progress` 改为一律写 Outbox（不再起进程内轮询线程）；`routes/notification_routes.py`（列表/统计/retry/dispatch）；Worker 启动 Outbox 分发器线程；飞书 `_user_sessions` 在 Redis 可用时落 `vb:feishu:user:<open_id>` hash（TTL 7 天），不可用时退化为进程内 dict。
- **常驻事件循环先行**：`utils/async_runtime.py`（`run_coroutine_sync` 等；`queue_bridge._run` 已切换，服务端其余 `asyncio.run()` 在阶段 C 清理）。

- **测试**：`tests/test_queue_redis.py`（20 项，fakeredis：优先级/独占认领/取消/AUTOCLAIM/心跳/事件流 TTL 与回放/选主锁）；`tests/test_worker_runtime.py`（11 项：认领执行终态/失败重试耗尽/排队取消/重复消息跳过/抢跑不 ACK/续租/优雅停机/resume payload 交接/kind 分发）；`tests/test_tool_validation.py`（54 项表驱动：搜索与爬虫非法参数、归一化、clamp/auto_fix、rejected 不外呼、幂等缓存命中、重试成功/失败、策略 required/optional/never 与 YAML 解析）；`tests/test_outbox.py`（19 项：入队幂等/租约与过期接管/退避/dead/replay/分发器成功失败异常/崩溃后仅投递一次/线程）；`tests/test_sse_relay.py`（7 项：SSE 转发/Last-Event-ID 与 ?last_id 续传/终态结束/503）。
- **已知边界**：真实 Redis/MySQL 进程的端到端验证留给阶段 D 的 compose 冒烟（本机无 MySQL 实例；fakeredis 不支持 Lua `EVAL`，`RedisTokenBucket` 与 `RedisCronLock.renew` 需真实 Redis 验证，`try_acquire/release` 已覆盖）。`TaskQueueManager.start_worker`（本地内存 Worker）保留用于测试与单进程部署。

#### 阶段 C 实现落点（已完成）

- **常驻事件循环** `backend/utils/async_runtime.py`（`run_coroutine_sync` / `submit_coroutine` / `shutdown_runtime`）：Flask 视图里的 `asyncio.run()` 与 `new_event_loop()+run_until_complete()` 全部改为复用进程内共享 loop（`routes/queue_routes.py::_run_async`、`routes/scheduler_routes.py::_run_async`、`routes/blog_routes.py::_record_task_to_queue`、`routes/publish_routes.py` 7 处、`routes/xhs_routes.py` 3 处、`api/__init__.py` 的 `queue_manager.init()` / `cron_scheduler.start()`）。Worker 线程里的 `asyncio.run()`（`worker_runtime._db_sync_get`、`_execute_xhs`、`xhs_service`）不在事件循环线程内，保持不变。
- **分布式限流** `utils/rate_limiter.py`：新增 `RATE_LIMIT_BACKEND`（默认 `local`，行为不变）、`RateLimiterBackendError`；`wait_sync/wait_async` 在 `redis` 模式下使用 `RedisTokenBucket`（`vb:rl:<domain>`，rate = 1/min_interval，burst=1；`queue_redis.RedisTokenBucket` 新增 `acquire/acquire_async` 轮询与 `max_wait_seconds`）。Redis 故障或等待超时抛 `RateLimiterBackendError`（快速失败，不静默降级）。
- **gunicorn**：`backend/Dockerfile` 的 CMD 改为 shell 形式，读取 `API_WORKERS`（默认 4）与 `API_THREADS`（默认 8，`gthread`）；线程换算：`threads >= 并发 SSE 数 + 普通 API 请求数`（100 路 SSE → ≥112）。新增 `docker/entrypoint-worker.sh`（`WORKER_CONCURRENCY`）。
- **健康检查**：`/health` 改为 `build_health_payload()`：返回 `components.database`（`SELECT 1` 探活）与 `mysql` / `redis`；`QUEUE_BACKEND=redis` 或 `RATE_LIMIT_BACKEND=redis` 时才会 `PING` Redis，否则标记 `skipped`；`HEALTH_STRICT=true` 时任一不可用返回 503，默认只降级 `status=degraded`。
- **Worker 修正**：`CronLeaderRunner` 不再限定 SQLite（原条件 `is_mysql is False` 会跳过 MySQL 部署的 Cron 选主），改由 `WORKER_CRON_ENABLED` 控制。
- **测试**：`tests/test_api_concurrency.py`（22 项：常驻 loop 复用/并发/超时/异常/循环内报错/重启、限流器 redis 模式接线与快速失败、`RedisTokenBucket` 的 EVAL 参数与重试超时、`/health` 各分支）。

#### 阶段 G 实现落点（已完成）

- **存储** `backend/services/memory/`：`config.py`（`MemorySettings.from_env()`：置信度/容量/衰减/召回/TTL）、`repository.py`（`MemoryRepository`：`user_memories` 版本乐观锁更新、`memory_facts` CRUD、`content_hash` 幂等、`memory_vector_outbox` 同事务写入、按 `source_task_id` 回滚、`memory_extract_runs` 审计、容量按「置信度×时间衰减」淘汰）；`services/db/schema.py` 的 4 张表（阶段 A 已建）即权威存储。
- **向量索引与同步** `vector_index.py`：`ChromaMemoryCollection`（`memory_facts` 集合，metadata 存 `user_id/category/status/content_hash`，原文不入库）、`InMemoryVectorIndex`（测试/降级）、`NullVectorIndex`；`MemoryVectorSync`（认领 `memory_vector_outbox` → upsert/delete → 标 sent；失败指数退避 30s→1h，超限 dead；`replay_dead()`、`reindex_all()`）。
- **抽取** `extractor.py`：`MemoryExtractor.extract_from_task(task_id, user_id, task_info)`——摘要构造、Jinja 模板 `infrastructure/prompts/memory/extract_facts.j2`（缺失回退内置）、JSON 容错解析；置信度过滤（`>=0.7` active / `0.5~0.7` candidate / `<0.5` 丢弃）、`content_hash` 精确去重、同 subject 语义相似度合并（旧标 `superseded_by`）、候选升级、容量淘汰；每次写 `memory_extract_runs`。
- **混合召回** `recall.py`：向量 Top20（`vector_min_similarity` 过滤）→ 原文回读 MySQL → 关键字候选（MySQL LIKE 词项 OR，中文二字组/英文词）+ 应用层 BM25 → `DocumentHybridRetrievalService.reciprocal_rank_fusion` → `rrf × (0.5+0.5×confidence) × decay(age)` → Top K + `MEMORY_WINDOW_TOKENS` 截断组装 `<user-memory>`；向量不可用自动退化为仅关键字；Redis 缓存 `vb:mem:vec:<hash>`（TTL 60s，仅存 fact_id）。
- **门面与接线** `service.py`（`MemoryService`：`format_for_injection` / `add_fact` / `extract_from_task` / `sync_pending`）；`generator.py` 的 writer 注入点改用 `MemoryService`（query = topic + article_type + audience），`MEMORY_STORAGE_BACKEND=json` 保留旧 JSON 存储；`blog_service.py` 完成路径（含 resume）调用 `_record_task_memory`（行为事实 + LLM 抽取，失败不阻断）；`SharedState`/`create_initial_state` 增加 `user_id`，`_run_generation`/`generate_async`/`generate_now`/resume payload 透传；`routes/blog_routes.py` payload 带 `user_id`；`worker_runtime._memory_sync_loop` 周期消费向量 Outbox。
- **API** `routes/memory_routes.py`：`/api/memory/facts`（列表/写入/approve/删除）、`/profile`、`/recall`、`/injection`、`/extract-runs`、`/outbox/stats`、`/outbox/sync`、`/reindex`；已注册到 `routes/__init__.py`。
- **脚本** `scripts/reindex_memory_vectors.py`（`--dry-run`）、`scripts/extract_memory_backfill.py`（默认 dry-run，`--apply` 写库）。
- **测试**：`tests/test_memory_store.py`（19 项：CRUD/幂等/用户隔离/版本乐观锁并发/淘汰/outbox 重放与 dead/重建/召回缓存）、`tests/test_memory_extract.py`（17 项：解析容错/置信度/去重/合并/淘汰/审计/回滚）、`tests/test_memory_recall.py`（16 项：RRF 融合/仅关键字/原文回读/用户隔离/降级/窗口/缓存）、`tests/test_memory_routes.py`（10 项）。
- **已知边界**：Chroma 未安装时向量索引自动为 `NullVectorIndex`（召回退化为仅关键字，测试用 `InMemoryVectorIndex` 覆盖语义召回路径）；真实 Chroma + MySQL 端到端验证留给阶段 D compose 冒烟。

#### 阶段 H 实现落点（已完成）

- **身份上下文** `backend/services/auth/context.py`：`UserContext(user_id, display_name, roles, tier, workspace_id, is_admin, authenticated)`；`resolve_user(headers, body, args)` 优先级 Bearer token（`issue_token`/`verify_token`，`<b64>.<hmac_sha256>`）> `X-User-Id` > body/query `user_id` > `USER_DEFAULT_ID`；`USER_AUTH_REQUIRED=true` 时无 token/头抛 `Unauthorized`；`current_user_context()/current_user_id()/is_admin`；`can_access_resource`（legacy 仅 admin）/`can_see_owner`；`scope_owner_filter(explicit_user_id, column, allow_legacy)` 生成 `AND user_id = ?`（默认用户可见 `default`/`legacy`/NULL，迁移期宽容）；contextvar `set_request_user/request_scope_user/bind_request_user`，`install_user_context(app)` 在 `before_request` 绑定 `g.vb_user`（`api/__init__.py` 注册）；`set_scope_user_id` 供 Worker 线程内传播归属。
- **配额/角色/渠道** `services/auth/quotas.py`：`USER_SCHEMA_SQL`（`user_quotas(user_id PK, max_concurrent, daily_task_limit, daily_token_limit, tier)`、`user_roles(user_id, role)` 唯一索引、`user_channels(user_id, kind, address, verified, enabled)`），`migrations/mysql/002_user_ownership.sql` 即其 MySQL 翻译；`UserQuotaService.check_can_submit`（admin 绕过；`USER_MAX_CONCURRENT_TASKS` 按 `task_queue` 活跃状态（queued/assigned/running/interrupted）DB 权威计数、`USER_DAILY_TASK_LIMIT` 优先 Redis `vb:user:<uid>:daily:<yyyymmdd>`，否则 DB `created_at` 当日计数）→ `QuotaDecision(allowed, reason, retry_after, limit, used)`，超限 HTTP 429 + `Retry-After`；`record_submit` 记 Redis 日计数；`grant_role/roles_for/is_admin`；`register_channel/list_channels`；`acquire_user_token(user_id, domain)`（`RATE_LIMIT_PER_USER` 开启时用 `RedisTokenBucket(f"user:{uid}:{domain}")`，`USER_RATE_LIMIT_PER_MINUTE`/`USER_RATE_LIMIT_BURST`）。
- **归属过滤** `services/database_service.py`：`create_document/save_history/save_xhs_record/create_book` 写入 `user_id`（显式 > 上下文 > `legacy`）；`get/delete/list` 的 `documents`、`history_records`、`books`、`get_documents_by_ids`、`count_history_by_type` 统一走 `scope_owner_filter`；跨用户访问返回空/404。
- **任务归属** `routes/task_routes.py`：`_task_access_denied(task_id)` 读 `task_queue.user_id`（本地回退 `TaskManager` 的 `TaskProgress.user_id`，仅接受非空字符串），他人任务 `stream/get_status/cancel/tool-calls` 一律 404；`routes/blog_routes.py::resume_task` 做同样归属校验；`routes/queue_routes.py` 的 `submit_task` 写入 `user_id` 并做配额，`cancel_task` 校验归属；`TaskProgress` 增 `user_id`，`TaskManager.create_task(task_id, task_type, user_id)` 默认取 `current_user_id()`；生成/文档上传/小红书/聊天提交路径均解析用户并写 `user_id`，`generate` 与 `xhs_generate` 提交前做配额检查。
- **签名输出 URL** `services/auth/signatures.py`：`OUTPUTS_SIGNED_URL=true` 时 `signed_output_url(path, user_id?)` 生成 `/outputs/<path>?exp=&sig=&u=`（HMAC-SHA256 `path|exp|user_id`，`OUTPUTS_SIGN_SECRET` 回退 `SECRET_KEY`，TTL `OUTPUTS_URL_TTL_SECONDS`）；`check_output_request(relpath)` 由 `routes/static_routes.py` 的 `_outputs_guard` 在 `serve_output_image/cover/video` 调用，缺失/过期/签名不符 403；默认 false 保持旧行为。
- **运维接口与校验**：`routes/notification_routes.py` 的 outbox 列表/统计/重试/分发仅 admin（`USER_OPS_ADMIN_ONLY=false` 可关）；`routes/queue_routes.py::get_queue_snapshot` 在请求显式携带身份头时要求 admin；`services/chat/generate_service.py`、`services/xhs_service.py` 在线程内用 `copy_context().run` 透传用户上下文。
- **公平调度** `services/task_queue/worker_runtime.py`：`_running_by_user` 计数 + `_deferred` 让行；`_per_user_limit()` = `min(WORKER_PER_USER_CONCURRENCY 或 max(1, concurrency-1), concurrency)`；同一用户在本 Worker 在飞数达上限且有其他用户排队时让行（不 ACK，稍后重试）；`WORKER_FAIR_SCHEDULING=false` 关闭；队列空时 work-conserving 兜底运行被让行任务。
- **脚本** `scripts/backfill_user_legacy.py`：默认 dry-run 统计 `documents/knowledge_chunks/document_images/history_records/books/execution_history/scheduled_tasks/writing_sessions` 中 `user_id IS NULL OR ''` 的行，`--apply` 回填 `legacy`（`--owner` 可改目标，`--include-task-queue` 同时处理 `task_queue.db` 的 `tasks`）。
- **测试**：`tests/test_user_isolation.py`（14 项：token/头解析、admin、`can_see_owner`、历史/文档/书籍跨用户隔离与 404、旧数据 legacy 可见、任务归属 404、运维守卫）、`tests/test_user_quota.py`（10 项：并发/日配额 429、admin 绕过、Redis 日计数、用户令牌桶接线、角色/渠道、签名 URL 往返与路由 403/200/403、公平调度无饿死）；回归子集 410 passed / 13 skipped。
- **已知边界**：飞书 `_user_sessions` 进程内缓存 + Redis 兼容视图保留（多进程共享已由既有 Redis hash 视图覆盖，未再引入 `chat_user_sessions` 表）；`notification_outbox.user_id` 已有列但分发器按行归属过滤未强制；`USER_AUTH_REQUIRED=false`（默认）时 `X-User-Id` 仍可自报，真实登录/SSO 不在本期。

#### 阶段 E 实现落点（已完成）

- **配置** `backend/services/archive/config.py`：`ArchiveSettings.from_env()`（`ARCHIVE_ENABLED` 默认 false、`ARCHIVE_HOT_DAYS=7`、`ARCHIVE_COLD_DAYS=90`、`ARCHIVE_RETENTION_DAYS=365`、`ARCHIVE_CRON=30 3 * * *`、`ARCHIVE_DIR=backend/archive`、`ARCHIVE_STORE=auto|local|oss`、`ARCHIVE_OSS_PREFIX=archive/`、`ARCHIVE_BATCH_SIZE=500`、`DOCUMENT_ARCHIVE_DAYS=180`、`ARCHIVE_TOOL_CALLS_DAYS=90`、`ARCHIVE_EXECUTION_HISTORY_DAYS=180`、`ARCHIVE_TASK_QUEUE_DAYS=90`、`ARCHIVE_OUTPUTS_RETENTION_DAYS=30`、`ARCHIVE_CACHE_TTL_SECONDS=900`；回读缓存默认仅 Redis 模式下开启）；`resolve_archive_dir()` 相对路径解析（`backend/archive` 或 `archive`）。
- **存储** `services/archive/store.py`：`ArchiveStore`（`put/get/delete/exists`）、`LocalArchiveStore`（`file://` URI，key 防目录穿越，临时文件原子替换）、`OSSArchiveStore`（`oss://<prefix>/<key>`，复用 `services.oss_service.OSSService`）、`build_archive_store()`（`auto` 时 OSS 可用优先，否则本地，失败回退）。
- **服务** `services/archive/service.py`：`ArchiveService.run(dry_run, now, enable_cleanup)`：
  - 选候选：`SELECT * FROM history_records WHERE archived_at IS NULL AND created_at < now-HOT_DAYS ORDER BY created_at LIMIT ARCHIVE_BATCH_SIZE`（按 created_at 升序）；`created_at < now-COLD_DAYS` 记冷层，否则温层；
  - 导出：`history/<yyyy>/<yyyy-mm>/<id>.json.gz`（`schema=vibe-blog.history-archive.v1`，含整行 history + `book_chapters` 引用 + `task_queue`/`execution_history`/`tool_calls`/`notification_outbox` 按 task_id）；写出后立即回读校验 sha256；
  - 两阶段置空：`UPDATE history_records SET markdown_content/outline/citations/xhs_image_urls/xhs_copy_text/xhs_hashtags = NULL, archived_at=?, archive_uri=?, storage_tier=? WHERE id=? AND archived_at IS NULL`（乐观锁可重入）；失败不删源数据；统计 `bytes_before → bytes_after`；
  - 审计：`archive_runs` 写 running → completed/partial/failed（`run_id`、窗口、`exported_count`、error、finished_at）；首次写失败时自动 `apply_infra_schema` 后重试；
  - 清理：`tool_calls`（`ARCHIVE_TOOL_CALLS_DAYS`）、`execution_history`（在 task_queue.db 或主库）、`task_queue` 终态行先打包归档 `tasks/.../*.json.gz` 再删、`documents` 长期未检索（`COALESCE(last_retrieved_at, updated_at, created_at)`）清 `embedding`/`knowledge_chunks.embedding`/`document_images.image_embedding` 并置 `vector_archived=1`、本地 `outputs/{images,covers,videos}` 按 mtime 清理旧文件；
  - 回读：`read_history(history_id)` 读缓存 `vb:archive:<id>`（Redis，TTL 900s）→ miss 时 `store.get(archive_uri)` 解压并只回填 6 个大字段（其余以当前行为准），写缓存；失败返回 None 由调用方降级轻列；`delete_history_archive()` 删除对象并清缓存。
- **读取层接线** `services/database_service.py`：`_hydrate_archived_row/rows`（`archived_at` 非空且大字段为空 → `get_archive_service().read_history` 合并回填）；接入 `get_history`、`get_chapter_with_content`（章节正文回读，`book_chapters.blog_id` 引用不悬空）、`get_blogs_by_book`、`get_unassigned_blogs`、`get_all_blogs_with_book_info`；`delete_history` 先删归档对象再删行；`list_history_by_type` 轻列新增 `storage_tier`、`archived_at` 列。
- **调度** `services/archive/job.py`：`cron_matches()`（croniter.match 精确到分钟）、`ArchiveJob.run_if_due(now)`（`ARCHIVE_ENABLED` 门控、同分钟防重入、`RedisCronLock` 选主失败跳过）、`run_once()`；`worker_runtime._archive_loop` 每 30s 调 `run_if_due`（`ARCHIVE_ENABLED=false` 时空转）。
- **路由/脚本** `routes/archive_routes.py`（`GET /api/archive/runs`、`POST /api/archive/run` 默认 dry_run=true，admin 限制同 outbox）注册到 `routes/__init__.py`；`scripts/archive_now.py`（默认 dry-run，`--apply`、`--now`、`--no-cleanup`、`--json`）。
- **测试** `tests/test_archive.py`（21 项：温层/冷层归档、热层不动、幂等重跑、dry-run 无写、回读完整正文、缓存命中不重复读存储、对象缺失降级轻列、`book_chapters` 仍可解析、删除清对象、回读归属隔离、长尾表清理含 task_queue 先归档、文档 embedding 归档、cron 匹配/每分钟防重入/选主租约、本地存储防穿越、OSS 存储假服务往返）。
- **测试隔离修复（阶段 H 遗留）**：`NotificationOutbox` 懒建表（`INFRA_SCHEMA_SQL`，进程内路径缓存 + `NOTIFICATION_OUTBOX_DB_PATH` 覆盖），全新数据目录首次访问 outbox 不再 500；`conftest.py` 增加 session 级 autouse fixture 把默认库 / `task_queue.db` / 归档目录 / outputs 重定向到临时目录。
- **已知边界**：真实 OSS / MySQL 端到端归档留给阶段 D compose 冒烟；`ARCHIVE_RETENTION_DAYS` 仅作记录（对象过期删除依赖对象存储生命周期或后续任务）；本地 `outputs/` 清理只按 mtime，不追踪数据库引用。

#### 阶段 F 实现落点（已完成）

- **配置** `backend/integrations/modelguard/config.py`：`ModelGuardConfig.from_env()`（`MODELGUARD_ENABLED=false` 默认、`MODE=gateway|callback`、`BASE_URL`、`API_KEY`、`APP=vibe-blog`、`TOOL_GATE_MODE=off|observe|enforce`、`AUDIT_EVENTS=true`、`TIMEOUT_SECONDS=3`、`FAIL_OPEN=true`）；`gateway_base_url=<base>/v1`、`auth_headers()`（Bearer + X-API-Key）、`headers_for_session()`（`X-ModelGuard-Session/App/User`）。
- **插件** `backend/integrations/modelguard/plugin.py`：`ModelGuardPlugin`（默认 no-op 单例 `get_modelguard_plugin()`）：
  - 会话关联 `session_id_for(task_id)` → `vb_<task_id>`；contextvar `set_task_context/reset_task_context/current_task_id/current_user_id`；
  - 模型调用：`llm_client_kwargs()`（gateway 模式返回网关 base_url/api_key）、`apply_gateway_to_llm(llm_service)`、`build_http_client()`（httpx event hook 每次请求动态注入 `X-ModelGuard-Session: vb_<task_id>`/`App`/`User`）；callback 模式 `report_llm_call()` 走 LiteLLM 兼容 `POST /api/integrations/litellm/logs`；
  - ToolGate：`before_tool_call()` → `POST /api/tool-gate/check`（`decision`/`requires_approval`/`decision_id`/`enforced`；`observe` 恒放行、`enforce` 按 allowed 阻断；失败 `fail_open` 放行）；`after_tool_call()` → `POST /api/tool-gate/executions`（status/duration_ms/result_summary/decision_id/call_id）；`ToolDecision`；
  - 审计事件：`emit_event()` → `POST /api/audit/events`（`session_id/type/agent/severity/status/detail/idempotency_key`，不传手写 ts 由 ModelGuard 生成）；`emit_task_event(task_id, complete|error|cancelled, data)` 映射 `agent.task_completed|agent.task_failed|agent.task_cancelled`；
  - 所有外部调用带 `MODELGUARD_TIMEOUT_SECONDS` 超时，失败按 `FAIL_OPEN` 降级并记 warning。
- **LLM 接线**：`services/llm_factory.py::create_llm_client` 在 gateway 模式覆盖 `base_url`/`api_key` 并使用插件 `build_http_client`；`services/llm_service.py` 新增 `_modelguard_plugin()/_modelguard_gateway()/_report_modelguard_callback()`，`_create_chat_model` 回退分支同样走网关；`chat/chat_stream/chat_with_image` 在 callback 模式旁路上报（成功/异常/流式延迟）；`init_llm_service` 调 `apply_gateway_to_llm`。
- **工具接线** `services/blog_generator/tools/invoke.py::run_tool_with_retry`：校验通过后调用 `plugin.before_tool_call`（`enforce` 且 deny → 写 `tool_calls.status=rejected`、不外呼、返 `status=rejected` 带 `toolgate:` 前缀）；成功/失败后调 `_modelguard_after` 上报执行回执；`tool_gate_mode=off` 或插件未启用时不产生任何 HTTP。
- **任务上下文接线**：`services/blog_generator/blog_service.py::_run_generation`（及 resume 线程）与 `services/task_queue/worker_runtime.py::default_executor` 在任务线程内 `set_task_context(task_id, user_id)` 并在 finally 复位；`services/task_service.py::TaskManager.send_event` 对 `complete/error/cancelled` 转发 `plugin.emit_task_event`。
- **冒烟脚本** `scripts/mg_smoke.py`：对运行中的 ModelGuard 走完整链路（网关 chat → ToolGate check/executions → audit events → `GET /api/audit/sessions/vb_<task_id>` 断言 traces[source=gateway]/tool_decisions/tool_executions/agent.task_completed），支持 `--base-url/--key-file/--api-key/--model/--task-id`；本地实测：临时数据目录起 ModelGuard（127.0.0.1:18077），13 项断言全部通过（session=vb_smoke_*，traces=1 decisions=1 executions=1 events=1）。
- **测试** `tests/test_modelguard_plugin.py`（21 项：默认关闭全 no-op 且无 HTTP、gateway kwargs/动态 header/factory 覆盖、session 格式、observe 只记录/enforce deny 阻断不外呼/enforce allow/off 无调用/不可达 fail-open、审计事件 payload/TaskManager 终态转发/可关闭、callback 模式 payload 与 chat 旁路上报、gateway 模式不发 callback、apply_gateway_to_llm）；相关回归（llm_factory/resilient/tool_validation/tool_manager/chat_generate/api）196 passed / 2 skipped。
- **已知边界**：`MODELGUARD_MODE` 为单值二选一（gateway 与 callback 不同时开启）；Prompt/Skill 版本治理（`X-ModelGuard-Prompt`/`X-ModelGuard-Skill`）仅预留接缝未实施；沙箱容器标签/快照上报为可选项未做。

#### 阶段 D 实现落点（已完成）

- **compose** `docker/docker-compose.yml`：新增 `mysql:8.0`（`../backend/migrations/mysql:/docker-entrypoint-initdb.d:ro`、`mysql-data` 卷、healthcheck）、`redis:7-alpine`（appendonly + noeviction、`redis-data` 卷、healthcheck）、`worker`（与 backend 同 Dockerfile，`command: ["sh", "/app/entrypoint-worker.sh"]`、`depends_on` mysql/redis healthy、`WORKER_CONCURRENCY/WORKER_CRON_ENABLED/OUTBOX_DISPATCHER_ENABLED/MEMORY_ENABLED/ARCHIVE_ENABLED/MODELGUARD_ENABLED` 等环境变量）；`backend` 增加 `DB_BACKEND=${DB_BACKEND:-mysql}`、`QUEUE_BACKEND=${QUEUE_BACKEND:-redis}`、`DATABASE_URL`、`REDIS_URL`、`RATE_LIMIT_BACKEND=${RATE_LIMIT_BACKEND:-redis}`，即 compose 默认即高并发形态，单机回退在 `backend/.env` 显式改 sqlite/local。`docker compose config` 静态校验通过（本机无 Docker daemon，未真正拉起容器）。
- **Worker 入口** `docker/entrypoint-worker.sh`：修正为 `cd /app`（贴合镜像 WORKDIR），进程内启 `python worker.py`（`worker_runtime` 的 cron/outbox/archive 线程按 env 开关）。
- **压测脚本** `backend/scripts/load_test.py`（async httpx）：`/health` 探活 → N 并发 `POST /api/blog/generate`（`X-User-Id` 轮转）→ 每任务 SSE 流统计非心跳事件直到 `complete/cancelled/error`；`--users/--expect-quota/--no-wait/--api-token/--output`；输出 JSON 含 p50/p95/max 延迟与各项检查结果。支持 `--api-token` 或 `X-User-Id` 身份。
- **compose 冒烟** `backend/scripts/compose_smoke.py`：等 `/health` 就绪（database+redis 均 ok）→ 并发提交 10 个任务 → 每任务订阅 SSE → 中途 `docker compose restart worker`（`asyncio.to_thread` 执行）验证另一 worker 接管与任务不丢 → 校验 `archive/memory` 运维端点。
- **测试**：
  - `backend/tests/test_deploy_config.py`（9 项，全部通过）：MockTransport 驱动 `load_test.py` 主流程（健康检查、并发提交、SSE 聚合、p50/p95、quota 断言失败路径）＋ compose/Dockerfile/entrypoint/env 静态一致性断言（mysql/redis/worker 服务存在、`depends_on` healthy、默认 DB_BACKEND=mysql、QUEUE_BACKEND=redis、`entrypoint-worker.sh` 用 `cd /app`、`.env.example` 关键块存在）。
  - `backend/tests/test_infra_integration.py`（6 项；无 `TEST_REDIS_URL`/`TEST_MYSQL_URL` 时自动 skip）：真实 Redis token bucket Lua、`RedisCronLock` renew、Streams enqueue/claim/ack/事件流、`WorkerRuntime.run_once`（真实 Redis + 临时 SQLite）、MySQL `DatabaseService` 归属过滤、MySQL `NotificationOutbox`。
- **CI** `.github/workflows/test-backend.yml`：测试 job 增加 `services: mysql:8.0` + `redis:7-alpine`（健康检查）并注入 `TEST_MYSQL_URL=mysql+pymysql://vb:vbpass@127.0.0.1:3306/vibe_blog_it?charset=utf8mb4`、`TEST_REDIS_URL=redis://127.0.0.1:6379/0`，使集成测试在 CI 跑真库真 Redis。
- **部署文档** `docs/high-concurrency-deploy.md`：架构图、compose 服务表、A–H 各阶段环境变量表、压测/冒烟/集成测试命令、迁移与回填脚本、14 条验收对照表、运维速查；`README.md` 与 `docker/DOCKER_DEPLOY.md` 加引用与新增环境变量说明。
- **已知边界**：本机 Docker Desktop daemon 未运行（`docker ps` 失败），compose 端到端冒烟（mysql/redis 拉起 + worker 重启接管 + SSE 跨进程）未在本机执行，仅做了 `docker compose config` 静态校验、MockTransport 单测与 CI service container 编排；上线前需在有 Docker 的环境跑一遍 `backend/scripts/compose_smoke.py`。

> 为什么不用 SQLAlchemy/Alembic 全量迁移：现有代码 1300+ 行裸 SQL、39 处 `get_db_service()` 调用点，全量 ORM 化的回归风险远大于收益。适配层方案可逐表灰度（先 task_queue，后业务表）。

> **ORM 是什么**：Object-Relational Mapping（对象关系映射）是把「数据库表」映射成「编程语言里的类」的中间层。比如用 SQLAlchemy 写 `class Blog(Base): id = Column(...)`，代码里只操作 `Blog` 对象、用 `session.query(Blog).filter(...)`，库负责把它翻译成 SQL、映射字段类型、做连接池和事务。优点是类型安全、自动生成 SQL、迁移工具有 `Alembic`；代价是要引入模型定义、学习 DSL，且对现有手写 SQL 的重写量大。本项目现状是「手写 SQL + 数据库驱动」，所以适配层方案在驱动层换方言即可，不动 SQL 写法。

### 2.2 Redis 任务队列（Streams + 消费组）

- 队列键：`vb:queue:{high|normal|low}`（Stream），消费组 `vb-workers`。优先级按 `TaskPriority` 映射，Worker 先 `XREADGROUP` 高优先级流，空则读低优先级（每次批量 1~N 条）。
- **入队事务**：先在 MySQL 写任务行（`status=queued`，带 `idempotency_key` 唯一索引），再 `XADD`。重复入队由唯一索引 + `SETNX vb:task:<id>:lock` 双重去重。
- **认领与恢复**：`XREADGROUP GROUP vb-workers <consumer> COUNT n BLOCK ms STREAMS ...` → 任务行 `UPDATE ... SET worker_id=?, lease_expires_at=?, attempts=attempts+1 WHERE id=? AND status='queued'`（乐观锁）。Worker 每 30s 续租。`XAUTOCLAIM` 周期扫描 `min_idle_time > 2*租约` 的 pending 条目，重新认领（崩溃恢复），`attempts >= N` 时标 `failed` 并 `XACK`。
- **取消**：`POST/DELETE /api/queue/tasks/<id>` 写 `vb:cancel:<id>` 标记（TTL 24h），Worker 在每个 LangGraph 事件回调点检查（现有 `task_manager.is_cancelled(task_id)` 的语义由这个标记承载）。已排队未认领的任务直接 `UPDATE status='cancelled'` 并 `XACK`。
- **SSE 事件流**：`vb:stream:<task_id>`（Redis Stream，`MAXLEN ~ 20000`）。Worker 每次 `send_event` = `XADD` 一条 `{event, id, ts, json}`。API 的 SSE 端点用 `XREAD BLOCK 10000 STREAMS vb:stream:<task_id> <last_id>` 持续转发，`Last-Event-ID`/`?last_id` 支持断线续传，结束事件（`complete`/`error`/`cancelled`）后退出；10 秒无事件发 heartbeat。任务完成后流保留 30 分钟 TTL（`EXPIRE`），支持「生成完再打开页面」回放。
- **API 兼容**：`TaskManager` 保持单例与全部方法签名不变，只把内部 sink 从 `queue.Queue` 换成「本地队列（默认）/ Redis Stream 发布器（`QUEUE_BACKEND=redis`）」。150+ 处 `task_manager.send_event` 调用点零改动。`get_queue()` 在 Redis 模式下返回一个只读兼容对象（让 `blog_service` 的「队列已销毁」探测逻辑继续可用），或返回 `True` 哨兵并在 `SSELogHandler` 中改为 `task_manager.is_active(task_id)`——后者需要改 1 处。

### 2.3 独立 Worker 进程

- 新增 `backend/worker.py`：`python worker.py` 启动，`--concurrency N`（默认 4）。内部结构：
  - 一个 asyncio 事件循环线程：Redis 消费循环、租约续期、`XAUTOCLAIM` 恢复、resume 指令监听；
  - 一个固定大小 `ThreadPoolExecutor`：执行阻塞的 `BlogService._run_generation`（LangGraph 同步执行），**这就是单进程并发上限**；
  - 优雅停机：SIGTERM → 停止认领 → 等待在飞任务到 `WORKER_GRACEFUL_SHUTDOWN_SECONDS`（默认 300）→ 未完成的任务释放租约（不 ACK），由其他 Worker 重认领。
- API 的 `BlogService.generate_async` 在 Redis 模式下改为「入队」，仍返回 202 + `task_id`，前端协议不变。
- **交互式大纲中断**：中断时 Worker 把 `task_id -> worker_id` 记到 MySQL（`task_queue.interrupt_worker`、`interrupt_expires_at` 字段，TTL 30 分钟），并保留内存中的 `_interrupted_tasks`。`/api/tasks/<id>/resume` 在 API 侧查到 `interrupt_worker`，把指令 `XADD vb:resume:<worker_id>`，由对应 Worker 执行 `Command(resume=...)`。Worker 已死或 TTL 过期 → 返回 409「任务已中断，请重新发起」（前端已有失败态处理）。
- **定时任务选主**：`CronScheduler` 的 tick 循环保留，增加 Redis 租约 `SET vb:cron:leader <instance> NX PX 30000`，每 10s 续期；非 leader 实例不启动 tick。重启后从 MySQL 重算 `next_run_at` 并补跑错过的任务（现有 `_run_missed_jobs` 逻辑不变）。

### 2.4 API 进程并发化

- Flask 应用内启动**一个常驻事件循环**（守护线程，`asyncio.new_event_loop` 后 `run_forever`），新增 `backend/utils/async_runtime.py`：`run_coroutine(coro, timeout)` = `asyncio.run_coroutine_threadsafe(...).result()`；把 4 处 `asyncio.run(...)` 替换掉。若当前线程已有运行中的循环（`asyncio.get_running_loop()` 成功）则直接 `await` 的兼容分支同样保留。
- Gunicorn：`--workers ${API_WORKERS:-4} --threads ${API_THREADS:-8} --worker-class gthread`。SSE 长连接占线程，`threads` 需按「并发 SSE 数 + API 请求数」配置；文档给出换算表（例如 100 路 SSE → `threads>=112`）。
- 分布式限流：`utils/rate_limiter.py` 保持 `wait_sync/wait_async` 接口，Redis 模式改用令牌桶 Lua 脚本（键 `vb:rl:<domain>`，参数 `min_interval`/`rate`），本地模式保持现状。

### 2.5 可观测性与健康检查

- `/health` 增加 `mysql`、`redis` 两项（PING/`SELECT 1`），任一不可用返回 503（可配 `HEALTH_STRICT`）。
- `GET /api/queue/tasks`（Dashboard 已在用）在 Redis 模式下返回：队列深度（`XLEN`）、消费者数、pending 数、worker 心跳（`vb:worker:<id>` TTL 60s）、今日完成数（MySQL）。
- 事件侧：Worker 每次认领/完成/失败打结构化日志（`task_id, worker_id, attempts, duration_ms`）。

---

## 2.6 工具调用：并发、断线、可恢复

### 现状（代码级）

| 事实 | 位置 |
| --- | --- |
| 工具是「配置驱动的注册表」，通过 `tool_config.yaml` 反射加载（zhipu/serper/sogou/arxiv/scholar 搜索，jina/httpx 爬取），但默认关闭：`TOOL_REGISTRY_ENABLED=false`，Researcher 回退到硬编码路径。 | `services/blog_generator/tools/registry.py`、`backend/tool_config.yaml`、`agents/researcher.py:97` |
| 工具是**确定性调用**，不是「LLM function calling」：Researcher 自己生成子查询，逐条调 `search_service.search(query)`；`tool_enhanced_llm.py` 里的 `chat_with_tools()` 有 function-calling 能力，但 `LLM_TOOLS_ENABLED=false` 未启用。 | `agents/researcher.py:215-240`、`tool_enhanced_llm.py` |
| **并发**：单个任务内有多处并行——`ParallelTaskExecutor`（`BLOG_GENERATOR_MAX_WORKERS` 默认 3）用于知识增强/深化/修订/一致性检查；Coder/Artist 用 `ThreadPoolExecutor` 逐段并行生成；**但 Researcher 的子查询是 `for query in queries:` 串行**。 | `parallel/executor.py`、`agents/coder.py`、`artists/artist.py`、`researcher.py:215` |
| **超时与重试**：工具基类只有 `timeout` 参数传给 HTTP 层，没有统一重试、没有熔断；搜索失败只 `logger.error` 后继续（结果为空）。 | `tools/base.py`、`tools/*.py` |
| **断线恢复**：工具调用结果只存在于当次 `state` 与全局缓存（`utils/cache_utils`），任务线程一旦崩溃/重启，**没有任何持久化的「已调用工具 + 结果」记录**，任务即从零重来。 | — |

### 方案

1. **工具层统一化**（阶段 B 内做，独立小改动）：
   - 在 `tools/base.py` 增加 `ToolCallResult`（`tool, args_hash, status, attempts, latency_ms, error, payload_ref`）与统一 `execute_with_retry(attempts=3, backoff=jitter, timeout)`；
   - 注册表增加 `capabilities`（timeout/rate_domain/parallel_safe）声明，便于调度。
2. **任务内并发**：Researcher 子查询走 `ParallelTaskExecutor`（复用现有引擎，`max_workers` 单任务 3~5），同时受**域限流**（`search_serper`/`search_zhipu` 等，见 2.4 分布式限流）约束，避免并发抬高上游 429。
3. **工具调用审计表（MySQL）** `tool_calls`：
   - 字段：`id, task_id, step (node 名), tool, args_json, args_hash, status(pending/ok/failed/skipped), attempts, latency_ms, result_ref (JSON 或大文本走对象存储/文件概要), error, started_at, finished_at`；
   - 唯一键 `(task_id, step, tool, args_hash)` → **天然幂等**：重试/重启时同参数调用直接复用已存 `result_ref`，不重复打外部 API。
4. **断线/重连语义**：
   - Worker 崩溃接管后（`XAUTOCLAIM`），按 `step` 恢复：已完成步（LLM 节点产物 + 工具调用）从检查点读回，**工具层命中 `tool_calls` 幂等缓存**；
   - 外部可观测：`GET /api/tasks/<id>/tool-calls` 列出该任务所有工具调用（供前端/Dashboard 断线后查看「进行到哪一步、哪些查询已抓取」）；
   - SSE 事件流已保留（`vb:stream:<task_id>`，TTL 30 分钟），客户端重连带 `Last-Event-ID` 回放工具事件（`search_started`/`search_results` 等）。
5. **工具级失败策略**：搜索类工具 `fail-open`（返回空并记录 `status=failed`，主流程继续，与现状一致）；关键工具（如「必读文档抓取」）可配 `fail-closed`，由 `capabilities.critical` 决定是否中止该节点并走任务重试。
6. **工具是可选还是必调：分两层定义**
   - **节点级（工作流层）**：`workflow_configs/*.yaml` 的 `phases -> agents` 已经决定「哪些 Agent 会跑」（如 mini 模式跳过 `check_knowledge`）；工具本身**不强制**每个阶段都调用。每个 Agent 声明自己需要的工具组与调用语义（`tool_policy`）：
     - `required`：节点启动时必须至少成功调用一次（失败则重试/失败策略按 `critical` 处理）；例如 Researcher 必须至少有一次搜索成功（否则无素材，主流程空跑）；`coder` 的代码验证可选；
     - `optional`：能调用就调用，调用条件由节点内的确定性规则或 LLM 决定（如 `tool_enhanced_llm.chat_with_tools` 的 function calling 路径——LLM 判断「需要搜索」才调；Researcher 的 `generate_search_queries` 返回空则不调）；
     - `never`：该节点禁用工具（如纯改写类 `humanizer`、`text_cleanup`）。
   - **调用级（单次调用）**：由「节点内调用策略」决定——对 `required` 工具：参数校验失败 → 修正一次再调（如 truncate query 到上限）→ 仍失败记 `skipped` 并走 `fail-closed`；对 `optional` 工具：校验失败直接跳过，不重试。
   - `tool_policy` 放在 `tool_config.yaml` 每个 tool 下（`policy: required|optional`、`required_in: [researcher]`、`fail_open: true`），默认值按工具类型：搜索默认 `required_in: [researcher]`，爬虫/辅助工具默认 `optional`。**默认不开启自动 function-calling 循环**（`LLM_TOOLS_ENABLED=false`），保留 `chat_with_tools` 作为 `optional` 路径的实验。
7. **工具参数校验**（在 `ToolRegistry.execute()` 统一执行，校验失败不计尝试、不写外部调用）：
   - **Schema 校验**：每个工具在 `tool_config.yaml` 里声明 JSON Schema（`args_schema`，与 `tool_enhanced_llm.ToolDefinition.parameters` 的 OpenAI schema 同构，可互转）；用 `jsonschema`（或 `pydantic` 模型）校验：必填字段、类型、枚举、数值范围（`max_results` 1..50）、字符串长度（query 1..512）、URL 格式（crawl 仅 http/https）。
   - **业务/安全校验**：
     - SSRF 防护：`httpx_crawl`/`jina` 拒绝内网地址（127.0.0.1/10.x/172.16-31.x/192.168.x/link-local/元数据 169.254.169.254），仅 http/https，禁止 file://；
     - 查询归一化：trim、连续空白折叠、去控制字符、长度截断（`MAX_QUERY_CHARS=512`）；域名/URL 归一化；
     - 输出校验：`SearchResponse` 字段类型与条数上限（`<= max_results`），失败结果的 `error` 截断入库；
     - 与 ModelGuard 插件配合时，ToolGate 决策（allow/deny/require_approval）在校验通过后再走，`enforce` 模式下 deny 直接跳过（见 2.11）。
   - **校验错误的处理**：`ToolValidationError(field, reason)` → 写 `tool_calls.status='rejected'`（含 `error` 与 `args_hash`），**不重试外呼**；对 `required` 工具允许「自动修正一次」（如把 `max_results` clamp 到合法范围、截断过长 query）后再校验。
   - **测试**：表驱动单测覆盖每个工具的合法/非法参数（空 query、超长 query、负 max_results、`ftp://`、内网 IP、非字符串参数），断言被拒且无 HTTP 调用。

> 注意：`LLM function calling` 路径（`chat_with_tools`）本期不开启自动工具循环，只保留接口；原因是主流程是 LangGraph 节点式编排，工具在节点内确定调用更可控。需要时可用 `LLM_TOOLS_ENABLED=true` 在单独实验里启用。

---

## 2.7 任务状态持久化与断线重连

### 现状

- 权威状态只有内存：`TaskManager.tasks`（状态/进度/输出）+ `queue.Queue`（事件）；任务队列 SQLite 表只是一份「Dashboard 统计用副本」（`blog_routes._record_task_to_queue` 写 `status=running` 后不再更新，直到 `queue_bridge` 写终态）。
- 进程重启：API 进程内的 SSE 队列全丢；`TaskQueueManager._recover_queued_tasks` 直接把未完成任务标 FAILED。

### 方案（三处持久化 + 一个状态机）

| 层 | 存什么 | 在哪 | TTL/保留 |
| --- | --- | --- | --- |
| **权威状态（MySQL）** `task_queue` 扩展列 | `status, progress, stage, detail, output_url/word/image_count, error, attempts, worker_id, lease_expires_at, heartbeat_at, cancel_requested_at, idempotency_key, session_id, kind(blog/xhs/chat)` | MySQL 表（现有字段基础上 `ALTER`） | 永久（清理任务按保留策略归档） |
| **实时事件（Redis Stream）** | `progress/result/log/writing_chunk/complete/error/cancelled` 事件（含 `id, ts`） | `vb:stream:<task_id>` | `SSE_STREAM_TTL_SECONDS=1800`，`MAXLEN ~ 20000` |
| **检查点（MySQL）** | LangGraph 节点级快照（`thread_id=blog_<task_id>`） | `checkpoints` 表（`LangGraph` Postgres/SQLite saver 的等价 MySQL 实现，或自定义 saver） | 随任务保留/归档 |
| **幂等工具结果（MySQL）** | 见 2.6 `tool_calls` |同上 |随任务 |

**状态机**（唯一权威）：`queued → assigned → running → (interrupted ⇄ running) → completed | failed | cancelled`。转移全部走 `UPDATE ... WHERE status IN (...)` 乐观锁，Redis 事件只是「状态变更的广播」，不作为权威。

**断线重连流程**：
1. 客户端 SSE 断开 → 重连带 `Last-Event-ID`（浏览器 EventSource 自动带）或 `?last_id=`；
2. API 先 `XREAD` 回放未收到的事件；流已过期则 `GET /api/tasks/<id>` 从 MySQL 返回最新状态终点（并给出「事件已过期」标志）；
3. 若任务仍在跑，继续 `XREAD BLOCK` 转发；
4. 页面刷新/换设备：`GET /api/queue/tasks/<id>` + `GET /api/tasks/<id>/tool-calls` 重建「进度 + 已做步骤」视图。

> 这替代了现有 `task_queue` 表「只写不查」的半吊子状态；Dashboard 的 `/api/queue/tasks` 也改为读 MySQL 权威状态 + Redis 队列深度。

---

## 2.8 记忆存储：短期 / 长期（MySQL + 向量库双写，混合召回）

### 现状

| 层 | 位置 | 内容 | 问题 |
| --- | --- | --- | --- |
| **短期（单任务）** | LangGraph `state`（`schemas/state.py`，`SharedState`）+ `MemorySaver` | 大纲、章节、搜索材料、压缩后的上下文 | 只在内存；Worker 崩溃即丢（虽有 `MemorySaver`，但进程重启无法恢复） |
| **上下文压缩** | `context_management_middleware.py`（`CONTEXT_COMPRESSION_MIDDLEWARE_ENABLED` 默认 false） | 三层压缩（语义压缩 / LLM 折叠 / 全量摘要） | 中间产物不落库 |
| **长期（跨任务/用户）** | `services/blog_generator/memory/storage.py`：**每用户一个 JSON 文件** `data/memory/<user>.json`（写作偏好、主题历史、质量偏好、facts）；`MEMORY_ENABLED` 默认 false，本 repo 里 `add_fact` 只在任务完成时写一条 `behavior` 事实 | 写入用 `atomic_write`，读取有 mtime 缓存 | ① 多 Worker/多进程共享文件系统时**无锁、无一致性**；② 无法水平扩展；③ 无索引查询；④ 容器重建丢文件；⑤ **完全没有语义召回**，注入时只按置信度排序前 10 条 |

### 2.8.1 存储分层

| 层 | 存储 | 说明 |
| --- | --- | --- |
| **短期（任务内）** | LangGraph state（内存）+ **MySQL 检查点表** | 节点级快照落库，支持断点续跑与跨 Worker 恢复；大字段用 LONGTEXT |
| **上下文压缩产物** | MySQL `context_snapshots`（`task_id, node, layer, usage_ratio, payload_ref`，原文走对象存储） | 可选开关；压缩摘要直接进 state 注入 |
| **长期-结构化（权威）** | **MySQL**：`user_memories`（`user_id PK, version, writing_profile JSON, topic_history JSON, quality_preferences JSON, last_updated`）+ `memory_facts`（`id, user_id, scope, category, subject, content, confidence, status, superseded_by, source_task_id, source, created_at, updated_at`；索引 `(user_id, status, category)`、`(subject)`、`content_hash UNIQUE`） | 所有事实的**唯一权威副本与原文**；JSON 文件迁移脚本 `scripts/migrate_memory_json.py` |
| **长期-向量（索引）** | **Chroma**（复用现有 `document_vector_store_service` 的客户端与配置，新增集合 `memory_facts`，向量 ID = `memory_facts.id`，metadata 存 `user_id/category/status/content_hash`） | 只存 embedding + 最小 metadata，不存原文；失败可重建（`scripts/reindex_memory_vectors.py`） |
| **热读缓存** | Redis `vb:mem:<user_id>`（组装后的注入片段，TTL 300s）+ `vb:mem:vec:<hash(query)>`（召回结果 ID 列表，TTL 60s） | 只缓存「查询结果」，不缓存权威数据 |

> 原则：**MySQL 是唯一写入口与权威源；向量库存索引、Redis 存缓存/队列**。向量库与 Redis 都可随时清空重建，重建后行为一致。

### 2.8.2 写入与同步（双写一致性）

记忆写入 = 「MySQL 事务提交 + 向量库索引更新 + Redis 失效」，三者用 Outbox 串起来，避免双写不一致：

```
BEGIN
  UPSERT user_memories (version+1)
  INSERT/UPDATE memory_facts (status=active)
  INSERT memory_vector_outbox (fact_id, op=upsert|delete, dedupe_key)
COMMIT
  └─ vector sync worker：SELECT ... FOR UPDATE SKIP LOCKED → Chroma.upsert/delete → 标 sent（失败重试/超限 dead）
  └─ 业务侧随后 DEL vb:mem:<user_id> 与 vb:mem:vec:*
```

- **为什么不用「先写 MySQL 再直接写 Chroma」**：Chroma 写入可能失败，事务已提交就无法回滚；Outbox 保证「最终一定同步」，且可重建（`reindex_memory_vectors.py` 全量重放）。
- **读路径永远以 MySQL 为准**：向量召回只返回 ID，随后 `SELECT ... FROM memory_facts WHERE id IN (...) AND status='active'` 取原文；向量库与实际数据漂移（outbox 未跑完）最多导致「召回少几条」，不会返回错误内容。
- **删除/覆盖**：`memory_facts.status` 取 `active|superseded|deleted`；删除先改状态 + 写 outbox(delete)，物理删除仅在归档/清理任务里（见 2.10）。

### 2.8.3 记忆抽取：何时、怎么抽、如何判断

| 问题 | 设计 |
| --- | --- |
| **何时抽** | ① **任务完成时**（`complete` 事件落库后，异步，不阻塞返回）：从最终的 `outline/sections/review_score/citations/topic/article_type/target_audience/image_style` 抽「写作画像 + 主题历史」；② **用户显式反馈**（改大纲、否定某段、`Reviewer` 打分、飞书回复「不要用这个风格」）：抽 preference 类事实；③ **离线补抽**（可选 Job）：对历史 `history_records` 批量补抽，用于冷启动 |
| **怎么抽** | LLM 结构化抽取（Jinja 模板 `infrastructure/prompts/memory/extract_facts.j2`，输出 JSON 数组）：`{subject, content, category(preference/behavior/topic/style/quality/constraint), confidence, evidence}`；输入是压缩后的任务摘要（≤2k tokens），不是全文。抽取与主流程解耦：**Worker 内的后处理队列**（Outbox 另一类 `memory_extract`），失败不影响任务 |
| **如何判断** | ① **置信度过滤**：`confidence >= MEMORY_MIN_CONFIDENCE`（默认 0.7）才入库；`0.5–0.7` 进 `status=candidate` 待审（控制台可看，手动批准）；`<0.5` 丢弃；② **去重**：`content_hash` 精确去重 + 同 `(user_id, subject)` 下向量相似度 `>= MEMORY_MERGE_SIMILARITY`（默认 0.92）视为同一事实 → 更新旧事实（保留 `superseded_by`）；③ **冲突**：同 subject 不同取值的硬约束（如「禁止提到某产品」）标记 `superseded`，新值生效；④ **容量与衰减**：每用户 `MEMORY_MAX_FACTS=200`，超出按 `confidence × 时间衰减（半衰期 MEMORY_HALF_LIFE_DAYS=90）` 淘汰最低分；⑤ **作用域**：`scope=user|workspace|global`，默认 user；全局事实（如品牌语气）由管理员维护，抽取不写 global；⑥ **审计**：每次抽取写 `memory_extract_runs`（task_id, model, prompt_version, candidates, accepted, merged, rejected, cost） |

### 2.8.4 召回：向量 + 关键字 + RRF → Top K 记忆窗口

复用现有 `DocumentHybridRetrievalService` 的 BM25 + RRF 实现（`services/document_hybrid_retrieval_service.py`），只把「文档块」替换成「记忆事实」：

1. **向量召回**：`query = topic + target_audience + article_type + 用户最近意图`，embed 后查 Chroma `memory_facts`（`where user_id=? AND status=active`），取 Top `MEMORY_VECTOR_TOP_K=20` → 得到 `fact_id` 列表；
2. **原文回读**：`SELECT id, content, category, confidence FROM memory_facts WHERE id IN (:ids) AND user_id=:uid AND status='active'`（一次 IN 查询，防 N+1）；
3. **关键字召回**：MySQL 结构化 + 关键字匹配：`WHERE user_id=? AND status='active' AND (subject LIKE ? OR content LIKE ?)`（中文子串 + 英文分词），必要时对候选集在应用层跑 BM25（`rank_bm25`），取 Top 20；**不依赖 MySQL FULLTEXT**，避免中文 ngram 配置差异；
4. **RRF 融合**：`reciprocal_rank_fusion({"vector": [...], "keyword": [...]}, top_k=MEMORY_RECALL_TOP_K)`，并用 `confidence` 与时间衰减做加权：`score = rrf_score × (0.5 + 0.5×confidence) × decay(age)`；
5. **Top K 记忆窗口**：`MEMORY_WINDOW_TOKENS=1500`（对应现在 `max_injection_tokens`），按融合分排序截断到 token 预算，组装成 `<user-memory>` 片段注入 `background_knowledge`（沿用现有 `format_for_injection` 输出格式）；
6. **兜底**：向量库不可用 → 仅关键字召回；两者都空 → 用「写作画像」结构化字段（偏好风格/长度/受众）拼最简片段。

> 召回发生在 `_researcher_node` 之前（现在 `generator.py:414` 的注入点），按 `task_id` 缓存到 state，整个任务内只算一次；`vb:mem:vec:<hash>` 60 秒缓存吸收同一用户连发多个任务的重复查询。

### 2.8.5 一致性与并发

- 用户记忆读多写少：`UPDATE user_memories SET version=version+1 ... WHERE user_id=? AND version=?` 乐观锁，冲突重试 3 次；
- 同一用户并发写入（多 Worker）用 Redis 短锁 `SET vb:lock:mem:<uid> <token> NX PX 10000`，拿不到锁则退化为「只写事实行、画像更新稍后重试」；
- Redis 缓存失效用「版本号」而非单纯 DEL：`vb:mem:<uid>` 的值里带 `version`，读时若 `version` 落后则回源（避免 DEL 与并发读之间的窗口读到旧值）。

> 为什么长期记忆必须 MySQL + 向量库两份而不是只放向量库：向量库没有事务、没有按字段查询、原文存里面难以审计与编辑（用户要能删/改自己的记忆）；反过来只放 MySQL 又失去语义召回。两者职责不同，靠 Outbox 保证最终一致，靠「向量只返回 ID、原文永远从 MySQL 取」保证正确性。

---

## 2.9 通知能力：Outbox 模式

### 现状（已定位的问题）

- 通知只有一条真实链路：**飞书**。`routes/feishu_routes.py` 的 `_send_feishu_message/_send_card/_reply_card` 直接 `requests.post` 到飞书 API，**无重试、无落库、无幂等**；失败仅 `logger.error`。
- 「任务完成通知」是**轮询线程**：`_start_progress_watcher()` 在 API 进程里起 `threading.Thread` 每 5 秒轮询 `TaskManager.get_task(task_id)`，完成时发卡片。问题：
  1. 线程活在**接收 webhook 的那个 API 进程**里 → 多进程部署下，任务可能被另一进程执行，轮询读不到状态；进程重启线程消失，**通知永久丢失**；
  2. 飞书 API 调用中途失败（超时/限流/网络）直接丢；
  3. `PublishPipeline._notify` 只是 `logger.info` 占位，没有真正通知；`notify_on_complete/notify_channel` 字段未落地。
- 没有「通知记录」表，无法重试、无法审计、无法用户查询「我该收到什么」。

### 方案：Transactional Outbox（MySQL）+ 独立分发器

```
业务事务（Worker 完成任务 / 任务失败 / 定时触发）
  └─ 同一事务写：task 状态终态 + notification_outbox 行(status=pending)
       └─ commit
分发器（Worker 内后台协程 或 独立 notifier 进程）
  └─ SELECT ... WHERE status=pending AND next_retry_at<=now ORDER BY id LIMIT n FOR UPDATE SKIP LOCKED
       ├─ 标记 sending（lease）→ 调 provider（飞书/Webhook）
       ├─ 成功: status=sent, sent_at
       ├─ 可重试失败: status=pending, attempts+1, next_retry_at=指数退避（30s/2m/10m/1h…，上限 N 次）
       └─ 永久失败/超上限: status=dead + last_error（告警，人工可重放）
```

`notification_outbox` 表（MySQL）：
`id, kind(feishu_card|feishu_text|webhook), target(chat_id/open_id/url), template, payload_json, task_id, dedupe_key UNIQUE, status(pending/sending/sent/dead), attempts, max_attempts, next_retry_at, lease_owner, lease_expires_at, last_error, created_at, sent_at`

关键点：
1. **与任务状态同事务**：任务完成落 `completed` 时，在**同一 MySQL 事务**插入 outbox 行 → 不会出现「任务完成了但通知没入队」。这也顺带修掉「轮询线程丢失」的问题：不再依赖内存态和进程。
2. **幂等**：`dedupe_key = hash(task_id + kind + stage)`（如 `task:<id>:completed:feishu:<chat>`），唯一索引防止 Worker 重试/多进程并发时重复发。
3. **飞书发送统一走 Outbox**：`_send_card` 等改为「写 outbox（若在任务上下文）」或「分发器内部真正发送」；**直接同步发送仅保留 webhook 回复**（回复必须及时，且失败可接受）。
4. **进度推送**：不再用「API 进程内轮询线程」；改为 Worker 在阶段变更时（限频，例如每阶段一次 + 最小间隔 60s）写 `kind=feishu_progress` outbox 行，分发器发送。既跨进程又不会洪泛。
5. **可观测**：`GET /api/notifications/outbox?status=dead` 给运维重放；`POST /api/notifications/outbox/<id>/retry` 手动重发；Dashboard 展示「待发/失败」计数。
6. **多分发器**：`SKIP LOCKED` + lease 保证同一行只被一个分发器处理；分发器可以是 Worker 内协程（默认）或独立 `notifier.py` 进程（大流量时拆分）。
7. **本地开发/SQLite 回退**：SQLite 模式用单进程分发器 + 表级锁模拟（`BEGIN IMMEDIATE`），或直接退化为现有同步发送并打日志「outbox 未启用」。

> 现有 `PublishPipeline._notify` 与 `notify_on_complete` 字段接到 outbox：质检/发布完成后写 `kind=webhook` 或飞书通知行，真正生效。

---

## 2.10 会话归档：热 / 温 / 冷分层

### 现状

- 所有数据平铺在 SQLite 的同一批表里：`history_records`（含 `markdown_content`、`outline`、`citations`、`xhs_image_urls` 等大字段）、`documents`（`markdown_content` + `embedding`）、`knowledge_chunks`（**每块 embedding 以 JSON 文本存库**，单块约 5–15KB，是最大膨胀源）、`document_images`（`image_embedding`）、`books` / `book_chapters`。
- `list_history*` 查询已经只选轻列、不取正文；`get_history` 才读全量。这一点对分层很有利。
- 没有归档、没有保留策略、没有清理脚本；`task_queue` / `execution_history` 只增不减。`backend/outputs/`、`backend/uploads/` 是本地文件（git 忽略），容器重建即丢。
- 已有的 `services/oss_service.py` 支持 `upload_bytes` / `upload_file` / `delete_file`，可直接做冷存储（对象存储）。

### 分层与保留策略（草案，均可配置）

| 层 | 时间窗 | 内容 | 存储 | 访问 |
| --- | --- | --- | --- | --- |
| **热** | 0–7 天（`ARCHIVE_HOT_DAYS=7`） | 最近 `history_records` 轻列 + 正文、`task_queue` 近 N 天、`tool_calls` 近 7 天、`checkpoints`、`notification_outbox`、`execution_history` 近 30 天、`vb:stream:*` | MySQL 主库（+ Redis） | 正常查询 |
| **温** | 7–90 天（`ARCHIVE_WARM_DAYS=90`） | `history_records` 保留轻列（id/topic/created_at/计数/封面 URL），**大字段置空并写 `archive_uri`**；`documents`/`knowledge_chunks`/`document_images` 的 embedding 若关闭 RAG 检索则归档，否则保留（RAG 依赖它们） | MySQL 主库；大字段 JSONL.gz → 对象存储 / 归档目录 | 详情页「按需回读」：`get_history` 发现 `archived_at IS NOT NULL` 时从 `archive_uri` 拉回并缓存到 Redis 15 分钟 |
| **冷** | > 90 天（`ARCHIVE_COLD_DAYS=90`） | 整条历史记录 + 关联 `execution_history`、`tool_calls`、`notification_outbox` 打包为 `history/<yyyy>/<yyyy-mm>.jsonl.gz`（每月一个归档文件，含校验和清单） | 对象存储（OSS）或 `ARCHIVE_DIR` 本地目录；MySQL 仅保留 `archived_at, archive_uri` 两列索引 | 后台按需回读，慢查询；不参与列表默认查询 |
| **过期删除** | `ARCHIVE_RETENTION_DAYS=365`（可配 0=永不） | 冷数据超过保留期后按清单删除对象 | 对象存储生命周期规则 | — |

**归档任务**（Worker 内的定时 Job，默认每天 `03:30`，`ARCHIVE_CRON=30 3 * * *`，或在 `CronScheduler` 注册一个系统任务）：
1. `SELECT id FROM history_records WHERE created_at < now - HOT_DAYS AND archived_at IS NULL LIMIT 500`（按主键分页，不锁大表）；
2. 逐条导出 `history_records` 整行 + 关联 `book_chapters` 引用（books 只保留引用不归档书本身）+ `task_queue`/`execution_history`/`tool_calls`/`notification_outbox`（按 `task_id`）；
3. 写 `archive_uri`（对象存储路径或本地 `ARCHIVE_DIR` 路径）、`storage_tier='warm'`→`'cold'`；`UPDATE ... SET markdown_content=NULL, outline=NULL, citations=NULL, xhs_image_urls=NULL, archived_at=now, archive_uri=? WHERE id=? AND archived_at IS NULL`（乐观锁，可重入）；
4. 更新 `history_records` 关联的 `book_chapters` 不动（只引用 `blog_id`，正文回读时按需拉取）；
5. 写审计日志 `archive_runs`（run_id, window_start, window_end, exported_count, uri, checksum, error）；失败不删除源数据，可重跑（幂等：按 `archived_at IS NULL` 过滤）。
6. 清理：`checkpoints` 保留任务完成后 30 天；`tool_calls` 90 天；`execution_history` 180 天；`task_queue` 终态 90 天后归档删除；`outputs/` 本地文件与对应记录一起归档/删除（或留最近 30 天）。

**查询改造**（小）：`get_history` / `list_history_by_type` 读取层统一走 `HistoryRepository` 小封装：
- 列表：只读轻列（现状已如此）+ 增加 `storage_tier` 列展示「已归档」标签；
- 详情：若 `archive_uri` 非空，`ArchiveStore.fetch(uri)` 回读到 dict（本地文件直读 / OSS `get_object`）并写 Redis 缓存 `vb:archive:<history_id>` TTL 900s；
- 删除：先删归档对象再删行（或留墓碑）。

**RAG 与归档的边界**：`documents` / `knowledge_chunks` 的 embedding 是 RAG 检索依赖，不能随历史记录一起清掉；它们按「文档最后被引用的时间」单独评估（`DOCUMENT_ARCHIVE_DAYS`），只有长期未被检索的文档才归档其 embedding 并标记 `vector_archived=1`，检索时跳过这些文档（或在 `retrieval` 里按需回读重建）。

> 备注：目前 `backend/data/` 与 `backend/outputs/` 都在 `.gitignore` 中，冷存储默认走本地目录（`ARCHIVE_DIR=backend/archive`），配置了 `OSS_*` 环境变量时自动切换到 OSS；两者共用 `ArchiveStore` 接口（`put/get/delete/list_checksum`），后续可换 S3/MinIO。

---

## 2.11 接入 ModelGuard：以插件类方式挂载

### 结论

可以直接接入，且 **不需要改 Agent/工作流代码**。ModelGuard 已对外提供 OpenAI 兼容网关 `/v1`（`Authorization: Bearer mg_...`）、`X-ModelGuard-Session` / `X-ModelGuard-App` / `X-ModelGuard-User` 请求头、ToolGate `/api/tool-gate/check` 与 `/api/tool-gate/executions`、审计事件 `/api/audit/events`、以及 LiteLLM 回调上报 `/api/integrations/litellm/logs`。vibe-blog 的 `LLMService` 本来就是用 `OPENAI_API_BASE` + `OPENAI_API_KEY` 构造 `ChatOpenAI`（`services/llm_service.py:141-190`），所以「插件」= 一个**自包含的适配层**，把 ①模型调用 ②工具调用 ③任务事件 三类出口接到 ModelGuard，默认关闭（不配环境变量时零行为变化）。

### 插件形态（`backend/integrations/modelguard/`）

```text
backend/integrations/modelguard/
├── __init__.py          # 导出 ModelGuardPlugin / get_modelguard_plugin()
├── plugin.py            # ModelGuardPlugin 类（见下）
├── llm.py               # 给 LLMService 的 model/client 构造钩子（base_url、key、动态会话头）
├── toolgate.py          # ToolGate check/executions 调用（init/session/agent 上下文）
├── events.py            # 审计事件上报（task.started/finished、tool.call、sandbox.snapshot）
└── config.py            # 环境变量解析：MODELGUARD_*（默认 Enabled=false）
```

```python
class ModelGuardPlugin:
    """vibe-blog 的 ModelGuard 插件（默认 no-op；MODELGUARD_ENABLED=true 时启用）。

    钩子点（都走 try/except + 超时，失败 fail-open，不阻断生成）：
      - llm_client_kwargs(model_name) -> {base_url, api_key, default_headers_factory}
      - before_tool_call(tool, args, node, task_id) -> decision (allow|deny|require_approval)
      - after_tool_call(tool, args, result, status, task_id, decision) -> receipt
      - emit_event(task_id, type, payload) -> POST /api/audit/events
      - session_id_for(task_id) -> "vb_<task_id>"（网关 Trace、ToolGate、审计事件统一）
    """
```

**接入点（最小改动）**：

| 出口 | 现有位置 | 插件做法 |
| --- | --- | --- |
| 模型调用 | `services/llm_service.py::_create_chat_model`、`invoke`（`chat/chat_stream/chat_with_image`） | 插件启用时把 `base_url` 换成 `MODELGUARD_BASE_URL`（如 `http://<mg>:8000/v1`）、`api_key` 换成 `mg_` 网关密钥；用 `httpx.Client(event_hooks={"request": ...})` 在**每次请求时**从 `contextvars` 取当前 `task_id` 注入 `X-ModelGuard-Session: vb_<task_id>`、`X-ModelGuard-App: vibe-blog`、`X-ModelGuard-User`（来自任务/用户）；无需每任务新建客户端，线程池/流式都兼容。 |
| 非网关直连（可选） | 若用户坚持不把请求过网关（例如只想「旁路观测」） | 插件走 `callback` 模式：在 `resilient_chat` 前后采集 `messages/response/usage/latency/error`，以 LiteLLM `StandardLoggingPayload` 兼容格式 POST `/api/integrations/litellm/logs`（`source=litellm` Trace）；推荐仍用 `gateway` 模式（有 DLP、ToolGate 网关侧预评估、统一计费/成本、Prompt/Skill 注入能力） |
| 工具调用 | `services/blog_generator/tools/*`（搜索/爬取）与 `agents/researcher.py` 的 `search_service.search`、`tool_enhanced_llm.chat_with_tools` 的工具 handler | `ToolRegistry` 统一在 `execute()` 外包一层 `plugin.before_tool_call/after_tool_call`：`tool` 名用 `search:zhipu`、`crawl:jina` 等；`session_id=vb_<task_id>`，`agent=vibe-blog/<node>`；`MODELGUARD_TOOL_GATE_MODE=observe`（只记录）或 `enforce`（deny 时直接返回失败/跳过该工具并写审计） |
| 任务事件 | `TaskManager.send_event`（阶段/完成/失败）与 `BlogService._run_generation` 收尾 | 插件在 `complete`/`error`/`cancelled` 时上报 `POST /api/audit/events`（`type=agent.task_completed/failed/cancelled`，`session_id=vb_<task_id>`，`agent="vibe-blog"`，`detail={topic, word_count, duration_ms, error}`），ModelGuard 审计会话即可看到任务时间线 |
| 沙箱（可选） | Worker 容器 | 容器加标签 `modelguard.session=vb_<task_id>` 或运行 `sandbox_inventory.py` 的 `--session-id`；不是必选 |
| 调用链导出（可选） | `TRACE_ENABLED=true` 现有 Langfuse 装饰器 | 若 ModelGuard 已配置 Langfuse/OTLP 导出，网关 Trace 自带导出，无需 vibe-blog 再挂 Langfuse；两者可并存 |

**会话关联**：统一 `session_id = "vb_" + task_id`。这样 ModelGuard 控制台的 **Runtime audit → 会话页**能看到：该任务的模型调用 Trace（`source=gateway`，`session_id` 命中）、ToolGate 决策与执行回执（`session_id` 命中）、审计事件（任务完成/失败/工具调用）、以及可选的沙箱快照。即「直接进行我们平台的监控」——用户侧只需在 ModelGuard 里打开会话 `vb_<task_id>`，或 `GET /api/audit/sessions/vb_<task_id>` / `/api/tool-gate/decisions?session_id=...`。

**开关与回退**：

```dotenv
MODELGUARD_ENABLED=false              # 总开关；false 时插件全 no-op
MODELGUARD_MODE=gateway               # gateway | callback
MODELGUARD_BASE_URL=http://127.0.0.1:8000
MODELGUARD_API_KEY=mg_xxx
MODELGUARD_APP=vibe-blog
MODELGUARD_TOOL_GATE_MODE=observe     # off | observe | enforce
MODELGUARD_AUDIT_EVENTS=true
MODELGUARD_TIMEOUT_SECONDS=3
MODELGUARD_FAIL_OPEN=true             # ModelGuard 不可达时不阻断生成
```

- **不启用**（默认）：`LLMService` 行为完全不变，所有现有测试零影响。
- **启用**：模型调用走 ModelGuard 网关；每个任务在 ModelGuard 有独立 session；工具调用与任务事件经 ToolGate/审计接口上报。插件所有外部调用都带 `MODELGUARD_TIMEOUT_SECONDS` 超时，失败按 `FAIL_OPEN` 降级并记录警告，不让监控链路拖垮生成。
- 额外收益：ModelGuard 已有 Prompt/Skill 版本治理，网关支持 `X-ModelGuard-Prompt` / `X-ModelGuard-Skill` 请求头——vibe-blog 的 Jinja prompt 可逐步迁移到 ModelGuard 做灰度与 A/B（本期只预留接缝，不实施）。
- **验证方式**：本地已可用 ModelGuard（`D:\Project\ModelGuard`）的 mock 模型或 `zyuncs` Provider 跑 `POST /api/integrations/checks/openhands` 同款冒烟；启用插件后提交一个 `target_length=mini` 任务，断言 ModelGuard `GET /api/audit/sessions/vb_<task_id>` 出现 Traces + ToolGate 决策 + 任务完成事件。

---

## 2.12 Redis 与 MySQL 的同步关系（各模块口径）

这个问题要按「数据的主副本在谁那里」分别回答，统一原则是：**MySQL 是权威持久层；Redis 只做副作用/缓存/协调，绝不成为唯一副本**；Redis 里的一切都可以从 MySQL 重建。

| 数据 | 权威（写入口） | Redis 中的副本 | 同步方式 | 不一致时 |
| --- | --- | --- | --- | --- |
| 任务状态 `task_queue` | **MySQL**（状态机唯一权威） | 不放权威副本；仅 `vb:queue:*` 存待执行 **task_id** | API 入队先写 MySQL 行（`queued`）再 `XADD`；Worker 认领/完成先 `UPDATE ... WHERE status IN (...)` 再 `XADD` 事件 | Redis 丢消息：`vb:queue` 里还有 `queued` 行 → 恢复任务扫 MySQL `status='queued' AND created_at < now-N` 重新 `XADD`（幂等键 = task_id，消费端按任务行乐观锁去重） |
| SSE 事件 `vb:stream:<task_id>` | **Redis Stream**（短时事实） | 权威就是 Redis 自身 | Worker `XADD`；事件是「状态变更广播」，非状态本身 | 流过期/丢失 → 客户端重连时用 `GET /api/tasks/<id>` 读 MySQL 最新状态兜底（2.7） |
| 用户记忆 | **MySQL**（`user_memories`/`memory_facts`） | 读缓存 `vb:mem:<uid>`（TTL 300s，值带 `version`）+ 召回缓存 `vb:mem:vec:*`（TTL 60s） | **Cache-Aside**：读时缓存 miss/版本落后 → 查 MySQL 回填；写时先提交 MySQL 事务 → `DEL`/覆盖缓存键（用版本号防旧值回写） | 缓存脏 → 下次读发现 `version` 落后即回源；删缓存失败不影响正确性（TTL 兜底） |
| 记忆向量索引（Chroma） | MySQL + **`memory_vector_outbox`** | Chroma 集合（不是 Redis） | 与业务同事务写 outbox → vector sync worker 消费 → upsert/delete → 标 `sent`；失败重试、超限 `dead` | 向量库落后 → 召回可能少几条；`memory_vector_outbox` 重放或 `reindex_memory_vectors.py` 全量重建 |
| 通知 `notification_outbox` | **MySQL** | 无（分发器直接读 MySQL `SKIP LOCKED`） | 与任务终态同事务入队；分发器认领→发送→回写状态 | 分发器崩溃 → lease 过期后被重新认领（dedupe_key 保幂等） |
| 分布式限流 | **Redis**（计数事实） | 无 | Lua 令牌桶原子更新 | Redis 不可用 → 503 快速失败（不做无 Redis 降级） |
| Cron 选主 | **Redis**（租约） | 无 | `SET vb:cron:leader NX PX 30000` + 续期 | 主实例挂 → 租约过期，其他 Worker 抢主（选主本身不需要 MySQL 同步） |
| 归档 | **MySQL**（元数据）+ 对象存储（冷数据） | `vb:archive:<id>` 回读缓存（TTL 900s） | 先写归档→校验→再 UPDATE 元数据；缓存只读不写回 | 缓存旧 → 按 `archived_at` 判断，DELETE 即可 |
| 对话式写作会话 / 文档 / 历史记录 | MySQL（`writing_sessions`、`documents`、`history_records`…） | 不在 Redis 缓存（现状直接查库，QPS 低） | — | — |

**跨存储一致性通用手段（按优先级）**：

1. **Outbox 模式**（写业务数据与「要做的副作用」同事务）：用于「MySQL 事务 → 外部副作用」的场合——通知发送（飞书）、向量索引更新、记忆抽取后的向量 upsert；分发器 `FOR UPDATE SKIP LOCKED` + 租约 + 幂等键。
2. **Cache-Aside + 版本号**：用于「MySQL 权威 + Redis 读缓存」的场合——用户记忆；缓存值带 `version`，写入提交后覆盖新版本（而不是只 `DEL`，避免并发读把旧值回填）。
3. **先库后队（入队前落库）**：队列消息只携带 ID，不携带状态；消费者用 ID 回库认领（乐观锁），重复消息被 `WHERE status='queued'` 过滤掉。Redis 不是「消息内容」的权威，只起「唤醒」作用。
4. **周期性对账/修复 Job**（低频，兜底）：① 重发 `status='queued'` 超时未认领的任务；② 重放 `memory_vector_outbox` 中 `pending/dead`；③ 清理 `vb:stream:*` 孤儿键（任务已终态且超 TTL）；④ 对比 `memory_facts` 与 Chroma 点数（只告警不自动删）。

**明确不做的事**：不试图让 Redis 与 MySQL 在每笔写上都强一致（分布式事务成本高且没必要）；不把 Redis 当任务状态的权威源（否则 Redis 重启/RDB 丢失会丢状态）；不做「MySQL 触发器 → Redis」的数据库侧同步（触发器难以测试且增加库负担）。

---

## 2.13 多用户隔离：身份、归属、配额

### 现状（代码级）

| 事实 | 影响 |
| --- | --- |
| **几乎没有真正的身份体系**：只有 `chat_routes._get_user_id()` 从 `X-User-Id` 头或 JSON body 取一个字符串当 `user_id`（`chat_routes.py:22`），飞书侧用 `open_id` 传入同一个头；没有登录、没有 token、没有 `users` 表。任何人带任意 `X-User-Id` 都能读写别人的写作会话。 | 多用户不隔离 |
| `writing_sessions` 有 `user_id` 列并做了过滤；**但** `history_records`、`documents`、`books`、`task_queue`、`execution_history` 全部**没有 `user_id` 归属**（`history_records` 无 `user_id` 列，`GET /api/history` 返回所有人的记录）。 | 历史/文档/书籍/任务全站共享 |
| 记忆 `MemoryStorage(user_id)` 有用户隔离，但当前调用点硬编码 `user_id='default'`（`blog_service.py:1235`）。 | 记忆实际只有一份 |
| `_task_manager` / `TaskManager` 单例的 `tasks`/`queues` 无归属检查；`GET /api/tasks/<id>`、SSE `/api/tasks/<id>/stream`、`DELETE /api/queue/tasks/<id>` 只凭 `task_id`（8 位随机/时间戳，可枚举）。 | 知道 ID 就能看/取消别人的任务 |
| `outputs/` 静态目录 `/outputs/images/<filename>` 无鉴权直接可读。 | 图片 URL 泄露即可访问 |
| 限流是全局单例（`GlobalRateLimiter`），不按用户区分；`LLM_MIN_REQUEST_INTERVAL` 全站共享；任务队列并发 `max_concurrent=2` 不分用户。 | 一个用户能打满全站 |
| 飞书侧 `_user_sessions` 是进程内存 dict，按 `open_id`/`chat_id` 隔离，但多进程下各进程不共享。 | 多进程下飞书会话状态丢失 |
| 定时任务 `cron_jobs` 有 `user_id` 列但路由层不校验归属。 | 同上 |

### 方案

**身份与归属（先立最小骨架，再逐表补 `owner_id`）**

1. **身份来源统一为一个可扩展的 `UserContext`**（`backend/services/auth/context.py`）：
   - `X-User-Id`（现状，飞书桥接 / 内部调用）+ 新增 `Authorization: Bearer <session_token>`（登录态）；两者都存在时以 token 为准；
   - 本期**不发完整注册登录系统**（避免范围膨胀），只做「可信主体识别」：无 token 时退回 `X-User-Id`（本地/内网模式，行为同现状）；有 `USER_AUTH_REQUIRED=true` 时无 token 直接 401；
   - `UserContext = {user_id, display_name?, roles?, tier, workspace_id?}`，由依赖注入进所有路由（Flask `g.user`）。
2. **归属列（阶段 A 的 MySQL DDL 里就加上）**：`history_records.user_id`、`documents.user_id`、`books.user_id`、`knowledge_chunks.user_id`（冗余，便于按用户过滤 RAG 知识）、`task_queue.user_id`（已有）、`execution_history.user_id`、`cron_jobs.user_id`（已有）、`writing_sessions.user_id`（已有）、`memory_facts.user_id`（已设计）、`tool_calls.user_id`、`notification_outbox.user_id`、`notification_user.user_id`（见下）。旧数据迁移时统一回填 `owner='legacy'`（或首次启动时的 `default` 用户），**不猜测归属**。
3. **读写路径强制归属过滤**（Repository 层统一做，而不是每个路由手写）：
   - `HistoryRepository.list/get/delete(user_id)`、`DocumentRepository.*`、`BookRepository.*`、`TaskRepository.*` 全部带 `WHERE user_id = :uid`；
   - 跨用户访问统一返回 **404（而不是 403）**，避免枚举存在性；
   - `GET /api/tasks/<id>`、`/api/tasks/<id>/stream`、`DELETE /api/queue/tasks/<id>`、`POST /api/tasks/<id>/resume` 校验 `task.user_id == g.user.user_id`；
   - `outputs/` 静态资源改为带签名的短时 URL（`/outputs/<path>?exp=...&sig=hmac(path+exp+uid)`）或由 API 代理检查归属后流式返回；`outputs/images/` 图片可保留公开（内容是生成的配图）但**私有文档图片**走签名。
4. **任务与 SSE 的归属**：`task_queue.user_id` 在入队时写入（现在 `blog_routes` 没传，要补 `user_id`）；SSE 端点在订阅前校验归属；事件流本身按 `task_id` 分键（已设计），**不需要**按用户分键。
5. **记忆按用户隔离**：`MemoryStorage(user_id)` → `user_memories(user_id PK)` + `memory_facts(user_id)` + Chroma metadata `where user_id=...`（2.8 已设计）；把 `blog_service.py:1235` 的硬编码 `'default'` 改为 `task.user_id`；`format_for_injection` 永远只查当前用户；
   - `scope=workspace|global` 的记忆（品牌语气等）是「共享只读」：写入仅管理员，读时合并进用户记忆窗口（带来源标记）。
6. **配额与公平**（Redis 计数 + 队列）：
   - 每用户并发上限 `USER_MAX_CONCURRENT_TASKS=2`（Redis 计数 `vb:user:<uid>:active`，入队/认领增减，超限入队时返回 429 或进低优先级排队）；
   - 每用户每日任务数 `USER_DAILY_TASK_LIMIT=50`（`vb:user:<uid>:daily:<yyyymmdd>` 计数，TTL 48h + MySQL `user_quota_usage` 落账）；
   - **公平调度**：单 Worker 的 `WORKER_CONCURRENCY` 线程池按用户轮询认领（每轮每个用户最多认领 1 个），避免一个大户塞满队列让其他用户饿死；实现上按 `task_queue.user_id` 在 Redis 队列里保持 FIFO，Worker 认领时检查「该用户当前活跃数 < 上限」；
   - 限流分两层：全局域限流（保护上游，2.4）+ 每用户限流（`RATE_LIMIT_PER_USER`，Redis key `vb:rl:user:<uid>:<domain>`，Lua 令牌桶）；
   - 配额表：`user_quotas(user_id PK, max_concurrent, daily_task_limit, daily_token_limit, tier)`，超限错误码 429/402 带 `Retry-After`。
7. **通知按用户**：`notification_outbox` 增加 `user_id` 与 `channel`（`feishu_chat_id` / `email` / `webhook`）；飞书 `chat_id` 与 `user_id` 的映射用 `user_channels(user_id, kind, address, verified, enabled)` 表（替代现在进程内的 `_user_sessions`）；用户只能看到/重放自己的通知；管理端看全部。
8. **飞书多用户**：`_user_sessions` 从进程内存移到 Redis hash `vb:feishu:user:<open_id>`（TTL 7 天）或 MySQL `chat_user_sessions`；`_poll_task_progress` 改为 Outbox 分发（2.9），不再依赖进程内线程。
9. **管理/运维角色**：`user_roles(user_id, role)`（`admin` / `user`）；admin 可跨用户查看（审计、重试 outbox、清死信），普通用户只能看自己；`/api/queue/*` 的管理视图、`/api/notifications/outbox` 等运维接口要求 `admin`。
10. **与本轮改造的衔接**：`user_id` 进入 `TaskManager` 的事件上下文（`contextvars`）→ Worker 内 `tool_calls`、`audit` 事件、`notification_outbox`、`memory_facts` 都能带上 `user_id`，ModelGuard 插件上报的 `X-ModelGuard-User` 也用它（2.11），这样 ModelGuard 侧按用户维度可查。

**不做的事（明确边界）**：本期不做 SSO/OAuth 登录、不做组织/团队多租户（`workspace_id` 预留字段）、不做行级安全（RLS）——因为栈是 MySQL + 手写 SQL，隔离靠「Repository 层统一 `WHERE user_id`」+ 代码评审 + 集成测试兜底；如果后续要多团队，再在 Repository 层加 `workspace_id` 过滤和 `user_workspaces` 表。

**测试要点**：用户 A 创建的任务/文档/历史/书籍/会话，用户 B 用同一套接口访问一律 404；SSE 订阅他人任务 404；配额超限 429；两用户并发提交各 2 任务，Worker 并发 4 时都按轮询被认领（无饿死）；记忆召回不串用户；通知只能看到自己的。

---

## 3. 实施分期

| 阶段 | 内容 | 交付物 | 回归保障 |
| --- | --- | --- | --- |
| **A. 存储适配** | 方言层 + 连接池；改造 4 处 SQLite 入口；MySQL DDL（含 `tool_calls`、`checkpoints`、`user_memories`/`memory_facts`/`memory_vector_outbox`、`notification_outbox`、`task_queue` 扩展列、`archive_runs` 与 `history_records.archived_at/archive_uri/storage_tier`）；数据迁移脚本（SQLite 库 + JSON 记忆） | `services/db/*`、`migrations/mysql/001_init.sql`、`scripts/migrate_sqlite_to_mysql.py`、`scripts/migrate_memory_json.py` | 现有全部后端测试仍跑 SQLite；新增 `test_db_dialect.py` 对两后端跑同一套 CRUD（MySQL 用 `DB_BACKEND=mysql` 才启用，CI 用 service container） |
| **B. 队列 / Worker / 工具与通知** | `services/queue_redis.py`；`backend/worker.py`；`TaskQueueManager` 双后端；生成路径入队；SSE 转发；取消/续传；resume 路由；Cron 选主；工具重试/参数校验/`tool_policy` 与 `tool_calls` 幂等；Outbox 表 + 分发器（替换飞书轮询线程） | 上述模块 + `docker/entrypoint-worker.sh` | `test_queue_redis.py`（真实 Redis）、`test_sse_relay.py`、`test_tool_idempotency.py`、`test_tool_validation.py`（表驱动非法参数）、`test_outbox.py`（崩溃后续发/幂等/dedupe）；本地模式旧测试全绿 |
| **C. API 并发化** | 常驻事件循环；`asyncio.run` 清理；分布式限流；gunicorn 参数 | `utils/async_runtime.py` 等 | 并发压测：N 路 `/api/blog/generate` + 跨进程 SSE 订阅，断言事件零丢失、限流生效 |
| **D. 部署与文档** | `docker-compose.yml` 加 `mysql`、`redis`、`worker`（可选 `notifier`）服务；`backend/.env.example` 新变量；README/`docs/` 更新；压测脚本与结果 | compose、文档、`scripts/load_test.py` | 端到端：compose 全栈起 → 10 并发任务 → 全部完成、SSE 任意进程可达、Worker 重启后 stuck 任务被接管、通知在进程 kill 后仍送达 |
| **E. 会话归档** | `services/archive/`（`ArchiveStore` 本地/OSS + `ArchiveService` 导出/清理/回读）；`get_history` 回读逻辑；每日归档 Job 注册到 Worker/CronScheduler；`archive_runs` 审计；本地 `outputs/` 同步清理 | 上述模块 + `scripts/archive_now.py`（手动触发、支持 `--dry-run`） | `test_archive.py`：热→温→冷、幂等重跑、回读、`list_history` 轻列、`book_chapters` 引用不悬空；含大字段表的体积前后对比 |
| **F. ModelGuard 插件** | `backend/integrations/modelguard/`（`ModelGuardPlugin` + 4 个接线点）；`LLMService`/`ToolRegistry`/`TaskManager` 的最小钩子；env 文档 | 上述模块 + `scripts/mg_smoke.py` | `test_modelguard_plugin.py`（mock HTTP 断言 header/session/ToolGate 调用）；默认关闭时旧测试全绿；启用后用本地 ModelGuard mock Provider 端到端验证 `vb_<task_id>` 会话可见 |
| **G. 记忆双写与混合召回** | `services/memory/`（`MemoryRepository` MySQL 实现 + Chroma 集合 + Outbox 同步器 + 抽取器 + 混合召回）；`MemoryStorage` 接口切换；抽取 prompt 模板；召回注入点改造 | 上述模块 + `scripts/reindex_memory_vectors.py`、`scripts/extract_memory_backfill.py` | `test_memory_store.py`（CRUD/版本乐观锁/双写 outbox 重放）、`test_memory_extract.py`（置信度/去重/合并/容量衰减）、`test_memory_recall.py`（向量+关键字+RRF/RRF 融合、原文回读、降级到仅关键字）；已有 `test_writing_session` 等不回归 |
| **H. 多用户隔离** | `services/auth/context.py`（`UserContext`，`X-User-Id` + 可选 Bearer token）；DDL 里所有业务表加 `user_id` 列并回填 `legacy`；Repository 层统一 `WHERE user_id`；路由 404 化；任务/SSE/resume/cancel 归属校验；`outputs/` 签名 URL；Redis `user_channels` + 飞书会话外移；`user_quotas` 表 + 每用户并发/日配额（Redis 计数）；公平调度；`user_roles`（admin/user）；`blog_service.py:1235` 硬编码 `'default'` 改真实 `user_id` | 上述模块 + `migrations/mysql/002_user_ownership.sql` + `scripts/backfill_user_legacy.py` | `test_user_isolation.py`（A 建 B 访问全 404：任务/SSE/流/历史/文档/书籍/会话/记忆/通知）、`test_user_quota.py`（并发上限 429、公平认领无饿死）、`test_outputs_signed_url.py`；`USER_AUTH_REQUIRED=false` 时旧测试全绿 |

依赖关系：B 依赖 A 中的表结构；C 可与 B 并行；E 依赖 A（表列）和 B（Worker/Cron 调度入口）；F 依赖 B（Worker 上下文里的 `task_id` contextvar 在任务线程内可用，A 不必先做）；G 依赖 A（表与方言层）和 B（Worker 内的后处理队列/Outbox 分发器），可在 F 之后或并行；**H 依赖 A（表列）与 B（队列的 user_id 认领），但 `user_id` 列必须在 A 的 DDL 里就加上，否则后面改表代价大**；D 收尾。

> 优先级建议：A → B → C → G → H（多用户隔离，越早越好因为 `user_id` 列要在 A 就加好）→ E → F → D；如果只想先解决「并发跑起来」，可以先 A+B+C+D，G/H/E/F 分后续迭代（但 A 的 DDL 建议一次性把 `user_id` 列加上）。

### 新环境变量（草案）

```dotenv
# 存储
DB_BACKEND=sqlite                 # sqlite | mysql
DATABASE_URL=mysql+pymysql://vb:vbpass@127.0.0.1:3306/vibe_blog?charset=utf8mb4
DB_POOL_SIZE=10

# 队列
QUEUE_BACKEND=local               # local | redis
REDIS_URL=redis://127.0.0.1:6379/0
WORKER_CONCURRENCY=4
WORKER_LEASE_SECONDS=90
WORKER_MAX_ATTEMPTS=3
WORKER_GRACEFUL_SHUTDOWN_SECONDS=300
SSE_STREAM_TTL_SECONDS=1800

# API
API_WORKERS=4
API_THREADS=16
RATE_LIMIT_BACKEND=redis          # local | redis（默认 local：进程内限流）

# 归档（热/温/冷）
ARCHIVE_ENABLED=false             # 默认关闭；false 时无行为变化
ARCHIVE_HOT_DAYS=7
ARCHIVE_COLD_DAYS=90
ARCHIVE_RETENTION_DAYS=365        # 0=永不删除
ARCHIVE_CRON=30 3 * * *           # 每日 03:30
ARCHIVE_DIR=backend/archive       # 未配置 OSS_* 时的本地冷存储目录
ARCHIVE_OSS_PREFIX=archive/       # 配置了 OSS_* 时自动切到 OSS（复用 oss_service）
ARCHIVE_BATCH_SIZE=500
DOCUMENT_ARCHIVE_DAYS=180         # 长期未被检索的文档才归档 embedding

# ModelGuard 插件
MODELGUARD_ENABLED=false          # 总开关；false 时全 no-op
MODELGUARD_MODE=gateway           # gateway | callback
MODELGUARD_BASE_URL=http://127.0.0.1:8000
MODELGUARD_API_KEY=mg_xxx
MODELGUARD_APP=vibe-blog
MODELGUARD_TOOL_GATE_MODE=observe # off | observe | enforce
MODELGUARD_AUDIT_EVENTS=true
MODELGUARD_TIMEOUT_SECONDS=3
MODELGUARD_FAIL_OPEN=true

# 记忆（双写 + 混合召回）
MEMORY_ENABLED=true               # 默认 false 保持现状；开启后走 MySQL+Chroma
MEMORY_MIN_CONFIDENCE=0.7
MEMORY_MERGE_SIMILARITY=0.92
MEMORY_MAX_FACTS=200
MEMORY_HALF_LIFE_DAYS=90
MEMORY_VECTOR_TOP_K=20
MEMORY_KEYWORD_TOP_K=20
MEMORY_RECALL_TOP_K=8
MEMORY_WINDOW_TOKENS=1500
MEMORY_CACHE_TTL_SECONDS=300
MEMORY_VECTOR_COLLECTION=memory_facts

# 多用户
USER_AUTH_REQUIRED=false           # true 时无 token 401；false 时沿用 X-User-Id
USER_MAX_CONCURRENT_TASKS=2
USER_DAILY_TASK_LIMIT=50
USER_DAILY_TOKEN_LIMIT=2000000
RATE_LIMIT_PER_USER=true
OUTPUTS_SIGNED_URL=true
OUTPUTS_URL_TTL_SECONDS=3600
```

---

## 4. 风险与边界

| 风险 | 说明 | 对策 |
| --- | --- | --- |
| SQLite 方言差异 | `PRAGMA`、`INSERT OR REPLACE`、`AUTOINCREMENT`、视图、`fetchone()[0]` | 全部收敛到方言层，逐句单测；DDL 转换后人工校对 |
| SSE 线程占用 | gunicorn `gthread` 每个 SSE 占一个线程 | 文档化换算 + 压测给出上限；后续可换 gevent/异步网关 |
| 交互式中断跨进程 | 内存态 `_interrupted_tasks` + `MemorySaver` | Worker 亲和 + TTL + 409 降级（本期方案），后续可换 Redis checkpointer；检查点已建议落 MySQL（`langgraph-checkpoint-mysql` 存在，3.0.0 可用） |
| 任务重复执行 | Redis 至少一次投递 | 任务行乐观锁 + `attempts` + `tool_calls` 幂等 + 幂等落库（`history_id` 由 task 派生） |
| Redis 不可用 | 队列/事件全挂 | `/health` 503 + API 入队 503 快速失败；不做「无 Redis 静默降级到本地队列」（跨进程会丢事件） |
| 大对象塞 Redis | 事件里含全文 markdown（`complete` 事件） | Stream 只放事件摘要，大字段走 MySQL；或 `MAXLEN` + 截断 |
| 迁移数据 | 生产已有 SQLite 数据 | 迁移脚本逐表校验行数/抽样字段相等，保留源库不删 |
| 通知重复/漏发 | Outbox 至少一次 + 重试 | `dedupe_key` 唯一索引 + 发送前检查 `status=sending` 租约；飞书 API 返回非 0 码视为可重试；超限进 `dead` 不自动删 |
| 归档误删 | 大字段置空不可逆 | 先写归档→校验 checksum→再 UPDATE 置空（两阶段）；`ARCHIVE_RETENTION_DAYS=0` 可禁用删除；保留 `archive_runs` 审计 |
| 回读延迟 | 冷数据回读依赖对象存储 | Redis 缓存 15 分钟 + 回读超时 10s 降级返回「内容已归档，稍后重试」；列表页不受影响 |
| 插件拖慢生成 | ModelGuard 不可达或慢 | 全部外部调用 3s 超时 + `FAIL_OPEN=true`（默认）降级；`enforce` 模式才阻断 |
| 插件与 Langfuse 双写 | 现有 `TRACE_ENABLED` | 默认关闭后互不影响；启用 ModelGuard 网关时建议把 Langfuse 交给 ModelGuard OTLP 导出，避免双份 |
| 回调上报与网关重复 | 若同时 gateway + callback 两个模式都开 | 配置二选一；文档明确 `MODELGUARD_MODE` 单值 |
| 记忆双写不一致 | MySQL 提交后 Chroma 写入失败 / 进程崩溃 | `memory_vector_outbox` 同事务入队 + 分发器重试 + 全量 `reindex_memory_vectors.py`；召回只返回 ID、原文永远从 MySQL 读，漂移最多少几条不会错 |
| 记忆抽取噪声 | LLM 抽出错误/重复事实污染画像 | 置信度阈值 + `candidate` 待审 + `content_hash` 去重 + 相似度合并 + 容量/时间衰减；抽取写 `memory_extract_runs` 可审计、可回滚（按 `source_task_id` 删） |
| Redis 缓存与 MySQL 版本漂移 | 写入后 DEL 失败或并发读回填旧值 | 缓存值带 `version`，读时比对落后即回源；写后覆盖新版本而非只 DEL；TTL 300s 兜底 |
| 工具参数校验绕过 | 只校验 schema 不校验业务语义（SSRF/超长 query） | schema + 业务规则两层；SSRF 黑名单（内网/元数据/非 http）；校验失败写 `tool_calls.status='rejected'` 且不外呼；表驱动测试 |
| 工具必调导致任务失败 | `required` 工具上游全挂 | `required` 只约束「至少成功一次」，全部失败时按 `fail-closed` 走任务重试而非直接 failed；重试次数与退避可配 |
| 多用户越权访问 | 历史/文档/书籍/任务/SSE/输出图未带归属 | Repository 层统一 `WHERE user_id`；跨用户一律 404；任务/SSE/resume/cancel 归属校验；`outputs/` 签名 URL；集成测试覆盖 A 建 B 访 |
| 旧数据归属 | 没有 `user_id` 的历史数据 | 迁移统一回填 `legacy`（不猜测）；`legacy` 数据仅 admin 可见，或启动时由管理员指定归属再转移 |
| 用户配额误伤 | 单用户并发上限过低导致正常使用被 429 | 配额按 `tier` 配置（`user_quotas`），默认值可调；429 返回 `Retry-After` 与当前占用；管理端可临时提额 |
| 飞书多用户会话 | `_user_sessions` 进程内存，多进程共享不到 | 外移 Redis hash `vb:feishu:user:<open_id>`（TTL 7 天）或 MySQL 表；通知走 Outbox 分发，不再用进程内轮询线程 |

## 5. 验收标准（方案确认后据此写测试）

1. `API_WORKERS=4` 下，任意 API 进程重启不影响进行中任务的 SSE（客户端自动重连后从 `Last-Event-ID` 续传，事件不丢）。
2. 同时提交 20 个生成任务，单 Worker 并发 4：排队可见、进度正确、无 `database is locked`、上游 LLM 请求速率不超过配置。
3. `kill -9` Worker：pending 任务在租约过期后被其他 Worker 接管并完成（或达最大重试后标记失败并释放）；重跑时已完成的工具调用命中 `tool_calls` 幂等，不重复请求外部 API。
4. 定时任务在 2 个 Worker 实例下只由一个执行（选主生效）。
5. 任务完成瞬间 kill 掉通知分发器：重启后 outbox 的 `pending/sending` 行被重新投递，最终飞书收到且只收到 1 条通知（`dedupe_key` 生效）；永久失败进 `dead` 可在控制台/接口重放。
6. 归档：构造 100 天前的历史记录（含 markdown/outline/citations）→ 归档任务跑完后 `history_records` 大字段为空、`archive_uri` 有值、`archive_runs` 有记录；`GET /api/history/<id>` 能回读完整正文；`GET /api/history` 列表不含大字段；重复跑归档任务不重复导出；`book_chapters` 引用仍可解析。
7. 长期记忆-存储：两个 Worker 并发更新同一用户记忆，最终 `memory_facts` 无丢失、`user_memories.version` 单调递增；从 JSON 文件迁移后 `format_for_injection` 输出一致；kill 向量同步器后重启，`memory_vector_outbox` 中 pending 行被重放，Chroma 点数与 MySQL active 事实数一致（`reindex_memory_vectors.py` 重建后亦一致）。
8. 长期记忆-抽取：同一任务重复抽取不产生重复事实（`content_hash` + 相似度合并）；`confidence < 0.7` 的事实进 `candidate` 不进注入；超过 200 条按「置信度×时间衰减」淘汰最低分；每次抽取在 `memory_extract_runs` 有记录。
9. 长期记忆-召回：构造 10 条事实，其中 2 条语义相近、1 条关键字命中但向量远 → 唤醒 `recall(topic)` 返回的 Top K 同时包含向量命中与关键字命中（RRF 融合），返回项是 MySQL 里的原文（`content` 与库中一致）；Chroma 不可用时仍能返回关键字命中的结果；同一 query 60 秒内命中 Redis 缓存不发向量请求。
10. 工具并发：Researcher 一次生成内并行 3 条搜索，`tool_calls` 记录 3 行、耗时明显小于串行；其中 1 条超时重试 3 次后 `status=failed` 不影响整体生成。
11. 工具校验与策略：非法参数（空 query、超长 query、负 `max_results`、`ftp://`、内网 IP）被拒且无外部 HTTP 调用（`tool_calls.status='rejected'`）；`required` 工具在 researcher 全部失败时按 `fail-closed` 重试任务；`optional` 工具失败直接跳过。
12. ModelGuard 插件默认关闭：`MODELGUARD_ENABLED=false` 时全量旧测试通过、无额外 HTTP 请求；启用 gateway 模式（指向本地 ModelGuard mock Provider）跑完一个 mini 任务后，`GET /api/audit/sessions/vb_<task_id>` 返回该任务的 Traces（`source=gateway`，`session_id=vb_<task_id>`）、ToolGate 决策（`observe` 模式仅记录）、任务完成审计事件。
13. 多用户：用户 A 创建的任务/文档/历史/书籍/写作会话/记忆/通知，用户 B 用同一接口访问一律 404（含 SSE 订阅与 cancel）；`legacy` 数据仅 admin 可见；A 并发提交 5 个任务（上限 2）时第 3 个起 429 带 `Retry-After`，其余被接受并正确排队；两用户各 2 任务、Worker 并发 4 时两用户的任务都被认领（无饿死）。
14. 全部现有后端/前端测试在默认 SQLite/local 模式下保持通过；MySQL + Redis 模式下同一套 API 冒烟脚本通过（任务、历史、文档上传、书籍、写作会话、通知 outbox、归档回读、记忆召回）。
