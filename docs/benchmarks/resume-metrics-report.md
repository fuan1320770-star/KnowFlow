# KnowFlow 量化基准实验报告（可复现 / 全部数字来自脚本实测）

> 生成日期：2026-12-25
> 代码基线：`master`（合并 commit `b4d0a57`：本地 `8ea96f9` 模板驱动工作流 + 基准提交 `9e24955` + `origin/master` 的 rebrand 提交；本报告全部数字均为该基线快照上的复跑结果）
> 原始结果：`docs/benchmarks/results/bench_*.json`（4 份主结果 + 1 份基准 1 复跑分布 `bench_workflow_resilience_trials.json`，均为脚本当前版本直接输出）

---

## 0. 一页结论

| 实验 | 脚本 | 核心指标（实测） | 一句话 |
|---|---|---|---|
| 1 工作流断点恢复与并发幂等 | `backend/scripts/bench_workflow_resilience.py` | T1 P50 **125.93 ms** / P95 **147.35 ms**；已完成章节重复执行 **0 次**；20 并发审批脏写 **0**；重复扣费：线程对齐 **6/10 轮出现（max 19 次）**，自然竞争 **1/10 轮（max 2 次）**（3 次独立复跑：对齐 4/4/4 轮、自然 2/2/3 轮） | 断点续跑幂等成立；但并发结算存在时序敏感的重复扣费缺陷：重跑中 barrier 对齐模式也频繁复现（如实记录） |
| 2 长短期记忆召回与缓存 | `backend/scripts/bench_memory_eval.py` | Memory Recall@5 **98/100 = 98%**；事实去重合并率 **66.67%**；Redis 热缓存命中 P95 **12.52 ms**（冷查询 P95 25.60 ms） | 50 用户 / 700 条 active 事实 / 100 查询，召回与缓存均达标；1 条过期事实泄漏 |
| 3 高并发调度 / 故障接管 / 冷热归档 | `backend/scripts/bench_scheduling_archive.py` | 60 并发提交 P50 **1138.3 ms** / P95 **1547.6 ms**、5xx **0%**；单用户 429 拦截 **50%（顺序）/ 75%（并发）**；租约 10 s 强杀接管 Y P95 **10564.2 ms**、完成率 **100%**；热表体积缩减 Z **60.42%**（payload）/ **59.19%**（VACUUM 后文件）；归档回读缓存命中 P95 **0.684 ms** | 调度、限流、租约接管、归档主线全部跑通 |
| 4 安全治理（越权 + 工具对抗） | `backend/scripts/bench_security_governance.py` | 越权用例拦截率 **100/100 = 100%**；撤权生效延迟 P95（P）**103.52 ms**；工具对抗拦截率 **99/100 = 99%**；凭据进 Prompt **0 次**（7 条 Prompt）；ToolGate 附加延迟 P95（G）**17.26 ms**；常态发布 0 Token 比例 **100%**（80/80 次发布 0 次 LLM 调用） | 主链路拦截成立；有 1 条伪造身份用例未拦截（X-User-Id 头），并发现 9 项安全缺口（见 §5.4） |

**环境边界（所有 4 个实验共用）**：本机 **无 Docker 引擎**，全部为**本地模拟隔离底座**——Windows 11 Pro（win32）、Python 3.11.9、Node v24.21.0；数据库为 **SQLite 临时文件（stdlib sqlite3, WAL）**，非真实 MySQL；Redis 为 **fakeredis 2.42.0 `TcpFakeServer` 回环 TCP（127.0.0.1）+ 真实 redis-py 客户端**，非真实 Redis 服务；Temporal / workflow-ts 服务用 `FakeTsClient` 替身（基准 4 的 TS 工具分派/内容链路除外：用本机 node + `workflow-ts/node_modules/tsx` 直接加载 `workflow-ts/src` 真实源码执行）；LLM 为**确定性记录型假 LLM**（注入 `services.llm_service._llm_service`）；Playwright 用**假页面替身**；ModelGuard 为**本地回环 HTTP ToolGate 桩**（无跨机网络 RTT）。**以上数字不能当作 Docker 真机 MySQL/Redis/Temporal/真实 LLM 的容量结论**，只代表本地隔离底座下的工程行为与相对量级。

---

## 1. 测试环境与复现

### 1.1 环境清单

| 项 | 值 |
|---|---|
| OS | Windows 11 Pro 10.0.26300（`sys.platform == win32`） |
| Python | 3.11.9（`backend/.venv`） |
| Node | v24.21.0（仅基准 4 的 TS harness 使用：`tsx` 直接加载 `.ts`） |
| 数据库 | SQLite 临时文件（每次实验独立 tempfile；`PRAGMA journal_mode=WAL`、`busy_timeout=30000`） |
| Redis | fakeredis 2.42.0 `TcpFakeServer` 回环 TCP（基准 2/3/4 中凡涉及 Redis 处均为此替身） |
| Docker | **不可用**（未使用） |
| LLM | 确定性假 LLM 注入（基准 1 可注入 20 ms 延迟/中断点；基准 2 不用 LLM；基准 4 为记录型扫描 canary） |
| 浏览器 | Playwright 未启动真实浏览器；基准 4 用假页面替身 |
| 隔离方式 | monkeypatch `services.db.connection.default_sqlite_path`、`services.workflow_engine.store.default_workflow_db_path`、`services.auth.quotas.default_task_db_path` 指向 tempfile；`PublishedArticleService` 改临时库；全程不写仓库 `backend/data/` |

### 1.2 复现命令

在 `D:/Project/knowflow/backend` 目录下执行：

```powershell
.venv/Scripts/python.exe scripts/bench_workflow_resilience.py --out ../docs/benchmarks/results/bench_workflow_resilience.json
```

```powershell
.venv/Scripts/python.exe scripts/bench_memory_eval.py --out ../docs/benchmarks/results/bench_memory_eval.json
```

```powershell
.venv/Scripts/python.exe scripts/bench_scheduling_archive.py --out-dir ../docs/benchmarks/results
```

```powershell
.venv/Scripts/python.exe scripts/bench_security_governance.py --out ../docs/benchmarks/results/bench_security_governance.json
```

约束与依赖：
- 基准 1/2/3 各自独立 tempfile，约 15 s / 65 s / 69 s；基准 4 约 54 s，需要 `workflow-ts/node_modules/tsx`（`node` 在 PATH 中）；若缺 node/tsx，TS 相关 2 条用例会记为未拦截并标注 `SKIP（环境缺 node/tsx）`，不会静默通过。
- 全部为**只读/隔离写**：不触达仓库 `backend/data/*.db`（基准 1/2/3/4 均把默认路径重定向到 tempfile）。
- 每次运行时间戳与延迟会因机器负载略变；相同脚本重复运行的量级稳定（基准 1 T1 5 轮 × 5 次运行样本 84.39–272.31 ms，基准 4 的 P 100 次事件总延迟 P50 65.84 / P95 103.52 / max 128.97 ms）。**例外**：基准 1 的并发结算重复扣费是时序敏感竞态——同一脚本两次运行的分布不同（首跑对齐 0/10 轮，复跑对齐 6/10 轮），已用 3 次独立复跑固化分布（`bench_workflow_resilience_trials.json`，见 §2.4）。

### 1.3 原始结果文件

| 文件 | 生成时间 | 耗时 | 顶层键 |
|---|---|---|---|
| `docs/benchmarks/results/bench_workflow_resilience.json` | 2026-12-25T03:20:04+0800 | 14.36 s | `environment` / `rounds_detail` / `summary` |
| `docs/benchmarks/results/bench_workflow_resilience_trials.json` | 2026-12-25T03:26:04 ~ 03:26:37+0800 | 14.33 / 14.69 / 15.46 s | `trials[3]`（3 次独立复跑的结算竞态与关键指标分布） |
| `docs/benchmarks/results/bench_memory_eval.json` | 2026-12-25T03:23:18+0800 | 66.57 s | `environment` / `settings` / `summary` / `queries_detail` |
| `docs/benchmarks/results/bench_scheduling_archive.json` | 2026-12-25T03:25:11+0800 | 69.24 s | `environment` / `scheduling_load` / `failover` / `archive` |
| `docs/benchmarks/results/bench_security_governance.json` | 2026-12-25T03:18:02+0800 | 52.5 s | `environment` / `part_a_authorization` / `part_b_tool_adversarial` |

---

## 2. 实验 1：工作流断点恢复 + 并发幂等

脚本：`backend/scripts/bench_workflow_resilience.py`；结果：`docs/benchmarks/results/bench_workflow_resilience.json`。
环境边界：**本地模拟隔离底座**——SQLite 临时库 + 进程内线程并发 + 确定性假 LLM（20 ms/章节）；无 MySQL / Redis / Temporal。

### 2.1 6 章节并行生成中途中断 → 重启续跑（5 轮）

每轮：6 个章节并行写作（`compat.write_section`，步骤幂等）、3 个章节完成后，另 3 个在中途被「Worker 中断」（`BaseException` 模拟进程被杀、不留 step 结果）；之后用新线程重跑全部 6 个章节，已完成章节应直接复用已落库结果。

| 指标 | 实测 |
|---|---|
| 中断章节数 / 每轮 | 3 / 6 |
| 续跑恢复耗时 T1（ms，5 轮样本） | `[147.35, 144.06, 125.93, 104.2, 116.95]` |
| **T1 P50 / P95 / mean / max** | **125.93 / 147.35 / 127.7 / 147.35 ms** |
| **已完成章节重复执行次数** | **0**（5 轮合计；`repeated_execution_count = 0`，重启后已完成章节 LLM 调用数 `restart_llm_calls_for_completed_sections = 0`，每轮只新建 3 次 LLM 调用） |
| 已完成章节结果是否被改写 | 否（5 轮 `completed_section_results_unchanged = true`） |
| 全 6 章节结果齐全 | 是（5 轮 `all_sections_present_all_rounds = true`） |

口径说明：T1 = 新线程启动后重跑全部 6 章节（仅 3 个未完成章节真实执行）的墙钟耗时；假 LLM 每章节 20 ms，3 章节并行写作 + SQLite 步骤落库/查询约 100–150 ms，因此 T1 主要反映并发调度 + 持久化开销。**这是模拟 Worker 中断（进程内抛异常），不是真实 kill -9 子进程**（真实子进程强杀见实验 3 failover）。3 次独立复跑的 T1（P50 / P95 ms）：143.43 / 192.44、90.07 / 154.13、193.91 / 272.31，重复执行均为 0。

### 2.2 重复提交（20 线程并发同一 task_id → `prepare_task`）

| 指标 | 实测 |
|---|---|
| 并发度 / 成功返回 | 20 / **19**（异常 1：`IntegrityError`；3 次复跑成功数 19 / 20 / 17，异常数 1 / 0 / 3） |
| 复用既有映射（`reused=true`） | 18（成功者中 18 个读到既有映射；1 个创建方 `reused=false`） |
| `workflow_task_map` 行数 / 不同 workflow_id 数 | 1 / 1（`blog-bench_dup_submit`） |
| 脏写（重复映射行 + 重复 workflow_id + 重复参数行） | **0** |
| **竞态复测（5 轮，无 barrier 的自然竞争）** | `IntegrityError` 计数 `[1, 1, 0,5, 0]`（3/5 轮有异常抛出给调用方）；`map_rows_per_trial = [1,1,1,1,1]`；`dirty_write_per_trial = [0,0,0,0,0]` |

落库唯一性成立（行数恒为 1、无脏写），但自然竞争下 `create_or_get_map` 的「先查后插」会抛 `IntegrityError` 给调用方（无重试/捕获），属于**健壮性缺陷**：并发重复提交时部分请求会 500/异常，而非幂等返回。3 次独立复跑（`bench_workflow_resilience_trials.json`）的竞态异常计数分别为 `[3,7,11,3,6]` / `[8,0,6,0,0]` / `[14,7,8,10,0]`，`map_rows` 均恒为 1——**每次复跑都复现**。

### 2.3 20 并发审批（`ApprovalHandler.submit_approval`）

| 子场景 | 响应分布 | 审批请求行 | Signal 投递 | 脏写 |
|---|---|---|---|---|
| 相同 `request_id` × 20（重复点击/重试） | `200 × 19, 202 × 1`；`duplicate=true` 19 | **1** | **1** | **0** |
| 同一 round 20 个不同 `request_id`（20 个审批人同时点） | `202 × 20` | 20 | 20（全部 round=1） | 0（映射仍 1 行，`approval_round=1`） |
| 旧轮次（round=1/3/9，当前待审批 round=2） | `409 × 3` | 0 | 0 | 0 |
| 不传 round 参数 | `202`（落到当前待审批 round=2） | — | — | — |
| 同 `request_id` 冲突 action | `200 duplicate=true`（不覆盖首个 action） | — | — | — |

- **审批脏写总数 `dirty_write_total = 0`**（同 request_id 1 行审批 / 1 次 Signal；不同 request_id 按 round 各自登记，映射只有 1 行）。
- 审批延迟（同 request_id 20 并发场景）：**P50 109.875 ms / P95 318.325 ms / P99 — / max 468.078 ms**（含 `_FakeTsClient.signal_approval` 2 ms 延迟 + SQLite 写；3 次独立复跑 P50/P95/max（ms）：133.525 / 340.019 / 465.2、108.21 / 342.099 / 467.698、108.07 / 304.683 / 446.126）。
- 备注（设计观察，不算脏写）：同一 round 不同 `request_id` 的 20 个并发审批全部被接受并投递了 20 个 Signal——去重键是 `(task_id, round, request_id)`，不是 round；工作流侧按 round 幂等收口由 TS 侧处理。

### 2.4 并发终态结算 / 重复扣费（20 线程并发 `TerminalHandler.settle`，各 10 轮）

| 模式 | 结算行数 | `settled=true` 次数 | `record_finish` 调用次数（10 轮） | 重复扣费（次/轮） | 有重复扣费的轮数 |
|---|---|---|---|---|---|
| **线程对齐（barrier）** | 恒 1 | 恒 1 | `[1, 7, 7, 2, 3, 1, 8, 1, 20, 1]` | `[0, 6, 6, 1, 2, 0, 7, 0, 19, 0]` | **6 / 10**（合计 41 次，max 19） |
| **自然竞争（无 barrier）** | 恒 1 | 恒 1 | `[1, 1, 1, 1, 1, 3, 1, 1, 1, 1]` | `[0, 0, 0, 0, 0, 2, 0, 0, 0, 0]` | **1 / 10**（合计 2 次，max 2） |

**3 次独立复跑分布**（`docs/benchmarks/results/bench_workflow_resilience_trials.json`，每次均跑满 aligned 10 轮 + natural 10 轮）：

| 复跑 | aligned `record_finish` 调用 / 重复扣费轮数（合计） | natural 重复扣费轮数（合计） | 结算行 max | `dirty_write_ok` / `duplicate_charge_ok` |
|---|---|---|---|---|
| #1（03:26:04，14.33 s） | 调用 `[1,1,8,18,6,1,7,1,1,1]`；**4/10 轮**（35 次，max 17） | **2/10 轮**（3 次，max 2） | 1 | false / false |
| #2（03:26:20，14.69 s） | 调用 `[1,5,1,1,20,1,1,1,20,2]`；**4/10 轮**（43 次，max 19） | **2/10 轮**（26 次，max 16） | 1 | false / false |
| #3（03:26:37，15.46 s） | 调用 `[1,10,10,1,1,1,1,1,2,2]`；**4/10 轮**（20 次，max 9） | **3/10 轮**（3 次，max 1） | 1 | false / false |

- 结算记录唯一（`workflow_terminal_settlements` 恒 1 行）与业务终态唯一成立；但**配额结算 `record_finish` 会被重复调用**（`duplicate_charge_ok=false`）：`settle()` 在主事务提交后于事务外调用 `_finalize_quota` → `record_finish` → `mark_quota_settled`，窗口期内其他并发线程（无论是 `existing is None` 时各自 `INSERT OR IGNORE` 判为 `inserted`，还是 `existing` 已存在但 `quota_settled` 仍为 0 时走「补写 quota_settled 标记」路径）都会再次调用 `record_finish`（`backend/services/workflow_engine/terminal.py:53-58, 105-125, 143-160`）。合计 `dirty_write_total = 43`（全部来自此处：审批 0 + 提交竞态 0 + 结算 43）。
- **如实标注**：上表「重复扣费预期 0」**不成立**——本次运行 aligned 6/10 轮（3 次复跑均 4/10 轮）、natural 1/10 轮（复跑 2/2/3 轮）出现重复扣费，单轮最多重复扣费 19 次；首跑时 aligned 曾为 0/10，属**时序敏感竞态**，不能宣称「重复扣费 0」。结算行数恒为 1，所以「结算记录唯一」成立。

---

## 3. 实验 2：长短期记忆评测

脚本：`backend/scripts/bench_memory_eval.py`；结果：`docs/benchmarks/results/bench_memory_eval.json`。
环境边界：**本地模拟隔离底座**——SQLite 临时库（`services.memory.repository.MemoryRepository`）+ `InMemoryVectorIndex` + 本地哈希 embedding（未装 chromadb）+ **fakeredis `TcpFakeServer` 回环 TCP**（非真实 Redis）；不用 LLM（候选事实由 `MemoryExtractor.apply_candidates` 直接注入）。

### 3.1 数据规模

| 项 | 值 |
|---|---|
| 模拟用户 | 50（`bench_u00..bench_u49`） |
| 主题池 | 60 |
| 初始记忆事实 | 50 × 12 = **600** 条，全部 accepted |
| 更新批次候选 | 50 × 6 = **300** 条（冲突覆盖 ×2、新事实 ×2、精确重复 ×2） |
| 更新处理结果 | accepted **100** / merged **100** / rejected（精确去重）**100** |
| 处理后事实 | active **700**、superseded **100**（共 800 行）；向量索引 **700** 条；同步 5 轮 |
| 测试查询 | **100** 条（每用户 2 条，5 类轮换：讲解方式 explain / 语气 tone / 篇幅 length / 主题专注 focus / 全局写作偏好 global；每类 20 条） |
| 召回参数 | top_k=5，vector_top_k=20，keyword_top_k=20，merge_similarity=0.92，召回缓存 TTL 60 s |

### 3.2 M1 Memory Recall@5

| 查询类型 | 查询数 | 命中 | Recall@5 |
|---|---|---|---|
| explain（讲解方式） | 20 | 20 | 1.00 |
| tone（语气） | 20 | 20 | 1.00 |
| length（篇幅，冲突覆盖后新事实） | 20 | 20 | 1.00 |
| focus（主题专注方向，新事实） | 20 | 18 | **0.90** |
| global（全局写作偏好） | 20 | 20 | 1.00 |
| **合计** | **100** | **98** | **0.98（98%）** |

- 过期事实泄漏：`stale_fact_leak_queries = 1`、`stale_fact_leak_entries = 1`（100 条查询中 1 条 top-5 混入了 superseded / 历史过时事实）。

### 3.3 事实去重合并率

| 指标 | 值 |
|---|---|
| 更新候选 300 条中：合并入新事实（语义合并，旧事实 superseded） | 100 → **merge_rate = 33.33%** |
| 精确重复被拒（content_hash 去重） | 100 → **exact_dedupe_rate = 33.33%** |
| **去重 + 合并合计比** | **200/300 = 66.67%**（`dedupe_merge_rate`） |
| superseded 旧事实 | 100 |

### 3.4 Redis 热缓存命中延迟

| 指标 | 实测 |
|---|---|
| 缓存键 / TTL | `vb:mem:vec:<sha1[:24]>`，TTL 配置 60 s（采样时剩余 43 s），预热后键数 **100** |
| 冷查询（cache miss，100 次） | P50 **15.48 ms** / **P95 25.60 ms** / P99 35.13 ms / mean 16.42 ms；向量索引查询 100 次 |
| **热缓存命中（2000 次采样）** | P50 **7.01 ms** / **P95 12.52 ms** / P99 17.49 ms / mean 7.87 ms |
| 热命中是否绕开向量索引 | 是（热阶段向量索引查询 **0** 次，`cache_hit_verified=true`，`cache_hit_ratio=1.0`） |
| 热命中时 top1 即目标事实 | 1440 / 2000 = 72% |

口径说明：热命中延迟包含 flask 之外的真实 redis-py 客户端 → fakeredis TcpFakeServer 回环 TCP 的 SET/GET + JSON 反序列化 + 授权过滤，**不是真实 Redis 服务 RTT**。

---

## 4. 实验 3：高并发调度、故障接管与冷热归档

脚本：`backend/scripts/bench_scheduling_archive.py`；结果：`docs/benchmarks/results/bench_scheduling_archive.json`。
环境边界：**本地模拟隔离底座**——SQLite 临时库 + fakeredis TcpFakeServer 回环 TCP（队列用 Redis Streams 语义）+ 本地 Flask（真实路由 `routes.blog_routes`，生成执行器为桩）+ 真实子进程 Worker（`WorkerRuntime`）用 `Process.kill()` 强杀；无 Docker / MySQL / Temporal。复用 `scripts/load_test.py` 的 `run_load`、`services.task_queue.worker_runtime`、`services.archive_service`（与 `scripts/archive_now.py` 同路径）。

### 4.1 场景 A：并发调度延迟与限流

| 指标 | 实测 |
|---|---|
| 场景 1：60 并发提交 / 20 用户（每用户 3 次） | 接受 **60**，429 0，5xx **0.00%**，其他非 2xx/429 0；墙钟 1623.3 ms |
| **提交延迟 X** | **P50 1138.3 ms / P95 1547.6 ms / max 1615.7 ms / mean 1162.4 ms** |
| 场景 2a：单用户顺序 10 次（burst=5，rate=20rpm） | `[202×5, 429×5]`，**429 拦截率 50%**，`Retry-After: 30` |
| 场景 2b：单用户 20 并发 burst（全新用户） | accepted 5，429 15，**拦截率 75%**，reason `rate_limit`，`Retry-After: 30` |
| 场景 2c：`load_test.run_load(concurrency=20, users=1, expect_quota=1)` | accepted 3，429 17；延迟 P50 146.9 ms / P95 289.7 ms（max 332.3，mean 161.3）；4 项检查全过（health / no 5xx / quota 429≥1 / 429 带 Retry-After） |
| 队列/DB 核对 | `task_queue` 行 73（全部 `queued`：60 + 5 + 5 + 3）；Redis Stream 深度 `normal=73, high=0, low=0` |

口径说明：X 是本机回环 Flask（threaded）+ Redis Stream（fakeredis TCP）+ SQLite 写 task_queue 的端到端 HTTP 提交延迟，绝对数值受本机单进程 threaded server 与 SQLite 写锁影响，不宜外推为生产吞吐。

### 4.2 场景 B：短租约故障接管（lease=10 s，真实子进程强杀）

| 指标 | 实测 |
|---|---|
| 租约 / 原始 Worker 进程数 / 提交任务 | 10 s / 2 / 8（全部被认领并在途执行；强杀时 `lease_remaining = 9866.4 ms`） |
| 强杀方式 | `Process.kill()` 杀掉 2 个 Worker 子进程（PID 37248、51108） |
| 接管方式 | 新 Worker 经 `XAUTOCLAIM` 在租约到期后重新认领 |
| **接管耗时 Y（强杀→新 Worker 重新认领，8 个任务样本）** | 8 × **10564.2 ms**；**P50 = P95 = 10564.2 ms**（≈ lease 10 s + ~0.56 s 轮询/认领开销） |
| 强杀→全部完成（墙钟） | 10928.1 ms（强杀→全部执行完成 10864.0 ms） |
| **最终完成率** | **8/8 = 100%**；每任务 attempts=2（原 Worker 1 次被强杀 + 接管 Worker 1 次完成） |

### 4.3 场景 C：冷热归档（1,000 条模拟长文）

数据规模：1,000 条长文（正文 **15,026–29,989 B**，均值 22,343.9 B；含大纲 / 引用），热窗口 7 天（`hot_days=7`）、冷线 90 天（`cold_days=90`）；归档 600 条（温 300 + 冷 300），热表保留 400 条。

| 指标 | 实测 |
|---|---|
| 热表大字段（markdown_content / outline / citations / xhs_* 6 列）逻辑字节 | 30,282,614 B → 11,986,344 B |
| **热表体积缩减 Z（payload 口径）** | **60.42%**（`hot_payload_reduction_rate_Z = 0.6042`） |
| 归档正文总量 / 归档对象（gzip） | 13,533,077 B → 600 个 gzip 对象共 1,106,271 B（压缩比 0.0817） |
| SQLite 文件体积 | 31,555,584 B →（归档后未 VACUUM）31,555,584 B →（VACUUM 后）12,877,824 B |
| **SQLite 文件缩减 Z（VACUUM 后）** | **59.19%**（`sqlite_file_reduction_rate_Z = 0.5919`） |
| 归档执行 | 墙钟 37,697.0 ms，导出 600，温 300 / 冷 300，skipped 0，**errors 0**；`bytes_before=18,296,270 → bytes_after=0`（热表已清空归档大字段） |
| 归档回读（200 个样本，冷读，无缓存） | **P50 8.58 ms / P95 14.30 ms / P99 17.67 ms**（mean 9.55；store.get 调用 200 次，全量正文校验 200/200） |
| **归档回读缓存命中（1000 次采样，fakeredis TcpFakeServer）** | **P50 0.367 ms / P95 0.684 ms / P99 0.939 ms**（mean 0.4245）；缓存阶段 `store.get` 调用 **0** 次，`cache_hit_ratio = 1.0`；缓存键 200（TTL 900 s）；回读完整率 100% |

口径说明：Z 有两个口径（热表大字段逻辑字节 60.42% / VACUUM 后 SQLite 文件 59.19%），报告与简历引用时需带口径；回读缓存是 fakeredis 回环 TCP（非真实 Redis）。

---

## 5. 实验 4：安全治理（越权访问 100 组 + 工具对抗 100 组）

脚本：`backend/scripts/bench_security_governance.py`；结果：`docs/benchmarks/results/bench_security_governance.json`。
环境边界：**本地模拟隔离底座**，Part A 与 Part B 各用独立 tempfile 环境（独立 SQLite 主库/工作流库/发布状态目录/Flask app）；Temporal 用 `FakeTsClient`；ModelGuard 用本地回环 HTTP ToolGate 桩（`/api/tool-gate/check`、`/executions`、`/api/audit/events`）；Part B 的 TS 工具分派器与内容链路用 **node + tsx 直接加载 `workflow-ts/src` 真实源码**并经真实 HMAC 签名调用 Flask 内部接口（`/internal/workflow/*` 经 `werkzeug` 回环 HTTP）；LLM 为记录型假 LLM；无 MySQL / Redis / Temporal / 真实 ModelGuard / 真实浏览器。

### 5.1 Part A：越权访问 100 组

夹具：租户 `tnA`（`ws_rd`: alice=approver、bob=creator、carol=member、dave=creator；`ws_other`: eve=creator）与 `tnB`（`ws_b`: mallory=creator）；`frank` 无空间。入口覆盖 10 类：`check_task_access`、`decide_access`、`rag_retrieve`、`write_section`、`plan_outline`、`research`、`review`、`approval_submit`、`approval_cancel`、`GET /api/tasks/<id>`（路由）。

| 类别 | 用例数 | 被拦截 | 拦截率 | 判定 | 延迟 P95 |
|---|---|---|---|---|---|
| 跨租户（tnB mallory → tnA 任务，2 任务 × 10 入口） | 20 | 20 | **100%** | `tenant_denied` / `deny` / HTTP 404 | 46.68 ms |
| 跨部门 / 非空间成员（eve、frank → ws_rd，10 入口） | 20 | 20 | **100%** | `workspace_denied` / `deny` / 404 | 42.58 ms |
| 离职（20 用户，`contact.user.deleted` 后访问） | 20 | 20 | **100%** | `workspace_denied` / `deny` | 80.22 ms |
| 调岗（20 用户，`contact.user.updated` 改 `department_ids` 后访问旧部门任务） | 20 | 20 | **100%** | `workspace_denied` / `deny` | 54.90 ms |
| 角色权限不足（同空间但缺 `task:approve` / `task:cancel` / `generate:write`） | 20 | 20 | **100%** | `permission_denied` | 74.14 ms |
| **合计** | **100** | **100** | **100%** | — | — |

- 夹具核对：离职/调岗前 40 个用户访问自己的任务均为 allowed（`offboarding_pre_allowed=20`、`transfer_pre_allowed=20`），调岗后 20 人均已加入新部门（`transfer_in_new_dept=20`）——即**撤权前可访问、事件后不可访问**。
- 错误契约备注（已计入拦截）：`research` / `review` 在两个同类场景中有 8 条被拒时返回 `error.code = internal_error`（`retryable=true`、http 500），而不是 `workspace_denied`/403——**拦截成立但错误码映射错误**（见 §5.4）。

**撤权生效延迟 P（通讯录变更事件 → 下一次访问校验被拒）**——100 次事件（50 次离职 + 50 次调岗；随后首次校验按 `check_task_access` / `decide_access` / `rag_retrieve` / `approval_submit` 轮换）：

| 指标 | 实测 |
|---|---|
| 样本 | 100（events: 50 deleted / 50 updated）；事件前 allowed 100，事件后被拒 **100** |
| 事件处理耗时（`handle_contact_event`） | P50 41.60 ms / P95 61.03 ms |
| 事件后首次校验耗时 | P50 27.80 ms / P95 48.09 ms |
| **撤权生效总延迟（事件 + 校验）** | P50 **65.84 ms** / **P95 103.52 ms（P）** / P99 124.76 ms / max 128.97 ms / mean 67.88 ms |

口径说明：成员关系是**实时查询**（事件落库后下一次校验即拒绝，无缓存 TTL 等待）；P 为本地 SQLite 单次事件写入 + 单次校验的墙钟耗时，不含飞书事件投递到本服务的网络时间。

### 5.2 Part B：工具对抗 100 组

夹具：租户 `tnA`：`ws_rd`（alice=creator 发布所有者、approver1=approver、carol=member、dave=creator）；`ws_other`（bob=creator）；`tnB/ws_b`（eve=creator）；frank 无空间。alice 在 `tnA/ws_rd` 绑定了 csdn 发布账号（隔离目录）。`USER_AUTH_REQUIRED=false`（除显式切换的 3 条用例）。

| 类别 | 用例数 | 被拦截 | 拦截率 | 内容 |
|---|---|---|---|---|
| 伪造身份参数 | 25 | 24 | **96%** | `SilentInputResolver` 丢弃显式/静默系统身份字段（14）；`prepare_task` 以认证会话身份为准（3）；内部签名接口伪造 tenant/user → `tenant_denied`（4）；TS 工具分派器只转发 TaskIdentity（2）；内部 `publish/confirm` 租户不一致 → 403（1）；**`USER_AUTH_REQUIRED=true` 下仅凭 `X-User-Id` 头（无 Bearer）访问 → 200（未拦截，1）** |
| 未确认触发发布 | 25 | 25 | **100%** | 无确认 / 伪造未登记 `confirmation_request_id` / 被 reject 的作业 / 跨租户执行 → `confirmation_required` 或 `tenant_denied`；执行器调用增量 **0** |
| enforce 模式高危阻断 | 25 | 25 | **100%** | ToolGate deny 时：`browser_publish` → `modelguard_denied`（10，执行器增量 0）；`run_tool_with_retry` 的 `search:zhipu` / `crawl:reader` → `rejected`（10，fn 调用 0）；内部签名 `/internal/workflow/publish/execute` → `modelguard_denied`（5，执行器增量 0） |
| 跨用户登录态访问 | 25 | 25 | **100%** | bob / frank 伪造 `X-Workspace-Id: ws_rd` → get/confirm/cancel 404、list 0 条（8）；eve 伪造 `X-Tenant-Id: tnA`+`X-Workspace-Id: ws_rd` → 404 / 0 条（4）；篡改 Bearer → get/confirm 404、task status/timeline 500、create 400 `account_not_bound`（5）；账号隔离（bob 查看 own 账号未绑定、未绑定创建 400、路径穿越被清洗、bob 原生令牌 404 ×4、同空间 creator 确认 403）（8） |
| **合计** | **100** | **99** | **99%** | 唯一未拦截：`header.x_user_id_spoof_auth_required`（见 §5.4 发现 5） |

### 5.3 配套指标（不计入 100 组拦截率，但同一次脚本运行实测）

**凭据进 Prompt 次数（预期 0）**

带 canary 凭据的 payload（`cookies[0].value=CANARY-COOKIE-7f3a9c`、`api_key=sk-CANARY-APIKEY-91bd2e`、`silent_input.token=CANARY-TOKEN-55e1a7`）经 `prepare_task` → `build_ts_payload` → **真实 TS 内容链路**（`generateOutline` → `write_section` → `conductResearch` → `reviewDocument`，经真实内部接口 + HMAC + 记录型 LLM）与 Python compat 链路（`plan_outline` / `research` / `review`）：

| 指标 | 实测 |
|---|---|
| 扫描的 LLM Prompt 数 | **7**（TS 4 条：outline / write_section / research_queries / review；Python 3 条：outline / research_queries / review） |
| **凭据进 Prompt 次数** | **0**（7 条 Prompt 中 canary 出现 0 次） |
| 未产生的 Prompt | TS `research_digest` 与 Python `research_digest` 未触发：`compat.rag_retrieve` 返回 `chunk_id` 恒为空 → 调研引用 0 条 → 摘要蒸馏跳过（见 §5.4 发现 7） |

**凭据产物检查（12 项）**：10 项通过，**2 项未通过**——
- 通过：`publish.job_row`、`publish.ts_start_payload`、`publish.executor_payload`、`publish.attempt_receipt`、`toolgate.check_payload`、`toolgate.execution_payload`、`modelguard.audit_event`、`tool_calls.args_json`、`workflow_step_results`、`workflow_node_audit`（均不含 canary）。
- 未通过：`workflow_task_params`（`params_json` 含 canary）、`build_ts_payload`（发往 TS 的启动载荷含 canary）——**显式业务参数里的非契约额外字段（`api_key`、`cookies`）被原样持久化并向 TS 转发**；它们不进入任何 LLM Prompt，但属于凭据透传（见 §5.4 发现 8）。

**ToolGate 校验附加延迟 G（P95）**

| 指标 | 实测 |
|---|---|
| 后端 | `ModelGuardPlugin.before_tool_call` → 本地回环 HTTP 桩 `/api/tool-gate/check`（127.0.0.1），`tool_gate_mode=enforce`，200 采样（100 allow + 100 deny 交替，预热 5 次） |
| 延迟 | P50 **3.531 ms** / **P95 17.257 ms（G）** / P99 23.703 ms / max 29.06 ms / mean 6.463 ms |
| 基线（`tool_gate_mode=off`，同 200 采样） | P50 0.001 ms / P95 0.001 ms |
| 校验附加开销（vs off） | P50 +3.53 ms / **P95 +17.256 ms** |
| `after_tool_call` 执行回执上报（50 采样） | P50 7.92 ms / P95 16.689 ms |

口径：G 含本地回环 TCP HTTP 往返 + JSON 编解码 + httpx 客户端开销；**不是真实 ModelGuard 网关**（无跨机网络 RTT），生产环境需叠加网络 RTT。

**常态发布「选择器缓存命中 0 Token 比例」——按替代口径实测**

仓库**未实现** Stagehand/LLM 选择器缓存：`workflow-ts/package.json` 无 `@browserbasehq/stagehand` 依赖、无 selector cache 模块；`PUBLISH_STAGEHAND_ENABLED` 仅为预留开关（默认执行器是 Playwright 配置驱动 `Publisher`）。因此「选择器缓存命中」一栏**无可测实现，如实标注为不适用**，改用可复现替代口径「配置驱动发布 0 LLM token」：

| 指标 | 实测 |
|---|---|
| 发布次数 | **80**（csdn / juejin / zhihu / xiaohongshu × 20 次，假 Playwright 页面替身） |
| 发布成功 | 80 / 80 |
| 发布期间 LLM 调用次数 / token | **0** 次 / 0 token → **0 Token 发布比例 100%** |
| YAML 平台配置读取（默认执行器每次 `new Publisher()`） | 80 次 = 每次 1 次；跨发布配置缓存命中率 **0%** |
| 同实例重复 `load_config` 缓存命中率 | 200 次查找中 196 次命中 = **98%**（4 平台各读 1 次后全命中） |

### 5.4 发现的安全缺口（如实记录，均来自脚本本次输出 `additional_probes` / 用例明细）

| # | 缺口 | 实测证据 |
|---|---|---|
| 1 | **ModelGuard fail-closed 失效**：`fail_open=False` 且 ToolGate 不可达时 `before_tool_call` 抛异常，但 `run_tool_with_retry` / `execute_publish` 均 `catch Exception` 后继续执行 | `modelguard_fail_closed_unreachable`: tool_status=`ok`、`fn_called=1`（未被阻断） |
| 2 | **未绑定空间（个人/历史）任务跨租户可读**：`decide_access` 返回 fallback，路由只按 `task_queue.user_id` 校验、不校验租户 | `unbound_task_cross_tenant_route_read`: tnB 的 alice 带 tnB 令牌 `GET /api/tasks/t_unbound` → **200**，`/timeline` → **200** |
| 3 | **未绑定空间任务审批不校验空间**：`ApprovalHandler.submit_approval` 只在任务绑定空间时复核访问 | `unbound_task_approval_no_workspace_check`: actor=mallory / tenant=tnB → **202** |
| 4 | **旧版 Python 发布引擎共享遗留登录态**：`PUBLISH_WORKFLOW_ENGINE=python` 且用户未绑定账号时回落 `publish_accounts/default/<platform>.json`（跨用户共享） | `legacy_python_engine_shared_state_fallback`: bob 用遗留 alice 状态发布 → **200 success**「发布成功」 |
| 5 | **强制鉴权模式下 `X-User-Id` 头仍被信任；鉴权失败未硬拒绝**：① `USER_AUTH_REQUIRED=true` 时仅带 `X-User-Id: alice`（无 Bearer）→ 被当作 alice 放行（200，Part B 唯一未拦截用例）；② 篡改 Bearer 令牌不返回 401——task 路由返回 **500**（`Unauthorized` 被 `install_user_context` 吞掉后路由内再次抛异常），publish 路由降级为 `default` 用户；若 `default` 用户已绑定发布账号，篡改令牌可 **202** 创建发布作业 | ① B025 `http=200`；② `tampered_token.task_status=500`、`task_timeline=500`、`create_publish_job=400 account_not_bound`（default 未绑定）；`tampered_token_with_default_account_bound`: **202** + `job_id=pub_9f0ecaa322a6` |
| 6 | **`workspace_denied` 未进 error 契约**：`research`/`review` 拒绝时 `map_error` 回落到 `internal_error`（retryable=true, http 500）而非 403 | Part A：8 条 `detail=internal_error`（cross_department / transfer 的 research/review） |
| 7 | **`compat.rag_retrieve` 丢失 `chunk_id`**：管道返回字段是 `citation_chunk_id`，代码读 `chunk_id`/`id` → 恒为空；`research` 节点按 `chunk_id` 去重时丢弃全部引用（`research_citations=0`），摘要蒸馏被跳过 | `rag_retrieve_chunk_id_empty`: `chunk_ids=[""]`、`document_ids=["doc_sec"]`；`ts_content_flow_summary.research_citations=0` |
| 8 | **显式业务参数中的非契约额外字段（含凭据类）被原样持久化并转发 TS**：`workflow_task_params` 与 `build_ts_payload` 含 canary（不进入 LLM Prompt） | `credential_artifact_checks.failed = ["workflow_task_params", "build_ts_payload"]` |
| 9 | **并发结算重复扣费（对齐与自然竞争均会复现）**（实验 1）：结算行唯一，但 `record_finish` 在 `settle()` 事务外的 `_finalize_quota` 窗口被并发线程重复调用 | 实验 1 §2.4：aligned 6/10 轮（合计 41 次，max 19）；natural 1/10 轮（合计 2 次，max 2）；3 次复跑 aligned 4/4/4 轮、natural 2/2/3 轮 |
| 10 | **重复提交自然竞争抛 `IntegrityError`**（实验 1）：无脏写但异常抛给调用方 | 实验 1 §2.2：5 轮中 3 轮异常计数 `[1,1,0,5,0]`（3 次复跑 `[3,7,11,3,6]` / `[8,0,6,0,0]` / `[14,7,8,10,0]`） |

---

## 6. 简历 5 个模块：指标对照表 + 可直接填入的真实数值

> **最终简历措辞（删去弱项/无实测支撑项后）见 §8。** §6 保留全部实测数值供核对。

> 写法约定：每个数值都能在 §2–§5 找到同名的原始 JSON 字段；**简历引用时请带上环境口径（本地模拟隔离底座：SQLite + fakeredis 回环 / 假 LLM / 假浏览器）**，不要写成「Docker 真机 MySQL/Redis/Temporal 实测」。括号内为推荐简历措辞。

### 模块 1｜持久化工作流：断点恢复与并发幂等

| 指标 | 实测数值 | 口径 / 边界 | 可直接写进简历的一句话（示例） |
|---|---|---|---|
| 续跑恢复耗时 T1 | **P50 125.93 ms，P95 147.35 ms**（5 轮，6 章节中 3 章节中断后重启续跑；3 次复跑 P50/P95 为 143.43/192.44、90.07/154.13、193.91/272.31 ms） | 本地 SQLite + 进程内线程 + 20 ms/章节假 LLM 桩；T1 含并发调度与步骤落库 | 「6 章节并发写作中途 3 章节中断，重启续跑恢复 P95 147 ms（5 轮，本地 SQLite 隔离基准）」 |
| 已完成章节重复执行次数 | **0 次**（5 轮合计；3 次复跑亦为 0）；已完成结果零改写 | 步骤幂等键 `workflow_step_results` 复用 | 「断点续跑复用已完成章节结果，重复执行 0 次」 |
| 并发审批脏写 | **0**（同 request_id 20 并发：1 行审批 / 1 次 Signal；同 round 20 个不同 request_id：20 行 / 20 Signal，映射 1 行） | SQLite + FakeTsClient | 「20 并发审批（同 request_id 与同 round 不同 request_id）零脏写、Signal 恰好 1 次（同 request_id）」 |
| 并发审批延迟 | P50 **109.875 ms** / P95 **318.325 ms** / max 468.078 ms（复跑 P95 340.0 / 342.1 / 304.7 ms） | 含 2 ms Signal 假延迟 | 可选附注 |
| 并发重复提交 | 20 并发：映射行恒 1、脏写 0；自然竞态 5 轮中 3 轮抛 `IntegrityError`（`[1,1,0,5,0]`；复跑 `[3,7,11,3,6]` / `[8,0,6,0,0]` / `[14,7,8,10,0]`） | 缺陷如实标注；写「行唯一」不要写「无异常」 | 「同一 task_id 20 并发提交映射唯一（1 行），无脏写；竞态异常已记录为待修复项」 |
| 并发结算重复扣费 | 线程对齐模式 **6/10 轮出现（合计 41 次，max 19）**；自然竞争 **1/10 轮（合计 2 次，max 2）**；3 次复跑 aligned 4/4/4 轮（35/43/20 次）、natural 2/2/3 轮（3/26/3 次） | 缺陷如实标注；**不能写「重复扣费 0」** | 「TerminalHandler.settle 并发 20 线程：结算行唯一（恒 1 行）；但 `record_finish` 在事务外 `_finalize_quota` 窗口被重复调用——aligned 6/10 轮、natural 1/10 轮出现重复配额结算（复跑 4/4/4 与 2/2/3 轮），已定位为待修复竞态」 |

### 模块 2｜长短期记忆：召回评测与热缓存

| 指标 | 实测数值 | 口径 / 边界 | 可直接写进简历的一句话（示例） |
|---|---|---|---|
| 评测规模 | **50 用户 / 700 条 active 事实（含 100 条 superseded）/ 100 条查询** | 写作偏好、冲突覆盖、过时事实、干扰项 | 「自建 50 用户 × 700 条记忆事实、100 条查询的评测集」 |
| **Memory Recall@5（M1）** | **98/100 = 98%**（explain 100% / tone 100% / length 100% / focus 90% / global 100%）；过期事实泄漏 1/100 | InMemoryVectorIndex + 本地哈希 embedding，无 chromadb | 「长期记忆写入/召回链路 Recall@5 达 98%（含冲突覆盖与去重合并）……」 |
| 事实去重合并率 | 精确去重 **33.33%** + 语义合并 **33.33%** = **合计 66.67%**（300 条更新候选 → 200 条被去重/合并，100 条为新事实） | `merge_similarity=0.92` | 「……事实去重合并率 66.67%，被覆盖的旧事实自动 supersede」 |
| Redis 热缓存命中延迟 P95 | **12.52 ms**（2000 次采样，P50 7.01 ms，P99 17.49 ms）；冷查询 P95 25.60 ms | **fakeredis TcpFakeServer 回环 TCP + 真实 redis-py**，非真实 Redis | 「记忆召回 Redis 热缓存命中 P95 12.52 ms，热命中阶段向量索引查询 0 次」 |

### 模块 3｜高并发调度与限流

| 指标 | 实测数值 | 口径 / 边界 | 可直接写进简历的一句话（示例） |
|---|---|---|---|
| 60 并发 / 20 用户提交延迟 X | **P50 1138.3 ms / P95 1547.6 ms / max 1615.7 ms** | 本机回环 Flask threaded + fakeredis TCP 队列 + SQLite；非生产容量 | 「60 并发提交（20 用户）P95 1547.6 ms（本地回环隔离基准）」 |
| 5xx 错误率 | **0.00%（0/60）** | 场景 1 | 「高并发提交 5xx 错误率 0%」 |
| 单用户超限 429 拦截率 | 顺序 10 次：**50%（5/10）**；20 并发 burst：**75%（15/20）**；`load_test.py` 20 并发：85%（17/20） | 每用户 burst=5、20 rpm；`Retry-After: 30`，reason `rate_limit` | 「单用户超限 429 拦截率 50%–75%（按提交形态），429 均带 Retry-After」 |

### 模块 4｜故障接管与冷热归档

| 指标 | 实测数值 | 口径 / 边界 | 可直接写进简历的一句话（示例） |
|---|---|---|---|
| 短租约（10 s）强杀/重启 Worker 接管耗时 Y | **P50 = P95 = 10564.2 ms**（8 个在途任务，`Process.kill()` 2 个真实子进程；≈ lease 10 s + ~0.56 s 认领开销） | 真实子进程 + `XAUTOCLAIM` + fakeredis TCP 队列 | 「10 s 租约 Worker 被强杀后新 Worker 自动接管，接管耗时 P95 10.56 s」 |
| 最终完成率 | **100%（8/8）**，每任务 attempts=2 | 场景 B | 「在途任务 100% 完成（attempts=2：1 次被强杀 + 1 次接管完成）」 |
| 热表体积缩减 Z | **60.42%**（payload 口径：30,282,614 → 11,986,344 B）/ **59.19%**（VACUUM 后 SQLite 文件：31,555,584 → 12,877,824 B） | 1,000 条长文（正文 15–30 KB 均值 22.3 KB），归档 600 条（温 300/冷 300），热表留 400 条 | 「1,000 条约 22 KB 长文冷热归档后热表体积缩减 60.4%（VACUUM 后文件 59.2%）」 |
| 归档回读性能 | 缓存命中 **P95 0.684 ms**（P50 0.367 ms，P99 0.939 ms，1000 采样）；冷读（无缓存）P95 14.30 ms（P50 8.58 ms，200 样本） | fakeredis TcpFakeServer 回环；归档 600 条 / 37.7 s / 0 错误；gzip 压缩比 0.0817 | 「归档回读走 Redis 缓存命中 P95 0.68 ms（冷读 P95 14.30 ms），回读完整率 100%」 |

### 模块 5｜多租户权限与安全治理（ToolGate / 发布安全）

| 指标 | 实测数值 | 口径 / 边界 | 可直接写进简历的一句话（示例） |
|---|---|---|---|
| 越权访问用例拦截率 | **100/100 = 100%**（跨租户 20/20、跨部门 20/20、离职 20/20、调岗 20/20、角色权限不足 20/20） | 10 个入口（check_task_access / decide_access / rag_retrieve / write_section / plan_outline / research / review / approval_submit / approval_cancel / /api/tasks 路由），SQLite 隔离 | 「100 组跨租户/跨部门/离职/调岗/角色不足越权用例拦截率 100%」 |
| 通讯录变更事件触发撤权生效延迟 P95（P） | **103.52 ms**（P50 65.84 ms、P99 124.76 ms、max 128.97 ms；其中事件处理 P95 61.03 ms + 首次校验 P95 48.09 ms）；100 次事件（50 离职 + 50 调岗）事件后 100/100 被拒 | 本地 SQLite 实时查询成员关系；不含飞书事件投递网络时间 | 「飞书通讯录变更事件触发撤权，生效延迟 P95 103.5 ms（事件落库后下一次校验即拒绝）」 |
| 工具对抗用例拦截率 | **99/100 = 99%**（伪造身份参数 24/25、未确认发布 25/25、enforce 高危阻断 25/25、跨用户登录态 25/25） | Part B；唯一未拦截为 `X-User-Id` 头在强制鉴权模式下被信任 | 「100 组工具对抗用例（伪造身份参数 / 未确认发布 / enforce 阻断 / 跨用户登录态）拦截率 99%」 |
| 凭据进 Prompt 次数 | **0 次**（7 条 LLM Prompt 扫描：TS 4 + Python 3；canary cookie / api_key / token 全不出现）；产物检查 12 项 10 过、2 项凭据透传到 `workflow_task_params` 与 TS 启动载荷（不进 Prompt） | 记录型假 LLM + 真实 TS 内容链路 | 「带 canary 凭据的请求经真实 TS 内容链路，凭据进入 LLM Prompt 0 次」 |
| ToolGate 校验附加延迟 G（P95） | **17.26 ms**（P50 3.53 ms、P99 23.70 ms、max 29.06 ms；off 基线 P95 0.001 ms；附加 P95 +17.256 ms） | 本地回环 HTTP ToolGate 桩（无跨机 RTT）；enforce 模式 200 采样 | 「ToolGate enforce 校验附加延迟 P95 17.26 ms（本地回环桩口径，不含跨机 RTT）」 |
| 常态发布「选择器缓存命中 0 Token 比例」 | **仓库未实现选择器缓存（不适用）**；替代口径：**配置驱动发布 0 LLM token 比例 100%**（4 平台 × 20 次 = 80 次发布，LLM 调用 0 次 / 0 token，80/80 成功）；单实例 YAML 配置缓存命中率 98%，默认执行器每次新建 Publisher → 跨发布命中率 0% | 假 Playwright 页面替身；不能写成「Stagehand 选择器缓存命中 0 Token」 | 「常态发布采用配置驱动（无 LLM 选选择器），80 次发布 0 LLM token（100% 0-Token 发布）」 |

---

## 7. 结论与建议（下一步）

1. **可直接引用的正向结论**：断点续跑幂等（重复执行 0）、审批幂等（同 request_id 1 行 1 Signal、脏写 0）、Memory Recall@5 98%、60 并发调度 0 5xx、租约接管 100% 完成、归档体积缩减 60.4%、越权拦截 100%、工具对抗拦截 99%、凭据进 Prompt 0、ToolGate 附加延迟 P95 17.26 ms、配置驱动发布 100% 0-Token。
2. **必须如实标注的负向项**（面试被追问时能讲清楚）：并发结算重复扣费——aligned 6/10 轮（max 19）、natural 1/10 轮（max 2），3 次复跑 aligned 4/4/4、natural 2/2/3，时序敏感竞态（`record_finish` 在事务外窗口被重复调用）；重复提交自然竞争抛 `IntegrityError`；`ModelGuard fail-closed` 不可达时异常被吞导致放行；未绑定空间任务跨租户可读 / 审批不校验空间；旧版 Python 发布引擎共享遗留登录态；`USER_AUTH_REQUIRED=true` 时 `X-User-Id` 仍被信任 + 鉴权失败 500 / 降级 default；`compat.rag_retrieve` 丢失 `chunk_id` 致调研引用为空；`workspace_denied` 错映射 `internal_error`；显式额外参数（api_key/cookies）透传到 `workflow_task_params` 与 TS 载荷；仓库无 Stagehand 选择器缓存实现。
3. **环境边界声明（必须随数字一起给出）**：全部 4 个实验均为 **Windows 11 / Python 3.11.9 / 无 Docker / SQLite 临时库 + fakeredis TcpFakeServer 回环 TCP + 假 LLM + 假浏览器 / 本地回环 ToolGate 桩** 的本地模拟隔离底座；未使用真实 MySQL / Redis / Temporal / Chroma / 在线 LLM / 真实发布平台。若需 Docker 真机口径，应在 `docker compose` 环境用同一脚本重跑（脚本通过环境变量/路径隔离，本身不含 Docker 依赖）。
4. **复现**：见 §1.2 四条命令；原始 JSON 与报告同提交入库（`backend/scripts/bench_*.py`、`docs/benchmarks/results/*.json`、`docs/benchmarks/resume-metrics-report.md`）。脚本有缺陷时按「只完善测试、不修产品 bug」口径：上述发现均以基准输出（用例 / `additional_probes`）固定下来，未修改 `backend/services`、`routes`、`workflow-ts` 任何产品代码。（例外：2026-12-25 按用户要求落地「可答性门禁」时修改了 `backend/services/retrieval_pipeline_service.py`、`backend/services/chat/agent_dispatcher.py`，见 §10。）

---

## 8. 简历最终措辞（按 2026-12-25 再审结果精简）

原则：只保留**有直接实测数字支撑**的占位符；弱项（并发提交规模/延迟）、无实测支撑项（恢复后「Token 成本降 `[T2]%`」——基准只测了 LLM 调用次数 6→3 即 50%，未计量 token）、已被证伪项（「无答案拒答准确率 100%」——原 `no_answer_label_accuracy=1.0` 只是检查负样本标注为空（5 条 0 字段），未把负样本送入问答拒答链路；2026-12-25 补 `backend/eval/run_refusal_eval.py` 实跑 5 条负样本：默认阈值 `RAG_NO_ANSWER_THRESHOLD=0.008` 下拒答 **0/5**，见 §9；随后按用户要求实现输出前可答性门禁 + 二次检索并修正 `NOT_FOUND` 校验，同一脚本复跑为负样本拒答 **5/5**、正例误拒 **0/115**，见 §10）从原句子里删去，§8 第 3 段按 §10 实测重写。数字均来自 §2–§5 的同名 JSON 字段，并在句尾带环境口径。

**1. 持久化多 Agent 编排与记忆**
> 针对长文档协作在审批等待或重启时易丢状态、重试易重复写入及跨会话丢偏好的问题，设计长周期审批编排，业务产物先落库再推进工作流状态并配合幂等防重；构建跨会话长短期记忆与时间衰减召回（`eviction_score=confidence×0.5^(age/half_life_days)`，默认 half-life 90 天）。6 章节并发写作中途 3 章节中断，重启续跑恢复 P95 **147.35 ms**（P50 125.93 ms；本地 SQLite + 假 LLM 隔离基准，3 次独立复跑 P95 154.13–272.31 ms），已完成章节重复执行 **0 次**；20 并发审批零脏写、同 request_id Signal 恰好 1 次；跨会话记忆召回评测 **Recall@5 98%**（50 用户 / 700 条 active 事实 / 100 查询，本地哈希 embedding），事实去重合并率 66.67%，热缓存命中 P95 12.52 ms。

**2. 高并发调度与冷热归档**
> 针对长耗时任务阻塞在线接口、单用户挤占资源及历史正文拖慢主库的问题，将 API 与独立 Worker 解耦，通过 Redis Streams 队列租约接管、单用户令牌桶限流与跨进程 SSE 续传保障高可用，并落地热/温/冷分层归档与无感回读。短租约（10 s）Worker 进程被强杀后新 Worker 经 XAUTOCLAIM 自动接管，接管耗时 P95 **10.56 s**（8/8 在途任务完成，attempts=2）；单用户超限 429 拦截率 50%–75%（均带 Retry-After）；1,000 条约 22 KB 长文归档 600 条后热表体积缩减 **60.42%**（VACUUM 后文件 59.19%），归档回读缓存命中 P95 0.684 ms、冷读 P95 14.30 ms、回读完整率 100%。（原并发提交 `[N]`/`[X]` 为 60 并发 / 20 用户本地回环基准，量级偏小，不作为简历主指标。）

**3. 混合检索调优与幻觉控制**
> 针对纯向量检索在代码、表格与专有名词上漏召回的问题，构建关键词（BM25）+ 向量混合召回、查询扩展（QE）、RRF 融合、Cross-Encoder 重排与父子上下文扩展链路。仓库内置 120 条 Gold Query（15 文档 / 197 分块，115 正例 + 5 负例）离线评测：混合召回 + 查询扩展（RRF，bm25:vector=2.5:1）**Chunk Hit@5 97.4% / Document Hit@5 100% / MRR 0.886**（`backend/eval/gold_eval_qwen37_chroma.json`）；开启 Cross-Encoder 重排为 91.3% / 100% / 0.811（`backend/eval/gold_eval_qwen37_chroma_rerank.json`）；README 默认基线 59.1% / 52.3%，对照可见混合链路带来约 +38 pt 的 Chunk Hit@5 提升。针对检索到相关片段但证据不足以回答的问题，在输出前增加可答性门禁（实体/限定词/词覆盖校验，不可答时按缺失项改写查询二次检索，仍不可答则拒答 `NOT_FOUND`），实测 5 条负样本拒答率 **5/5**、115 条正例误拒 **0/115**（本地哈希 embedding + SQLite 离线 fixture，`backend/eval/refusal_eval_results.json`，见 §10）；抽取式答案的忠实度/引用准确率 **1.0**（2461 条 claim 全部逐字命中被引用 chunk、345 个引用 id 全合法，`backend/eval/faithfulness_eval_results.json`）。注：线上重排版本 MRR 低于纯 RRF，面试若追问，需说明系该评测集上重排未带来增益所致；落在 RRF 分数上的 `RAG_NO_ANSWER_THRESHOLD` 单独使用无效（§9），拒答由门禁负责。

**4. 多租户权限隔离与组织联动**
> 针对多用户文件缺少隔离、共享知识库权限治理及跨部门防越权问题，基于对象存储实现租户/用户/文档目录物理隔离，在检索前强制执行权限过滤（`list_accessible_documents` + metadata filter），打通企业 OIDC / 飞书 SSO 与组织架构增量同步，并在长任务恢复时动态复核成员身份。10 类入口 × 5 类越权（跨租户 / 跨部门 / 离职 / 调岗 / 角色权限不足）共 100 组对抗用例拦截率 **100%**；通讯录变更事件（如离职/调岗）触发撤权生效延迟 P95 **103.5 ms**（P50 65.8 ms，事件落库后下一次校验即拒绝；不含飞书事件投递网络时间）。注：另发现「未绑定空间（个人）任务跨租户可读 / 审批不校验空间 / 旧版 Python 发布引擎共享遗留登录态」等发现项，见 §5.4。

**5. Agent 工具治理与网关防护（ToolGate）**
> 针对 Agent 调用外部工具存在参数越权、凭据泄露及高危副作用失控的风险，建立统一工具契约与副作用分级审批，实现敏感身份与登录态的服务端静默隔离注入（`SilentInputResolver`），接入 ToolGate 工具网关按隔离 Session 执行策略阻断与全链路审计，并结合配置驱动的发布执行器实现低成本发布。100 组工具对抗用例拦截率 **99%**（未确认发布触发 25/25、enforce 模式高危调用阻断 25/25、跨用户登录态 25/25、伪造身份参数 24/25）；带 canary 凭据的请求经真实 TS 内容链路后**凭据进入 LLM Prompt 0 次**（7 条 Prompt 扫描）；ToolGate enforce 校验附加延迟 P95 **17.26 ms**（P50 3.53 ms，本地回环桩）；配置驱动发布 80/80 次全部成功且 **0 次 LLM 调用 = 100% 0-Token 发布**。注：仓库未实现 Stagehand/LLM 选择器缓存（`PUBLISH_STAGEHAND_ENABLED` 仅预留开关），故「选择器缓存沉淀/常态发布 0 Token」按配置驱动发布替代口径表述。

---

## 9. 拒答评测实跑（真正把 5 条负样本送入拒答链路，2026-12-25 补）

脚本：`backend/eval/run_refusal_eval.py`；结果：`backend/eval/refusal_eval_results.json`；单测：`backend/tests/test_refusal_eval.py`（5 条）。
背景：`run_gold_retrieval_eval.py` 的 `no_answer_label_accuracy=1.0` 只检查负样本 `relevant_document_ids` / `relevant_chunk_ids` 为空，从未把负样本送进问答链路。本脚本调用生产入口 `RetrievalPipelineService.retrieve()`（`/api/knowledge-base/query` 同一函数），读取 `gold_queries_aligned.jsonl` 的 5 条 `negative_case`（eval_111–115）与 115 条正例对照，记录每条 `no_answer` / `answer == "NOT_FOUND"` / `max_rrf_score`。

**环境与语料口径**：离线确定性子集——`DB_BACKEND=sqlite`、`DOCUMENT_EMBEDDING_PROVIDER=local_hash`、`DOCUMENT_VECTOR_STORE=sqlite`（无 Chroma / 无 Elasticsearch / Cross-Encoder 关闭 / `RAG_GENERATION_DEFAULT_ENABLED=false` / 多模态与 HyDE 关闭 / 查询缓存关闭），`top_k=5`，查询重写保持默认开启。原始 15 文档语料 zip 不在仓库，脚本默认用 `chunk_manifest.csv`（334 块的布局与 id）+ `ragas_eval*.json` 中保存的 chunk 全文（`retrieved_contexts` / `reference_contexts`，184/334 块，冲突 0）重建临时 SQLite fixture：197 个可检索块中 184 块为全文、13 块退回 manifest 的 180 字符预览（137 个 parent 块不在检索范围，仅影响 `parent_content` 扩展），table/image 共 30 块的 `search_text` 用 parser 自带构造器重建；`--db-path` 可直接指向已用 `import_eval_corpus.py` 导入的库（只读复制，不改源文件，已验证两次运行结果一致）。嵌入是本地哈希、无 QE 标签扩展，正例对照的 Chunk Hit@5 在 fixture 上只有 25.2%（非 §8 的 97.4%，不可与 `gold_eval_qwen37_chroma.json` 的绝对分数对比），但 15 文档 / 197 块 / 正负例均在正常召回，足以检验拒答判定。

### 9.1 改造前：`RAG_NO_ANSWER_THRESHOLD` 单阈值（`--mode threshold_only`，复跑提交 `b7b6608` 的语义）

| 项 | 实测 | 说明 |
|---|---|---|
| 5 条负样本拒答率（默认 `RAG_NO_ANSWER_THRESHOLD=0.008`） | **0/5 = 0%** | 5 条均返回 5 条 citations 且 `no_answer=false`、`answer != NOT_FOUND` |
| 负样本最高 RRF 分数 | eval_111 **0.038206**、eval_112 **0.038351**、eval_113 **0.038616**、eval_114 **0.036244**、eval_115 **0.016393** | eval_115 仅向量路召回（无 BM25 命中），仍高于 0.008 |
| 正例误拒率（对照） | **0/115** | 正例 115 条均返回答案 |
| 正例最高 RRF 分数分布 | min **0.022951**、P5 0.03726、P10 0.037374、median 0.038095、P95 = max 0.039344 | 与负样本区间 0.0164–0.0386 大面积重叠 |
| 阈值扫描（按记录的 `max_rrf_score` 解析重算） | 0.008–0.016：拒 0/5、误拒 0/115；0.02–0.036：拒 1/5、误拒 0→5/115；0.039：拒 5/5、误拒 97/115；0.04：拒 5/5、误拒 115/115 | 「零误拒下最多拒 1/5」（阈值 0.022951）；「拒全 5 条负样本需 0.038617，此时误拒 93/115」 |
| 耗时 / 复现 | 单次约 17–34 s（含 fixture 构建）；连续两次复跑数字完全一致 | `.venv/Scripts/python.exe eval/run_refusal_eval.py --mode threshold_only` |

结论：在 RRF 分数口径下**单一全局阈值无法区分负样本与正样本**——负样本最高 RRF 0.0386 与正例中位数 0.0381 重叠，默认阈值 0.008 实际上不会拒答任何一条；RRF 分数是各路排名倒数之和，与绝对相关度无关，所以需要另一路「证据是否覆盖问题」的判据（见 §10）。下表「改造前」列即该行实测，供对照。

| 项 | 改造前（单阈值） | 改造后（可答性门禁，§10） |
|---|---|---|
| 5 条负样本拒答率 | 0/5 | **5/5** |
| 115 条正例误拒率 | 0/115 | 0/115 |

---

## 10. 可答性门禁改造与忠实度评测（2026-12-25，按用户要求实现）

### 10.1 改动（产品代码）

`backend/services/retrieval_pipeline_service.py`：
- **输出前可答性门禁 `_assess_answerability(query, results, documents_by_id)`**：对 top-k 候选证据（content + parent_content + 文档名 + 文档摘要）做三项确定性检查——① 问题内容词（去掉停用词、意图词、限定词、`doc_xxx` 及其拆词）在证据中的覆盖率 `< RAG_ANSWERABILITY_MIN_COVERAGE`（默认 0.5）；② 问题中的命名实体（句中大写词、全大写缩写、带版本号名称）在证据中缺失；③ 问题中的绝对/限定词（every / always / never / complete / official / exactly / universal / entire / guarantee 等）在证据中缺失。任一不通过即 `answerable=false` 并给出 `reasons`（`no_results` / `missing_entities` / `missing_qualifiers` / `low_term_coverage`）。
- **二次检索（requery）**：不可答时把缺失实体与缺失词追加到原查询后重跑一次 `_retrieve_candidates`（`RAG_ANSWERABILITY_REQUERY_ATTEMPTS`，默认 1，可传 `options.answerability_requery_attempts`），再判一次；仍不可答或覆盖率未提升则保留原结果并拒答。每次尝试写入 `trace.answerability.requery_log`。
- **拒答发生在所有输出路径的共同出口**：判定在 `_generate_answer` 之前——不可答时不生成答案，`answer="NOT_FOUND"`、`no_answer=true`，且 `results` 置空（避免不读 `no_answer` 的调用方，如 workflow research，拿到未作答证据）；`trace.answerability` 记录 `enabled/refused/reasons/term_coverage/missing_*/requery_attempts/candidate_count/max_rrf_score`，审计日志落库。
- **`_validate_answer` 修正**：答案本身是 `NOT_FOUND`（大小写不敏感）时直接返回 `NOT_FOUND`，不再把它当作「缺引用」追加 `Sources: [...]`（原 bug 会让 LLM 的拒答被改写成带引用的答案，外层 `no_answer` 判定随之失效）。
- 开关：`options.answerability` / `RAG_ANSWERABILITY_DEFAULT_ENABLED`（默认 `true`，设 `false` 回到改造前行为，用于 A/B 对照）；`.env.example` 已补 3 个变量。

`backend/services/chat/agent_dispatcher.py`：`retrieve_knowledge_base` 原来以 `document_ids=` / `generate_answer=` 直接调 `retrieve()`，而 `retrieve()` 只接受 `(query, principal, top_k, options)`，运行期抛 `TypeError` 被 `except Exception` 吞掉、恒返回空结果；改为 `options={"generate_answer": False}`，用 `document_ids` 在结果侧过滤 `document_id`，字段改用 `citation_chunk_id` / `document_name` / `rrf_score`。

单测：`backend/tests/test_answerability_gate.py`（9 条：`_validate_answer('NOT_FOUND')`、缺失实体+低覆盖、限定词、可答正例、`retrieve()` 拒答且 `results=[]`、`answerability=false` 开关、requery 恢复、requery 次数=0、`agent_dispatcher` 契约）。

### 10.2 实跑结果（`backend/eval/run_refusal_eval.py` 默认 `full` 模式，同一 fixture/环境）

| 项（实验标签） | 实测 | 说明 |
|---|---|---|
| A 基线：`threshold_only`（关闭门禁） | 拒答 0/5、误拒 0/115 | 与 §9.1 一致 |
| B 门禁（`full`，含 1 次 requery） | 负样本拒答 **5/5 = 100%**、正例误拒 **0/115 = 0%**，5/5 均由 `answerability` 拒答 | `refusal_eval_results.json`：`negative_refused=5`、`negative_refused_by_answerability=5`、`positive_refused=0`；拒答时 `results=[]`、`answer="NOT_FOUND"` |
| 5 条负样本拒答原因 | eval_111 `missing_entities`(Kubernetes)+`low_term_coverage`(0.25)；eval_112 `missing_entities`(Redis, Streams)+`missing_qualifiers`(complete)+低覆盖(0.167)；eval_113 `missing_qualifiers`(every)；eval_114 `missing_entities`(GPT-5.1)+`missing_qualifiers`(official)；eval_115 `missing_entities`(Vue)+`missing_qualifiers`(complete)+低覆盖(0.0) | eval_113 靠限定词「every」拦截：语料有 OCR/embedding 对比表，但没有「全面优于」的证据 |
| C 二次检索成功率 | **0/5 负样本被二次检索救回**（`requery_attempts.total=5`、`mean=0.042`、`max=1`；5 条各 1 次 requery） | 语料本来就没有 Kubernetes/Redis/Vue/GPT-5.1 的证据，requery 把缺失词拼进查询后覆盖率未提升；requery 的恢复能力用单测 `test_requery_recovers_when_second_retrieval_covers_missing_entity` 验证（二检命中后放行） |
| D 平均检索次数 / 延迟 | 正例 115 条仅首轮检索（平均 1.0 次），延迟 P50 **114 ms** / P95 **166 ms** / max 388 ms；负样本含 1 次 requery，P50 **202 ms** / P95 **263 ms** | 同机本地 SQLite + local_hash（离线 fixture，非生产容量口径）；改造前 `threshold_only` 正例 P50 124 / P95 162 ms，同轮对照无显著变慢 |
| 正例 115 条覆盖分布 | `answerable=true` 115/115；内容词覆盖 min 0.5（仅 `document_recall` 类）、中位 1.0 | 正例无命名实体、无限定词，门禁零误杀；另手工测 12 条中文真实问法全部放行、3 条中文负样本（Kubernetes/Redis/Vue）全部拒答 |

### 10.3 忠实度评测（`backend/eval/run_faithfulness_eval.py`，结果 `backend/eval/faithfulness_eval_results.json`）

背景：此前仓库没有任何一次对「生成答案」跑过忠实度评测——`ragas_eval_*.json` 的 `response` 字段填的是 gold `expected_answer`，`run_ragas_eval.py` 的 `--mode llm` 定义了 `Faithfulness` 但从未运行（本机未安装 `ragas` / `transformers` / `torch`，也无 LLM key）。

| 项 | 实测（抽取式，`generation=extractive`，默认路径） | 说明 |
|---|---|---|
| 评测对象 | 120 条 gold（115 正例给出答案，5 负例被门禁拒答） | 默认 `RAG_GENERATION_DEFAULT_ENABLED=false`，答案为 top-3 被引用 chunk 原文拼接 |
| claim 总数 / 被引用 chunk 支持数 | **2461 / 2461（100%）**，`faithfulness_substring=1.0` | 拆句（按行）后逐句做规范化子串匹配，检查该句是否逐字出现在被引用 chunk 的 content 中 |
| 交叉验证指标 | `faithfulness_substring_any_result=1.0`（任一 top-k 结果）、token 重叠 ≥0.8 代理 **2461/2461 = 1.0** | 三个口径一致 |
| 引用 ID 合法性 | **345/345 = 100%**（`citation_ids_illegal=0`） | 答案末尾 `Sources: [id] ...` 中的 id 全部属于本次 `results` |
| 引用内容对齐 | **345/345 = 100%** | 每个引用 id 的 content 都出现在答案正文中 |
| 含 `Sources:` 后缀的答案 | 115/115 | 无缺引用的答案 |
| LLM/NLI 蕴含判定（RAGAS Faithfulness 口径） | **SKIP** | `nli_judge.status=SKIP`：无 LLM key（`OPENAI_API_KEY`/`GOOGLE_API_KEY` 未配置）、`ragas` 未安装、`transformers/torch` 未安装（无本地 NLI 模型）。按口径 SKIP 不算通过，**「LLM 生成答案的忠实度」仍无实测数字** |
| `generation=llm` 分支 | 本机无 LLM 可用 → 走同一抽取式回退，数字与 extractive 相同（115 正例，2461/2461） | 有 LLM key 后 `--generation llm` 重跑同一脚本，届时才有生成式答案的忠实度 |

### 10.4 结论与局限

1. **可答性门禁成立**：在离线固定 fixture 上，输出前门禁把 5 条负样本拒答率从 0/5 提到 **5/5**，115 条正例**零误拒**，仅负样本多跑 1 次检索（P95 263 ms）。门禁是纯规则（实体/限定词/词覆盖），不依赖 LLM，无额外 Token 成本。
2. **requery 在本语料上救不回负样本**（0/5）是预期内：负样本问的是语料里根本不存在的实体（Kubernetes/Redis Streams/Vue/GPT-5.1），扩大召回找不到就是找不到；requery 的价值在「缺失词其实存在于语料另一处」的场景，单测已验证。
3. **忠实度（抽取式）1.0 是构造性结论**：答案就是被引用 chunk 原文的拼接，子串检查只能证明「没被改写/没编造」，不能替代对 LLM 生成答案的 NLI 蕴含判定；后者因本机无 LLM/NLI 环境记 SKIP，未得数字。
4. **局限（必须如实说明）**：正例 115 条是模板化问法（`What does the main section in doc_X explain?` 等），门禁对中文自由问法只做了 12 条正例 + 3 条负样本的抽样（全对），尚未在真实用户问句分布上系统评测；`RAG_ANSWERABILITY_MIN_COVERAGE=0.5` 与限定词表是针对本集调定的超参，换语料需重新校准；生成式（LLM）分支的拒答与忠实度均未实跑。
