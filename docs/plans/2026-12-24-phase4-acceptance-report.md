# 阶段 4 验收报告：企业审核流迁 TS + Stagehand 账号隔离 / 发布确认 / 回执对账

> 对应方案：`docs/plans/2026-12-23-durable-workflow-stagehand-plan.md` §7 阶段 4（独立扩展）、§8.3 阶段 4（扩展）、§5/§8.1（工具授权与副作用确认）。
> 提交：阶段 4 为本地 `master` 提交 `b8e3759`（紧随阶段 3 `bd58d97`）。
> 说明：本机无 Temporal Server / 真实浏览器平台账号 / 真实 ModelGuard / 真实飞书；后端验证为 SQLite + 注入的 TS 客户端与回执探测，
> TS 侧以 vitest 覆盖规则与内部控制 API（真实 Temporal 行为由确定性规则与 Workflow 代码结构保证，未连真实 Temporal 跑回放）。

## 1. 本阶段交付内容

两条链路分别实现、分别验收，均接入 §8.1 统一工具契约。

### 1.1 统一工具契约（TS 工具注册表 + 分派器）

| 工具 | 版本 | 权限 | 策略 | 说明 |
| --- | --- | --- | --- | --- |
| `enterprise_retrieve` | v1 | `kb:read` | 幂等、无副作用、2 次退避 | 企业审核流检索（部门 + 显式文档 ID 授权） |
| `enterprise_draft` | v1 | `generate:write` | 幂等、无副作用、2 次退避 | 仅依据授权资料生成带 `[document_id:chunk_id]` 引用的草稿 |
| `publish_account_resolve` | v1 | `publish:write` | 幂等、无副作用 | 服务端解析隔离账号（不信任调用方路径） |
| `publish_confirm` | v1 | `publish:confirm` | 幂等、无副作用 | 显式发布确认回执（未确认不得发布） |
| `browser_publish` | v1 | `publish:write` | `sideEffect=true`、`confirmationRequired=true`、`reconcileBeforeRetry=true`、`maxAttempts=1` | 浏览器发布（Stagehand / Playwright 配置驱动）；超时/网络错误不重试而是结果未知→对账 |
| `publish_reconcile` | v1 | `publish:write` | 幂等、无副作用 | 远端回执对账（本地账本 + 远端探测） |

文件：`workflow-ts/src/tools.ts`（`ToolPolicy` 增加 `confirmationRequired / reconcileBeforeRetry`）、
`workflow-ts/src/agents/generation-agent.ts`（分派到 `/internal/workflow/enterprise/*` 与 `/internal/workflow/publish/*`）。

### 1.2 企业审核流迁移到 TS Temporal（旧 LangGraph 执行器保留为回落）

| 能力 | 实现 | 文件 |
| --- | --- | --- |
| TS Workflow | `enterpriseReviewWorkflow`：检索 → 草稿 → 等待人工审核（Signal，round + request_id 去重，旧轮次忽略）→ approve/revise/reject；revise 产生新轮次重新出草稿，超 `max_rounds` 转失败；支持 cancel Signal / Temporal 取消；查询 `state` 暴露 `awaiting_round/current_round/revision_round/stage` | `workflow-ts/src/workflows/enterprise-review.ts`、`enterprise-rules.ts` |
| Activities | `enterpriseRetrieveActivity / enterpriseDraftActivity / enterpriseRecordAwaitingActivity / enterpriseApplyDecisionActivity / enterpriseBeginRevisionActivity / enterpriseFailActivity / enterpriseCancelActivity` | `workflow-ts/src/activities.ts` |
| Temporal 网关与内部 API | `startEnterpriseWorkflow`（稳定 `enterprise-<run_id>`）/ `signalEnterpriseApproval` / `describeEnterpriseWorkflow` / `cancelEnterpriseWorkflow`；HTTP `/internal/workflows/enterprise[/<id>/(signal/approval\|cancel)]`（HMAC，旧网关缺方法返回 503） | `workflow-ts/src/temporal.ts`、`server.ts` |
| Python 运行时（不依赖 LangGraph） | `retrieve_for_run`（部门 + 显式文档 ID 授权，失败降级为空结果）、`draft_for_run`（按修订轮次幂等、LLM 不可用可追溯回退）、`record_awaiting`（写回 `pending_review/pending_approval_round` + 飞书通知）、`apply_decision`（approve/revise/reject；`request_id` 幂等；旧轮次 409；修订超限转失败）、`begin_revision / fail_run / cancel_run` | `backend/services/enterprise_runtime.py` |
| 内部回调 | `/internal/workflow/enterprise/{retrieve,draft,awaiting,decision,begin-revision,fail,cancel}`（服务间 HMAC，跨租户 403） | `backend/routes/internal_workflow_routes.py` |
| 对外 API（引擎选择 + 保留回落） | `ENTERPRISE_WORKFLOW_ENGINE=python`（默认，旧 LangGraph 执行器）/ `temporal`（TS Workflow；启动失败 `handoff_failed`，启动结果未知先查再重试）；请求显式 `engine` 覆盖；审批/取消在 temporal 运行上走 Signal/取消（`delivered` 503 可重试，同 `request_id` 幂等 200）；python 运行保持原同步状态机 | `backend/routes/workflow_routes.py`、`backend/services/workflow_engine/client.py` |
| 存储迁移 | `enterprise_workflow_runs` 增加 `engine / workflow_id / tenant_id / workspace_id / pending_approval_round / approval_round / revision_round / last_request_id`；`SqlWorkflowStore` 启动时幂等补列（旧表可平滑升级） | `backend/services/enterprise_workflow.py` |

### 1.3 Stagehand 浏览器发布：账号隔离 / 显式确认 / 回执对账

| 能力 | 说明 | 文件 |
| --- | --- | --- |
| 账号隔离 | `resolve_account_ref(tenant, workspace, user, platform, account_id)` = 确定性作用域目录（`t_<tenant>__w_<ws>__u_<user>__a_<account>__<hash8>`）；登录态路径必须在 `PUBLISH_ACCOUNT_STATE_DIR` 之下（片段清洗防穿越）；未绑定直接拒绝（`account_not_bound`），默认不回落共享账号；仅 `PUBLISH_ACCOUNT_LEGACY_SHARED=true` 才允许遗留共享兜底并标记 `isolated=false` | `backend/services/publish_job_service.py`、`publish_account_service.py` |
| 绑定接口作用域化 | `/api/publish/accounts`、`/accounts/bind`、`/accounts/<platform>`（DELETE）按当前会话/请求头作用域读写隔离目录（绑定需 `publish:write`） | `backend/routes/publish_routes.py` |
| 发布作业与显式确认 | `/api/publish`、`/api/publish/blog/<id>`、`/api/publish/stream` 默认创建发布作业并返回 **202 `pending_confirmation=true`**（不立即发布；Temporal 启动，结果未知先查再重试）；作业进入 `awaiting_confirmation`（`pending_confirmation_round=1`）。`POST /api/publish/jobs/<id>/confirm` 需 `publish:confirm`（空间角色：admin/approver），按 `(round, request_id)` 去重；未确认时 `execute` 返回 `confirmation_required` 且不调用浏览器；`reject` 不发布 | 同上、`backend/services/workspace_service.py`（新增 `publish:write / publish:confirm` 权限：admin/creator 有 write，admin/approver 有 confirm） |
| 作业查询/取消/对账 | `GET /api/publish/jobs`、`GET /api/publish/jobs/<id>`（作业 + 尝试记录）、`POST /api/publish/jobs/<id>/cancel`、`POST /api/publish/jobs/<id>/reconcile`；跨租户/非成员 404，成员查看同空间 | `backend/routes/publish_routes.py` |
| TS Publish Workflow | `publishStagehandWorkflow`：账号解析 → 等待显式确认（Signal，round + request_id 去重）→ 执行发布（每次尝试稳定幂等键 `job_id:attempt:<n>`，单次不重试）→ 成功回写 / 结果未知先 `publish_reconcile`：`published`→完成、`not_published` 且有余量→新尝试重试、`unknown` 或次数用尽→`manual_review` 转人工 / 明确失败按可重试与次数决定 | `workflow-ts/src/workflows/publish-stagehand.ts`、`publish-rules.ts` |
| 幂等与重复发布防护 | `publish_attempts`（唯一幂等键）：已发布/已核对发布的尝试再次执行直接复用回执（`already_published=true`）；`in_flight`/`uncertain` 的尝试再次执行返回 `attempt_uncertain` 不重复发布；同尝试号不同幂等键拒绝（`attempt_conflict`）；作业终态 `published` 不被后续失败终态覆盖 | `backend/services/publish_job_service.py` |
| 远端回执对账 | 对账顺序：本地尝试账本（已发布/已核对）→ 已发布文章记录（`source_id=job_id`）→ 远端探测（注入 probe 或 `PUBLISH_RECEIPT_PROBE_URL`）→ 明确失败记未发布；探测不可达/不明确一律 `unknown`（转人工，不盲目重试）；`PUBLISH_RECEIPT_PROBE_URL` 未配置时远端状态为 `unknown` | 同上 |
| ModelGuard 接入 | 执行前 `before_tool_call("browser_publish", ...)`、执行后 `after_tool_call(...)`；会话 `vb_pub_<hash>` 按 租户/空间/用户/账号 隔离；enforce 模式 deny 时拒绝发布且不执行浏览器（`modelguard_denied`）；回执写入 `receipt.modelguard` | 同上 |
| Python 引擎回落 | `PUBLISH_WORKFLOW_ENGINE=python`：确认后本地线程编排（同样走确认/幂等/对账/转人工），不依赖 TS | 同上 |
| 前端 | `usePublish`：`doPublish` 处理 `202 pending_confirmation`，新增 `confirmPublishJob(action)`（approve 后轮询作业至终态；reject 直接取消）、`getPublishJob`、`reconcilePublishJob`，请求携带 `Authorization` 与 `X-Workspace-Id`；发布弹窗新增「请确认发布到 …」确认卡片（确认发布 / 取消） | `frontend/src/composables/usePublish.ts`、`components/blog-detail/PublishModal.vue`、`views/BlogDetail.vue`、`services/api.ts`（`authHeaders` 导出） |

### 1.4 配置（`backend/.env.example` 末尾阶段 4 段）

`ENTERPRISE_WORKFLOW_ENGINE / ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS / ENTERPRISE_WORKFLOW_MAX_ROUNDS`；
`PUBLISH_WORKFLOW_ENGINE / PUBLISH_STAGEHAND_ENABLED / PUBLISH_ACCOUNT_STATE_DIR / PUBLISH_ACCOUNT_ID / PUBLISH_ACCOUNT_LEGACY_SHARED / PUBLISH_CONFIRMATION_TIMEOUT_SECONDS / PUBLISH_MAX_ATTEMPTS / PUBLISH_EXECUTE_TIMEOUT_MS / PUBLISH_RECEIPT_PROBE_URL`。

## 2. 测试结果

| 范围 | 命令 | 结果 |
| --- | --- | --- |
| 阶段 4 Python | `pytest --no-cov tests/test_workflow_phase4.py` | **32 passed**：企业审核流（默认为 python 回落/显式覆盖；temporal 创建走 TS 稳定 workflow_id；启动失败 `handoff_failed`；python 保持旧行为；审批 Signal 去重与终态拒绝；revise 生成新草稿并按轮次幂等 + reject 终态；内部回调旧轮次 409 与修订超限 `revision_exhausted`；取消路由/内部幂等；Signal 不可达保留 503 可重试不改本地状态；内部回调签名/跨租户 403/404；检索按部门过滤 + 草稿无 LLM 可追溯回退 + 无资料说明；fail 保留草稿与错误；SqlWorkflowStore 旧表补列与往返 17）；账号隔离（作用域确定性、未绑定拒绝且不回落共享、路径防穿越、平台白名单、遗留共享仅显式开启、服务层隔离读写与解除 4）；显式确认/幂等/回执对账（未绑定 400、202 待确认、未确认执行拒绝、creator 无 confirm 403/非成员 404/approver confirm 走 Signal 并幂等、执行幂等复用不重复发布、拒绝对账、取消与查询隔离、reject 后执行拒绝、不确定先对账（unknown→人工 / not_published→重试成功 / published→完成 / 账本命中）、尝试号冲突拒绝、Python 回落编排重试/转人工、终态不被覆盖、ModelGuard 隔离会话与 enforce deny 不执行及成功上报、内部发布接口端到端、权限模型 12 + 4）；内部接口未签名全部 401（1） |
| 阶段 4 + 阶段 3/2/1/路由/方言/部署/隔离/API 回归 | `pytest --no-cov tests/test_workflow_phase4.py tests/test_workflow_phase3.py tests/test_workflow_routes.py tests/test_workflow_engine.py tests/test_workflow_phase2.py tests/test_workflow_clean_checkout.py tests/unit/test_db_dialect.py tests/test_deploy_config.py tests/test_user_isolation.py tests/api` | **258 passed / 7 skipped**（MySQL 真实集成 skip） |
| 后端全量 | `pytest --no-cov -q` | **1671 passed / 18 failed / 23 skipped**；18 个失败均为既有基线失败（`test_69_04_generator_critic` 4、`test_69_06_style_anchor` 2、`test_deep_scraper` 1、`test_document_embedding_service` 1、`test_document_multimodal_retrieval` 1、`test_feishu_workflow::test_publish_requires_explicit_confirmation_intent` 1、`test_task_queue/test_pipeline.py` 4、`unit/test_goal_directed_extractor.py` 4），均位于本阶段未修改模块（阶段 3 QA 已确认同一组 18 个失败与 `origin/master` 基线一致）；23 skip 为 MySQL/Redis/LLM 真实集成条件跳过 |
| workflow-ts | `npx vitest run`、`npx tsc --noEmit`、`npm run build` | **38 passed / 5 files**（新增 `enterprise-publish-rules.test.ts` 6：企业 Signal 去重/旧轮次/修订轮次；发布确认去重、结果未知对账决策（complete/retry/manual）、明确失败决策、远端回执分类；`server.test.ts` 新增 4：企业启动稳定 ID + 未签名 401、企业审批 Signal 参数校验 + describe、发布启动 + 确认 Signal 仅 approve/reject + 取消、旧网关缺方法 503；`generation-agent.test.ts` 新增 4：工具策略声明（confirmationRequired/reconcileBeforeRetry/maxAttempts=1）、企业工具分派端点与载荷、publish:write/publish:confirm 权限拒绝不外呼、browser_publish 5xx 不重试单次尝试）；`tsc --noEmit` 干净；`npm run build` 通过 |
| 前端全量 | `npx vitest run`（`frontend/node_modules` 本地安装） | **476 passed / 1 failed**；唯一失败为既有 `BlogHistoryList.test.ts`（与阶段 3 相同，改动前基线失败）；新增 `__tests__/unit/usePublish.test.ts`（3：创建作业 202 待确认（带 Authorization 与 X-Workspace-Id）、确认后轮询至 published、reject 取消不轮询、manual_review 展示与 reconcile/getPublishJob 辅助）通过 |
| 前端构建 | `npx vite build` | 成功（仅既有 chunk 体积提示）；`frontend/dist` 已在 `.gitignore` |

## 3. 已知限制与未验证项

1. **真实 Temporal 未联调**：TS Workflow（企业审核流/发布）通过确定性规则测试 + 控制 API 假网关测试 + Python 侧假 TS 客户端测试；未在真实 Temporal Server 上执行回放与取消（本机无 Docker/Temporal）。Workflow 代码沿用阶段 1–3 已验证的确定性写法（Signal handler 只改状态、Activity 承担全部 I/O、取消与超时由 `condition` 控制）。
2. **Stagehand 真实驱动未接入**：`stagehand`/`playwright` 未加入 `workflow-ts` 依赖；默认执行器仍为仓库既有 Playwright 配置驱动 `Publisher`（`services/publishers/publisher.py`），TS 侧通过 Stagehand 兼容模式/浏览器发布统一契约接入；「TS 直接驱动浏览器」的 Stagehand 运行时需在部署环境安装 `@browserbasehq/stagehand` 或独立桥接服务后接入执行器注入点（`register_publish_executor` / `PUBLISH_STAGEHAND_ENABLED` 预留）。
3. **真实平台回执探测**：真实 CSDN/知乎/掘金无公开「按幂等键查询」接口；`PUBLISH_RECEIPT_PROBE_URL` 为远端探测接入点（适配自建列表/草稿箱查询或人工核对页）。未配置且本地无账本记录时对账结果为 `unknown` → 转人工（符合「再决定重试或转人工」的保守口径）。本地账本（`publish_attempts` + 已发布文章 `source_id=job_id`）可覆盖「执行成功但回执丢失/状态被误标」的自愈。
4. **真实 ModelGuard 未联调**：以 `httpx.MockTransport` 验证 `/api/tool-gate/check` 与 `/api/tool-gate/executions` 载荷、会话隔离与 enforce deny 行为；`observe` 模式仅记录不阻断。
5. **发布作业确认时序**：发布确认以「作业创建即进入 `awaiting_confirmation`，`pending_confirmation_round=1`」为口径；TS 工作流在账号解析后同样等待第 1 轮 Signal，Signal 在 Workflow 到达等待点前到达会被 Temporal 缓存，不会丢失。确认时若工作流未启动成功（503）本地不落确认记录，可重试。
6. **`frontend/src/components/home/PublishModal.vue`（首页旧弹窗）**未改动（`BlogDetail` 的发布弹窗已接入确认卡片）；其调用的 `/api/publish` 同样走 202 待确认（旧 UI 可能把 202 显示为失败提示），但不会绕过确认发布。
7. **全量后端测试**：1671 passed / 18 failed / 23 skipped，18 个失败与阶段 3 QA 在 `origin/master` 基线快照上规范化后的失败清单一致（无新增）；领域回归组合 258 passed / 7 skipped。
8. **既有前端失败**：`BlogHistoryList.test.ts` 1 条为改动前既有失败，未处理；**既有其它测试** `tests/test_feishu_workflow.py::test_publish_requires_explicit_confirmation_intent`（`platforms` 列表 vs `platform` 字符串）为阶段 0 之前遗留差异（`feishu_routes.py` 未在本阶段修改），与本阶段无关。

## 4. 开放准入与运行手册（阶段 4）

**企业审核流（单独验收/开放）**：
1. 预发验证：`ENTERPRISE_WORKFLOW_ENGINE=temporal`，用测试模板创建运行 → `GET /api/workflows/runs/<id>` 观察 `status` 经 `queued→running→pending_review`（`pending_approval_round=1`，`input.draft` 含 `[document_id:chunk_id]` 引用）；`POST /api/workflows/runs/<id>/approval {action:approve|revise|reject, request_id}` 验证终态/修订轮次/幂等；
2. 回退：`ENTERPRISE_WORKFLOW_ENGINE=python`（默认）即可让新建运行回到旧 LangGraph 执行器；已启动的 temporal 运行继续由 TS 收尾（映射与状态同库）；`ENTERPRISE_WORKFLOW_STORE=sql` 便于多进程共享（MySQL 主库）。

**Stagehand 发布（单独验收/开放）**：
1. 绑定：登录用户在发布弹窗/`POST /api/publish/accounts/bind` 扫码绑定（写入当前 租户/空间/用户/账号 的隔离目录）；确认跨用户/跨空间/跨租户不可复用、未绑定返回 `account_not_bound`；
2. 确认：`POST /api/publish` → 202 `pending_confirmation=true`（未确认不发布）；具备 `publish:confirm` 的成员（admin/approver）`POST /api/publish/jobs/<id>/confirm {action:approve}` → 进入 `publishing` → 终态 `published | failed | manual_review | rejected | timeout`；
3. 对账：`manual_review` 表示发布结果未知（超时/网络中断且远端核对不明确）→ 人工到平台确认后 `POST /api/publish/jobs/<id>/reconcile`（配置 `PUBLISH_RECEIPT_PROBE_URL` 后可自动核对）；确认未发布才以新尝试重试（同 `job_id` 同尝试号不会重复执行）；
4. 回退：`PUBLISH_WORKFLOW_ENGINE=python` 回落本地编排（同样要求确认与对账，无 TS 依赖）；彻底回退可清除 `PUBLISH_FLOW` 并通过旧入口同步发布（不推荐，会绕过确认），旧接口字段（`cookies/headless` 等）在 `python` 引擎路径保留。

**交接清单**：
- 平台：`PUBLISH_ACCOUNT_STATE_DIR` 持久化与权限、`PUBLISH_RECEIPT_PROBE_URL`（或人工核对流程）、`ENTERPRISE_WORKFLOW_ENGINE` 逐环境切换、TS `workflow-ts` 部署（新 Workflow 类型需新 Worker 版本并行后再切流）、`PUBLISH_STAGEHAND_ENABLED` 与执行器注入；
- 前端：发布确认卡片与轮询；`/api/publish/jobs/*` 权限（`publish:write/publish:confirm` 角色映射：admin 全部、creator 提交/绑定、approver 确认）；
- 运营：`manual_review` 作业清单与人工复核 SOP、ModelGuard `browser_publish` 策略（observe → enforce 前先观察）。
