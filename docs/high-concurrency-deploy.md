# 高并发部署指南（MySQL + Redis + 独立 Worker）

> 对应方案：`docs/plans/2026-12-23-mysql-redis-concurrency.md`（阶段 A–H 全部完成）。
> 默认本地开发/测试仍走 SQLite + 进程内队列，**不配置任何环境变量时行为与改造前一致**。

## 1. 架构一览

```
            ┌────────────┐   ┌────────────┐
            │  Nginx     │   │ Frontend   │
            └─────┬──────┘   └────────────┘
                  │
        ┌─────────▼──────────┐   gunicorn gthread (API_WORKERS × API_THREADS)
        │  backend (API × N) │───┐
        └─────────┬──────────┘   │ 入队 / 读状态 / SSE 转发
                  │              ▼
      ┌───────────▼───┐   ┌──────────────┐
      │  MySQL 8      │   │  Redis 7     │  vb:queue:{high,normal,low} 消费组 vb-workers
      │  权威持久层    │   │  队列/事件流  │  vb:stream:<task_id> / vb:rl:* / vb:cron:leader
      └───────▲───────┘   └──────┬───────┘
              │                  │ XREADGROUP
        ┌─────┴──────┐    ┌──────▼───────┐
        │  Worker × M │◄───│  认领任务     │  线程池 = WORKER_CONCURRENCY
        └────────────┘    └──────────────┘
```

- **MySQL 是唯一权威状态**；Redis 只做队列、事件流、限流、选主、缓存，均可从 MySQL 重建。
- **生成任务由独立 Worker 执行**（`QUEUE_BACKEND=redis`），API 进程只负责提交/查询/SSE 转发；
  SSE 端点在 Redis 模式下订阅 `vb:stream:<task_id>`，任意 API 进程都能看到同一任务的事件。
- 本地开发：`DB_BACKEND=sqlite`、`QUEUE_BACKEND=local`、`RATE_LIMIT_BACKEND=local`，单进程即可运行与跑测试。

## 2. docker compose 全栈

`docker/docker-compose.yml` 新增 `mysql`、`redis`、`worker` 三个服务，并与 `backend` 默认接线：

| 服务 | 镜像/构建 | 默认端口 | 说明 |
| --- | --- | --- | --- |
| `mysql` | `mysql:8.0` | 3306 | 自动执行 `backend/migrations/mysql/001_init.sql` 与 `002_user_ownership.sql`（挂载到 `docker-entrypoint-initdb.d`） |
| `redis` | `redis:7-alpine` | 6379 | AOF 持久化，`noeviction` |
| `backend` | `../backend/Dockerfile` | 5000 | gunicorn `gthread`，`--workers ${API_WORKERS:-4} --threads ${API_THREADS:-8}`，多进程 |
| `worker` | 同镜像 | — | `python worker.py --concurrency ${WORKER_CONCURRENCY:-4}`；内置 Cron 选主与通知 Outbox 分发器 |
| `frontend` | `Dockerfile.frontend` | 3000 | 未改动 |
| `nginx` | `nginx:alpine` | 80/443 | 未改动 |

```bash
cp backend/.env.example backend/.env      # 至少填写 OPENAI_API_KEY / OPENAI_API_BASE 等模型配置
docker compose -f docker/docker-compose.yml up -d --build
docker compose -f docker/docker-compose.yml ps
curl http://127.0.0.1:5000/health
```

`/health` 在 MySQL+Redis 模式下返回：

```json
{"status":"ok","components":{"database":{"ok":true,"backend":"mysql"},"mysql":{"ok":true},"redis":{"ok":true}}}
```

- `HEALTH_STRICT=true` 时任一组件不可用返回 503（compose 健康检查可据此感知）。
- 本地回退：`DB_BACKEND=sqlite QUEUE_BACKEND=local RATE_LIMIT_BACKEND=local`，不需要 mysql/redis 服务。

## 3. 关键环境变量

完整清单见 `backend/.env.example`，按阶段分组：

### 3.1 存储与队列（阶段 A/B）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DB_BACKEND` | `sqlite` | `sqlite` / `mysql` |
| `DATABASE_URL` | — | `mysql+pymysql://vb:vbpass@mysql:3306/vibe_blog?charset=utf8mb4` |
| `DB_POOL_SIZE` | `10` | MySQL 连接池上限 |
| `QUEUE_BACKEND` | `local` | `local`（进程内）/ `redis`（Redis Streams + Worker） |
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | |
| `WORKER_CONCURRENCY` | `4` | 单 Worker 并发任务数 |
| `WORKER_LEASE_SECONDS` | `90` | 任务租约；崩溃 Worker 的 pending 消息在租约过期后被 XAUTOCLAIM 接管 |
| `WORKER_MAX_ATTEMPTS` | `3` | 超过标 failed |
| `WORKER_CRON_ENABLED` | `false` | 多 Worker 时选主（`vb:cron:leader`），仅主实例跑 CronScheduler |
| `OUTBOX_DISPATCHER_ENABLED` | `true` | Worker 内分发 `notification_outbox` |
| `SSE_STREAM_TTL_SECONDS` | `1800` | `vb:stream:<task_id>` 终态后保留时长 |
| `TOOL_CALL_LAYER_ENABLED` / `TOOL_RETRY_ATTEMPTS` / `RESEARCHER_TOOL_MAX_WORKERS` | `true` / `3` / `4` | 工具调用校验/幂等/重试 |

### 3.2 API 并发化（阶段 C）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `API_WORKERS` | `4` | gunicorn worker 进程数 |
| `API_THREADS` | `8` | 每进程线程数：`threads >= 并发 SSE 数 + 普通 API 请求数`（100 路 SSE → `API_THREADS>=112`） |
| `RATE_LIMIT_BACKEND` | `local` | `redis` 时走 Lua 令牌桶 `vb:rl:<domain>`；Redis 不可用快速失败 |
| `RATE_LIMIT_BURST` | `1` | 令牌桶突发容量 |
| `RATE_LIMIT_MAX_WAIT_SECONDS` | `30` | 等待令牌超时 |
| `HEALTH_STRICT` | `false` | `/health` 任一组件不可用返回 503 |

### 3.3 多用户隔离（阶段 H）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `USER_AUTH_REQUIRED` | `false` | `true` 时无 Bearer token / `X-User-Id` 返回 401 |
| `USER_ADMIN_IDS` | 空 | 逗号分隔的管理员 user_id（跨用户可见、运维接口放行） |
| `USER_TOKEN_SECRET` | 空 | Bearer token HMAC 密钥（缺省回退 `SECRET_KEY`） |
| `USER_MAX_CONCURRENT_TASKS` | `2` | 每用户在飞上限，超限 429 + `Retry-After` |
| `USER_DAILY_TASK_LIMIT` | `50` | 每用户每日提交上限 |
| `USER_QUOTA_ENABLED` / `USER_QUOTA_REDIS` | `true` / `false` | 配额开关与 Redis 计数开关（Redis 模式自动启用） |
| `RATE_LIMIT_PER_USER` / `USER_RATE_LIMIT_PER_MINUTE` / `USER_RATE_LIMIT_BURST` | `false` / `20` / `5` | 每用户 LLM 域限流 |
| `OUTPUTS_SIGNED_URL` / `OUTPUTS_URL_TTL_SECONDS` / `OUTPUTS_SIGN_SECRET` | `false` / `3600` / 空 | `/outputs/` 签名 URL |
| `USER_OPS_ADMIN_ONLY` | `true` | `/api/notifications/outbox*`、`/api/archive/*`、`/api/queue/*` 运维接口仅管理员 |
| `WORKER_FAIR_SCHEDULING` / `WORKER_PER_USER_CONCURRENCY` | `true` / `max(1, concurrency-1)` | Worker 按用户公平认领（同用户达上限让行，队列空时兜底运行） |

归属：`X-User-Id` 头（内部/飞书）或 `Authorization: Bearer <token>`；新写入的历史/文档/书籍/任务/小红书记录都带 `user_id`，跨用户访问一律 404。历史无主数据回填：`python scripts/backfill_user_legacy.py --apply`。

### 3.4 会话归档（阶段 E）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ARCHIVE_ENABLED` | `false` | 总开关（Worker 内 `ArchiveJob` 按 `ARCHIVE_CRON` 检查，持 Cron 租约才执行） |
| `ARCHIVE_HOT_DAYS` / `ARCHIVE_COLD_DAYS` | `7` / `90` | 热层保留；超过热层置温并置空大字段；超过冷层整条导出并带关联表 |
| `ARCHIVE_CRON` | `30 3 * * *` | 每日 03:30 |
| `ARCHIVE_DIR` / `ARCHIVE_STORE` / `ARCHIVE_OSS_PREFIX` | `backend/archive` / `auto` / `archive/` | 本地目录，配置 OSS_* 时自动走 OSS |
| `ARCHIVE_BATCH_SIZE` | `500` | 每轮导出上限 |
| `ARCHIVE_TOOL_CALLS_DAYS` / `ARCHIVE_EXECUTION_HISTORY_DAYS` / `ARCHIVE_TASK_QUEUE_DAYS` / `ARCHIVE_OUTPUTS_RETENTION_DAYS` | `90` / `180` / `90` / `30` | 长尾清理（0=禁用）；终态任务先归档再删除 |
| `DOCUMENT_ARCHIVE_DAYS` | `180` | 长期未检索文档的 embedding 归档（`vector_archived=1`） |

手动触发：`python scripts/archive_now.py`（默认 dry-run，`--apply` 执行）；运维接口 `GET /api/archive/runs`、`POST /api/archive/run`。已归档历史由 `get_history` 自动回读（Redis 缓存 `vb:archive:<id>`，TTL 900s）。

### 3.5 长期记忆（阶段 G）

`MEMORY_ENABLED=false` 默认关闭；开启后 `services/memory/` 走 MySQL/SQLite 权威 + Chroma 索引 + `memory_vector_outbox` + 向量/关键字 RRF 混合召回。`MemoryService.format_for_injection(user_id, query)` 在写手注入点按用户召回；任务完成时 `_record_task_memory` 做行为事实 + LLM 抽取（置信度过滤/去重/合并/容量淘汰，审计写 `memory_extract_runs`）。详见 `.env.example` 的 `MEMORY_*` 块、`scripts/reindex_memory_vectors.py`、`scripts/extract_memory_backfill.py` 与 `/api/memory/*`。

### 3.6 ModelGuard 插件（阶段 F）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MODELGUARD_ENABLED` | `false` | 总开关；false 时全 no-op、无额外 HTTP |
| `MODELGUARD_MODE` | `gateway` | `gateway`（模型请求过网关，每次请求注入 `X-ModelGuard-Session: vb_<task_id>` 等头）或 `callback`（LiteLLM 兼容旁路上报） |
| `MODELGUARD_BASE_URL` / `MODELGUARD_API_KEY` / `MODELGUARD_APP` | `http://127.0.0.1:8000` / 空 / `vibe-blog` | |
| `MODELGUARD_TOOL_GATE_MODE` | `observe` | `off` / `observe`（只记录）/ `enforce`（deny 阻断工具调用） |
| `MODELGUARD_AUDIT_EVENTS` | `true` | 任务终态上报 `agent.task_completed/failed/cancelled` |
| `MODELGUARD_TIMEOUT_SECONDS` / `MODELGUARD_FAIL_OPEN` | `3` / `true` | 所有外部调用带超时，失败不阻断生成 |

验证：`python scripts/mg_smoke.py --base-url http://127.0.0.1:8000 --key-file <gateway_key.txt>`；在 ModelGuard 控制台打开会话 `vb_<task_id>` 可看到 Trace、ToolGate 决策/回执与任务完成事件。

## 4. 压测与冒烟

### 4.1 并发压测 `scripts/load_test.py`

```bash
# 10 并发 / 5 用户 / mini 任务，全部订阅 SSE 到终态
python scripts/load_test.py --base-url http://127.0.0.1:5000 --concurrency 10 --users 5 --target-length mini

# 单用户 5 并发 → 验证配额 429 + Retry-After（USER_MAX_CONCURRENT_TASKS=2）
python scripts/load_test.py --base-url http://127.0.0.1:5000 --concurrency 5 --users 1 --expect-quota 3 --no-wait
```

输出 JSON：提交延迟 p50/p95/max、429 数量与 `Retry-After`、SSE 终态完成数、每任务事件数、总耗时与全部断言；`--output` 可落盘。`--api-token` / `VIBE_BLOG_TOKEN` 支持 Bearer 模式。

本地自测（无真实服务）：`tests/test_deploy_config.py` 用 `httpx.MockTransport` 覆盖压测脚本的提交/配额/SSE 统计路径。

### 4.2 compose 全栈冒烟 `scripts/compose_smoke.py`

```bash
docker compose -f docker/docker-compose.yml up -d --build
python scripts/compose_smoke.py --api http://127.0.0.1:5000 \
    --compose-file docker/docker-compose.yml --admin-user admin1
```

步骤：等 `/health`（database + redis ok）→ 10 并发提交 → 所有任务 SSE 订阅 → 中途 `docker compose restart worker` 验证 stuck 任务被接管并完成 → 归档/记忆运维接口可达性。`--no-restart-worker` 可跳过重启。

### 4.3 真实 MySQL / Redis 集成测试

```bash
# 需本地或 CI service 提供 MySQL/Redis；未设置环境变量时自动跳过
TEST_MYSQL_URL="mysql+pymysql://vb:vbpass@127.0.0.1:3306/vibe_blog_it?charset=utf8mb4" \
TEST_REDIS_URL="redis://127.0.0.1:6379/0" \
pytest tests/test_infra_integration.py tests/unit/test_db_dialect.py -q
```

- `tests/test_infra_integration.py`：真实 Redis 令牌桶 Lua、Cron 锁租约+续期、Streams 入队/认领/ACK/事件流、WorkerRuntime 认领执行、MySQL 上的 `DatabaseService` 归属隔离与 `NotificationOutbox`。
- `tests/unit/test_db_dialect.py::TestSharedCrudMysql / TestMysqlServiceIntegration`：同一套 CRUD 断言在 MySQL 复跑。
- `.github/workflows/test-backend.yml` 已加 `mysql:8.0` 与 `redis:7-alpine` service container 并注入 `TEST_MYSQL_URL` / `TEST_REDIS_URL`。

## 5. 数据迁移与回填

1. **SQLite → MySQL**：`python scripts/migrate_sqlite_to_mysql.py --mysql-url <DATABASE_URL>`（先启动一次应用或执行 `migrations/mysql/001_init.sql`、`002_user_ownership.sql` 建表；脚本幂等 upsert，源库只读；`--dry-run` 只统计）。
2. **无主数据归属回填**：`python scripts/backfill_user_legacy.py`（dry-run）→ `--apply` 把 `user_id IS NULL/''` 的业务表行标为 `legacy`（`--owner` 可改，`--include-task-queue` 同时处理 `task_queue.db`）。
3. **记忆向量重建**：`python scripts/reindex_memory_vectors.py --dry-run` → 去掉 `--dry-run`。
4. **历史记忆补抽**：`python scripts/extract_memory_backfill.py --user-id default --limit 50` → 加 `--apply`。

## 6. 验收对照（方案 §5）

| # | 验收项 | 覆盖方式 |
| --- | --- | --- |
| 1 | 多 API 进程重启不影响 SSE（Last-Event-ID 续传） | `tests/test_sse_relay.py`、`tests/test_queue_redis.py`（replay）+ compose 冒烟 |
| 2 | 20 并发任务无锁冲突、限流生效 | `tests/test_api_concurrency.py`、`tests/test_deploy_config.py`、`scripts/load_test.py` |
| 3 | Worker kill -9 后 pending 被接管、工具调用幂等 | `tests/test_worker_runtime.py`、`tests/test_queue_redis.py`（autoclaim）、`scripts/compose_smoke.py`（restart worker） |
| 4 | 多 Worker 定时任务只执行一次 | `tests/test_queue_redis.py`（Cron 锁）、`test_infra_integration.py`（真实 Redis renew） |
| 5 | 通知 Outbox 崩溃后续发、dedupe 幂等、dead 重放 | `tests/test_outbox.py` |
| 6 | 归档热→温→冷、回读、幂等、book_chapters 不悬空 | `tests/test_archive.py` |
| 7 | 记忆双写、版本单调、Chroma outbox 重放/重建 | `tests/test_memory_store.py` |
| 8 | 记忆抽取置信度/去重/合并/淘汰/审计 | `tests/test_memory_extract.py` |
| 9 | 混合召回 RRF、原文回读、降级、缓存 | `tests/test_memory_recall.py` |
| 10 | 工具并发、校验失败隔离 | `tests/test_tool_validation.py`、`tests/test_worker_runtime.py` |
| 11 | 工具参数拒绝 + 必调 fail-closed | `tests/test_tool_validation.py` |
| 12 | ModelGuard 默认关闭零影响；gateway 会话可见 | `tests/test_modelguard_plugin.py`、`scripts/mg_smoke.py` |
| 13 | 多用户 404、配额 429、公平调度 | `tests/test_user_isolation.py`、`tests/test_user_quota.py` |
| 14 | 默认 SQLite/local 全量测试通过；MySQL+Redis 冒烟 | 全量 pytest（默认模式）；`scripts/compose_smoke.py` + `tests/test_infra_integration.py`（需真实服务） |

## 7. 运维速查

- **Worker 挂了？** pending 消息在 `2 × WORKER_LEASE_SECONDS`（XAUTOCLAIM）或租约过期后被其他 Worker 接管；任务行乐观锁防重复执行。
- **任务卡住？** `GET /api/tasks/<id>` 看状态；`POST /api/tasks/<id>/cancel` 取消；排队中取消由 Worker 认领时直接标 cancelled。
- **通知没发？** `GET /api/notifications/outbox?status=dead`（admin）→ `POST /api/notifications/outbox/<id>/retry`。
- **历史正文突然为空？** 看 `history_records.archived_at/archive_uri`——已归档，`GET /api/history/<id>` 自动回读；对象存储不可达时降级返回轻列。
- **模型调用归属 ModelGuard 会话？** 会话 ID 固定为 `vb_<task_id>`，可在 ModelGuard 控制台按会话查询 Trace、ToolGate 决策与审计事件。
- **压测结果样例**：`scripts/load_test.py` 输出 JSON 字段 `submit.latency_ms.{p50,p95,max}`、`stream.{completed,elapsed_ms_mean}`；在部署环境执行后建议把结果写入 `docs/` 存档。
