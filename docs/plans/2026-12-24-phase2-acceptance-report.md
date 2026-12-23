# 阶段 2 验收报告：灰度前迁移（剩余生成节点迁 TS、审计/成本、多租户隔离、质量回归）

> 对应方案：`docs/plans/2026-12-23-durable-workflow-stagehand-plan.md` §7 阶段 2、§7.1–7.3、§8.3 阶段 2、§9.1、§10 阶段 2。
> 提交：QA 回归修复单独提交为 `db93b23`（紧接 `5c53ec1`）；阶段 2 主体为紧随 `db93b23` 的本地 `master` 提交。
> 说明：本机无 Docker daemon / MySQL / Redis / 真实 LLM，以下验证均为 SQLite + 确定性兜底 + httpx MockTransport；
> 真实 Temporal/Redis/MySQL 联调与压测需在有依赖的环境执行（脚本与判据已就绪，见 §5）。

## 1. 本阶段交付内容

### 1.1 剩余生成节点迁移到 TS 主链路

| 节点 | 阶段 1（兼容 Activity） | 阶段 2（TS 主链路） | 文件 |
| --- | --- | --- | --- |
| 大纲 `outline` | Python `compat.plan_outline` | TS `generateOutline` → `llm_generate` 工具（Python `LlmGateway`，ModelGuard/审计/成本），不可用时确定性大纲（1/3/4/6 章节） | `workflow-ts/src/agents/content-agents.ts`、`src/activities.ts` |
| 调研 `research` | 无 | TS `conductResearch`：LLM 生成检索词（或规则）→ `rag_retrieve` 工具（版本化受权限约束 RAG）→ 引用去重 → LLM 蒸馏摘要（或规则兜底），失败不阻塞主链路 | 同上；Python 等价实现 `services/workflow_engine/research.py` |
| 章节写作 `write_section` | Python `compat.write_section` | TS 调度 `rag_retrieve` + `write_section` 工具（沿用阶段 1），并携带调研摘要（`research_summary`）作为上下文 | `src/workflows/blog-generation.ts` |
| 组装 `assemble` | Python `compat.assemble` | TS 侧拼装 markdown + 经兼容接口落库（幂等按主键直接查询，修复无请求上下文时 `get_history` 归属过滤导致的重复插入） | `services/workflow_engine/compat.py` |
| 审校 `review` | 无（旧链在 Python ReviewerAgent） | TS `reviewDocument`：客观指标（字数/章节覆盖/有效引用/代码块）+ LLM 复核合并规则硬性问题（章节缺失/字数严重不足不允许被模型高分掩盖），降级时规则兜底 | `workflow-ts/src/agents/content-agents.ts`、`services/workflow_engine/review.py` |

- 节点顺序：`大纲 → 人工确认（Signal）→ 调研 → 章节写作（rag_retrieve + write_section，受限并发）→ 组装 → 审校 → 终态回写`。
- 开关（回滚安全）：`WORKFLOW_TS_RESEARCH`、`WORKFLOW_TS_REVIEW`、`WORKFLOW_TS_COMPAT_OUTLINE`（默认 `true/true/false`，由 `handoff.build_ts_payload` 下发给 TS 的 `params`）。
- 调研/审校失败只标记 `degraded`，不阻塞主链路；最终 `complete` 事件带 `review_score`、`review_approved`、`degraded`。

### 1.2 模型与工具审计、成本观测、错误映射

- **新增表**（`workflow_engine/store.py`）：
  - `workflow_llm_calls`：每次模型调用（`purpose`/`model`/`status`/`prompt_tokens`/`completion_tokens`/`total_tokens`/`cost_usd`/`latency_ms`/`degraded`/`error`/租户/空间/owner）；
  - `workflow_node_audit`：TS 主链路各节点调用记录（`node`/`logical_step_id`/`engine`/`status`/`attempts`/`duration_ms`/`tool`/`degraded`/`payload`）。
- **模型网关**（`services/workflow_engine/llm_gateway.py`）：`LlmGateway.call` 统一入口——优先 Python `LLMService.chat`（沿用 ModelGuard 网关与重试），不可用时 OpenAI 兼容 `MODEL_GATEWAY_URL`，都不可用则确定性降级并记录 `degraded=1`；成本按 `LLM_PRICE_TABLE_JSON`/内置单价表估算（token 缺失时按 CJK/字符近似）；错误分类 `llm_timeout`/`llm_rate_limited`/`llm_unavailable`/`invalid_input` 并映射 `retryable`。
- **错误契约**：`ERROR_CODES`（`tenant_denied` 403、`permission_denied` 403、`workspace_denied`、`invalid_input` 400、`llm_timeout` 504 retryable、`llm_rate_limited` 429 retryable、`degraded_fallback`、`internal_error` 等）；内部接口按 `error.http_status` 返回状态码。
- **内部接口**（`routes/internal_workflow_routes.py`，均需 HMAC 签名）：
  - `POST /internal/workflow/compat/research`、`POST /internal/workflow/compat/review`、`POST /internal/workflow/compat/llm`；
  - `POST /internal/workflow/audit/node`（TS 节点审计上报，202）；
  - `GET /internal/workflow/audit/<task_id>`（成本汇总 + LLM 调用 + 节点审计）。
- **TS 工具注册表**新增 `research` v1（`kb:read`）、`review` v1（`generate:write`）、`llm_generate` v1（`generate:write`），含超时/重试/幂等/权限策略；`generation-agent.ts` 分派到上述内部接口。
- **成本观测**：`WorkflowStore.cost_summary(task_id)` 汇总 LLM 调用数/Token/成本/降级数与按用途分桶。
- **端到端监控**（`services/workflow_engine/observability.py`）：
  - `/health` 的 `components` 增加 `workflow_engine` 与 `workflow_ts`（仅 `WORKFLOW_ENGINE=temporal` 时探活 TS 控制面 `/internal/workflows/health`；未启用为 `skipped`，不回退健康状态）；
  - `GET /api/workflow/metrics`（仅管理员 403）：任务映射状态分布、待审批数、待投递事件与尝试次数、未投递审批、终态结算分布与未结算配额、终态同步延迟（avg/max）、LLM 调用/Token/成本/降级、节点审计状态分布；
  - `GET /api/workflow/tasks/<task_id>/trace`（本人或管理员）：按任务 ID 聚合映射/结算/审批/事件/LLM 调用/节点审计/成本，用于失败任务定位到组件。

### 1.3 多租户隔离（§7.1 / §5）

- **服务端身份**：`UserContext` 增加 `tenant_id`、`workspace_id` 字段与令牌 claims（`issue_token(..., workspace_id=, tenant_id=)`）；`build_identity` 优先取认证会话 claims，业务 payload 仅在无会话时兜底。
- **任务访问校验**（`compat.check_task_access`，被 `plan_outline`/`write_section`/`assemble`/`rag_retrieve`/`research`/`review`/`llm`/审批/取消统一调用）：
  1. 调用方租户与持久化任务映射不一致 → `tenant_denied`（403）；
  2. 任务绑定空间时：当前成员关系必须 `active`（等待审批期间调岗/离职/移出空间 → 立即拒绝），并按空间角色校验所需权限（`kb:read`/`generate:write`/`task:approve`/`task:cancel`）；同空间其他成员按角色放行（如 approver 可审批）；
  3. 未绑定空间的历史/个人任务：仅所有者或 admin 可访问；
  4. admin 跨租户/空间不受成员限制（但租户不一致仍拒绝，跨租户需管理员在自身租户内操作）。
- **审批与取消**（`ApprovalHandler.submit_approval/cancel`）：新增 `actor/tenant_id/is_admin` 参数并在落库与投递 Signal 之前复核权限，拒绝返回 403 `workspace_denied`/`permission_denied`，不投递 Signal；路由 `blog_routes._resume_via_temporal`、`task_routes.cancel_task` 透传当前用户上下文。
- **检索 principal 实时解析**（`compat._principal_for`）：角色/空间成员关系每次检索时从当前授权表解析（撤权/降级后立即生效），不信任调用方传入的身份；RAG 降级（`retrieval_unavailable`）继续 fail-open 返回空结果并记审计 `degraded`。
- **工作空间服务**（`services/workspace_service.py`，阶段 2 提供数据层与判定，阶段 3 补完整 API/前端/飞书同步）：
  - `workspaces`、`workspace_members` 表；`WorkspaceService`：`create_workspace`（`(tenant_id,name)` 幂等）、`list_for_user`、`list_all`、`upsert_member`（角色 `admin/creator/approver/member`）、`remove_member`（置 removed）、`is_member`、`permissions_for`（角色→权限映射）、`roles_for_member`（映射检索 ACL 维度 `workspace:<role>`/`ws:<id>`）、`ensure_personal_workspace`（历史个人资源映射为仅本人可访问的个人空间）。
  - `check_workspace_access` 供任务访问与后续路由复用。

### 1.4 灰度前验证产物（§7.1–7.3 / §10）

| 产物 | 脚本 | 说明 |
| --- | --- | --- |
| 质量回归对照 | `scripts/workflow_quality_eval.py` | 固定 3 类样本（资料充分/资料缺失/人工改纲）× 旧链 vs TS 主链路节点；输出章节覆盖、字数达成率、有效引用、审校得分、关键事实命中率、成本、延迟与差异；`--threshold metric=N` 判定可接受退化；支持 JSON 报告 |
| 混合负载逐档加压 | `scripts/workflow_mix_load.py` | `generate`/`approval` 混合、`--levels 2,4` 逐档；统计接受率、429 限流率、完成率、提交 P95、SSE 到终态 P95、积压深度（`/api/queue/stats` 可用时）、按租户/按类型明细；标记首次出现限流或积压的档位 |
| 备份与恢复演练 | `scripts/workflow_backup_restore_drill.py` | SQLite online backup 业务库 + 产物 sha256 清单 → 恢复到隔离目录 → 校验映射数量与身份字段、终态对账（结算 vs `task_queue.status`）、待审批任务与 workflow_id、未投递审批/待投递事件、产物清单与权限位、DB 哈希一致；记录 RTO。Temporal 备份范围与验证方式写入演练记录（`pg_dump -U temporal temporal`；恢复后按 `workflow_id` describe 对账） |
| 观测指标 | `observability.metrics_snapshot` / `/api/workflow/metrics` | 积压/待审批/终态同步延迟/事件补发/审批补投/LLM 成本与降级 |

**本机实测记录（2026-12-24，SQLite、无 LLM/RAG 服务 → 两条链均确定性兜底）**：
- 质量回归：3 样本全部通过（`violations=0`），旧链与 TS 链指标差异均为 0（同一确定性兜底），关键事实命中率：资料充分 0.333、资料缺失 0.0、人工改纲 1.0；平均延迟旧链 561ms / TS 链 562ms；无 LLM 成本（`degraded_samples=3` 属预期，配置真实模型后重跑即为真实对照）。报告样例输出见 `backend/logs/qeval_report.json`（本地运行产物，未入库）。
- 备份恢复演练：备份 0.026s、恢复 0.016s、校验 0.008s，RTO≈0.05s，`passed=true`（开发库当前无在途工作流映射；测试 `test_backup_restore_drill_roundtrip` 用含待审批任务/终态结算/未投递审批/产物文件的样本验证了完整路径）。
- 混合负载：脚本与辅助函数已单测（本机无运行中的后端/Redis/Temporal，未执行真实压测；需在有依赖环境执行 `python scripts/workflow_mix_load.py --base-url ... --levels 2,4` 并保存报告）。

## 2. 测试结果

| 范围 | 命令 | 结果 |
| --- | --- | --- |
| 阶段 2 Python 测试 | `pytest --no-cov tests/test_workflow_phase2.py tests/test_workflow_clean_checkout.py` | 31 passed（llm_gateway 审计/成本/错误分类/HTTP 网关降级；research 规则+LLM+降级+幂等+跨租户拒绝；review 指标/规则/LLM 合并硬性问题/兜底/幂等；工作空间成员与撤权；审批/取消 403；检索 principal 实时角色；内部接口签名/403/审计/成本汇总；观测指标与 /health 组件；脚本单测）+ `test_workflow_clean_checkout.py` 1 passed |
| 阶段 1 + 回归 | `pytest --no-cov tests/test_workflow_engine.py tests/test_workflow_phase2.py tests/unit/test_db_dialect.py tests/test_deploy_config.py tests/test_user_isolation.py tests/test_worker_runtime.py tests/test_queue_redis.py tests/api/test_101_113_interrupt_api.py tests/test_user_quota.py` | 198 passed / 5 skipped（MySQL 真实集成 skip） |
| API | `pytest --no-cov tests/api` | 47 passed / 2 skipped |
| workflow-ts | `npm run typecheck && npm test` | tsc 干净；vitest 24 passed（新增 content-agents 10 条：确定性大纲/规范化/llmGenerate 路由/调研查询与摘要文本/审校指标与规则/LLM 降级兜底/合并硬性问题/用量汇总） |
| 后端全量 | `pytest -m "not llm"`（忽略缺依赖的 4 个文件） | 见 §4 |

### 修复的既有缺陷（QA 回归）

- **干净检出 `backend/data/` 不存在时 `/api/tasks/<id>/resume` 返回 503**：`connection.connect` 仅对 `db_path=None` 建目录；已改为对显式 SQLite 路径也 `mkdir(parents=True, exist_ok=True)`，`default_workflow_db_path()` 同样先确保目录存在。回归测试在 `tests/test_workflow_clean_checkout.py`（2 passed）；`tests/api/test_101_113_interrupt_api.py` 9 passed。
- **`compat.assemble` 幂等判断在内部回调（无请求用户上下文）下失效**：改为按主键直接查询 `history_records`，避免重复插入 `UNIQUE constraint failed`；`TerminalHandler._register_artifacts` 同步修正。

## 3. 配置变更（`.env.example`）

```
WORKFLOW_TS_RESEARCH=true          # 调研节点在 TS 主链路执行
WORKFLOW_TS_REVIEW=true            # 审校节点在 TS 主链路执行
WORKFLOW_TS_COMPAT_OUTLINE=false   # true 时大纲回退 Python 兼容 Activity
WORKFLOW_LLM_GATEWAY=python        # 模型调用后端（python LlmService/ModelGuard；不可用时尝试 MODEL_GATEWAY_URL）
MODEL_GATEWAY_URL= / MODEL_GATEWAY_API_KEY=
LLM_PRICE_TABLE_JSON=              # 模型单价覆盖（USD/1K tokens）
WORKFLOW_HEALTH_ENABLED=true       # /health 聚合 workflow_ts 探活（WORKFLOW_ENGINE=temporal 时生效）
WORKFLOW_RECONCILE_INTERVAL_SECONDS=30
```

## 4. 未完成 / 需在有依赖环境执行的事项

- 真实 Temporal + Redis + MySQL 的混合压测（`workflow_mix_load.py`）、真实模型的质量回归（`workflow_quality_eval.py` 配置 LLM/RAG 后）与告警样例记录：本机无 Docker daemon/MySQL/Redis。
- 飞书 SSO/OIDC 登录、飞书部门→workspace 同步、前端空间切换与写作工作台改版：按方案 §9.3 属阶段 3（本阶段已交付 `workspace_service` 数据层与权限判定，以及任务令牌 claims 支持）。
- 阶段 3：按租户/空间控制新任务流量（灰度）、运营查询/失败定位/取消/受控重试入口、跨版本审批与回滚验证。
- 阶段 4：企业审核流迁 TS、Stagehand 接入（账号隔离、发布确认、远端回执对账）。
