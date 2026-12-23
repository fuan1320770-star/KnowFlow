# 阶段 3 验收报告：灰度与正式开放 + 团队工作空间与前端改版

> 对应方案：`docs/plans/2026-12-23-durable-workflow-stagehand-plan.md` §7 阶段 3、§8.3 阶段 3、§9 团队工作空间与前端改版、§10 阶段 3。
> 提交：阶段 3 主体为紧随 `8870b17` 的本地 `master` 提交（见 git log）。
> 说明：本机无 Docker daemon / MySQL / Redis / 真实飞书 / 真实 Temporal；后端验证为 SQLite + httpx MockTransport，
> 前端为 vitest（happy-dom + msw）+ vite build。真实环境联调与放量演练的配置与判据已就绪（见 §4）。

## 1. 本阶段交付内容

### 1.1 灰度路由（按租户/空间/用户白名单 + 百分比稳定分桶，§7 阶段 3 P0）

| 能力 | 实现 | 文件 |
| --- | --- | --- |
| 灰度配置 | `WORKFLOW_ROLLOUT_ENABLED / PAUSED / TENANTS / WORKSPACES / USERS / PERCENT`；`RolloutConfig.from_env()` | `services/workflow_engine/rollout.py` |
| 稳定分桶 | `bucket_for_task(task_id)` = `sha256(task_id)` 前 8 位十六进制 `% 100`；同任务重复判定结果一致 | 同上 |
| 判定优先级 | 任务显式指定引擎（如运营受控重试）> 灰度路由 > 全局 `WORKFLOW_ENGINE`；`ROLLOUT_PAUSED=true` 或未启用灰度时回落 `python` | `rollout.decide_rollout` / `handoff.resolve_engine_with_reason` |
| 白名单口径 | 租户/空间/用户任一白名单非空时须命中对应白名单（未配置的维度不限制）；百分比按稳定桶命中 | `rollout.decide_rollout` |
| 灰度决策留痕 | 新任务判定落库 `workflow_rollout_decisions`（task_id/tenant/workspace/owner/engine/reason/bucket/matched/detail/created_at） | `store.record_rollout` / `list_rollout_decisions`、`handoff.prepare_task` 返回 `rollout` 字段 |
| 运维查看 | `GET /api/ops/rollout` 返回当前灰度配置与统计 | `routes/ops_routes.py` |

### 1.2 运营入口（查询、失败定位、取消、受控重试、告警、回滚核验，§7 阶段 3 P1）

| 入口 | 说明 | 文件 |
| --- | --- | --- |
| `GET /api/ops/tasks` | 按租户/空间/状态/引擎/关键词分页查询任务（任务映射 + `task_queue` 权威状态 + 结算记录） | `services/workflow_engine/ops.py::list_tasks` |
| `GET /api/ops/tasks/<id>/diagnose` | 单任务诊断：根因分类（`handoff_failed` / `terminal_not_settled` / `workflow_failed` / `workflow_cancelled` / `access_denied` / `llm_degraded` / `workflow_error_event` / `legacy_task` / `no_failure_detected`）、证据与建议动作，附带完整 trace | `ops.diagnose` |
| `POST /api/ops/tasks/<id>/cancel` | 运营取消：Temporal 任务走 `ApprovalHandler.cancel`（等待确认后写唯一终态）；旧引擎直接幂等结算 `cancelled`；已终态返回 400 | `ops.cancel_task` |
| `POST /api/ops/tasks/<id>/retry` | 受控重试：仅管理员 + 仅终态 `failed/cancelled` + 同租户；生成新 task_id（`retry_<hex>`），沿用原引擎（或显式指定）与原参数重新入队（payload 带 `retry_of`），写 `workflow_retry_audit` 审计；本地内存队列模式返回 503 | `ops.schedule_retry` |
| `GET /api/ops/alerts` | 按 `ALERT_*` 阈值评估当前指标：失败占比/未结算配额/事件积压/未投递审批/终态同步延迟/模型降级比例/访问拒绝；输出告警样例与健康判定 | `ops.evaluate_alerts` |
| `GET /api/ops/rollback/verify` | 回滚核验：探测新任务默认路由已回落 `python`，统计在途 Temporal 任务数（回退只影响新任务路由，在途映射保持不变） | `ops.verify_rollback` |
| 鉴权 | `_guard`：`USER_OPS_ADMIN_ONLY=true` 且有身份时非管理员 403；本地无身份请求放行（兼容现有运维口径） | `routes/ops_routes.py` |

### 1.3 企业 SSO 登录（飞书 OAuth2 / 通用 OIDC，§9.1 首期 P0）

- **飞书 OAuth2**：`GET /api/auth/feishu/authorize` → 302 飞书授权页（HMAC 签名的 state 防 CSRF/重放）→
  `GET /api/auth/feishu/callback` 用 `code` 换 `user_access_token`（`/authen/v2/oauth/token`）→ 取用户信息
  （`/authen/v1/user_info`）→ 租户映射 `tenant_key → feishu:<tenant_key>`、用户映射 `user_id/union_id/open_id` → 签发平台会话令牌。
- **通用企业 OIDC**：`GET /api/auth/oidc/authorize` → `GET /api/auth/oidc/callback` 授权码换 `id_token`
  （`iss`/`aud`/`exp`/`nbf` 校验）→ `sub`/`tid` 映射 → 签发平台令牌。
- **登录后置**（`sso_service.provision_after_login`）：补齐个人空间（`personal_<user_id>`）、按飞书部门匹配团队空间成员关系、
  角色（admin 名单 → `admin`；空间 `workspace:admin` → `creator`；`task:approve` → `approver`）；令牌 claims 带 `workspace_id` / `tenant_id`。
- **会话接口**：`GET /api/auth/me` 返回 user_id/display_name/roles/tenant_id/workspace_id/is_admin/authenticated/sso。
- **兼容**：保留原有 Bearer Token / `X-User-Id` / 服务间 HMAC 鉴权；新增仅当无 `Authorization` 头时接受 SSE 订阅的 `?token=` 查询参数（EventSource 无法自定义头）。
- **前端**：`App.vue` 在 SSO 回调落点时消费 `?token=` 写入 localStorage 并从地址栏移除；`/api/config` 暴露 `sso.feishu / sso.oidc` 开关供登录按钮显示。

### 1.4 飞书组织架构同步（部门 → 工作空间，§9.1 首期 P0）

- **部门树 → 团队工作空间**：`sync_org_tree(tenant_key)`：BFS 拉取部门（`/contact/v3/departments`，含分页）→
  幂等创建 `workspaces`（`feishu_dept_<open_department_id>`，`feishu_department_id` 关联）→ 拉取部门成员
  （`/contact/v3/users/find_by_department`）→ 写入 `workspace_members`（`source=feishu`；部门负责人 → `approver`，其他成员 → `creator`）。
- **增量对齐**：对比现有成员，新增/恢复/移除（离职、调岗、移出部门 → `status=removed`），成员关系立即失效
  （`check_task_access` / `task_access` 按当前 `workspace_members.status='active'` 判定）。
- **通讯录事件**：`POST /api/workspaces/feishu/events`（challenge 回显 + `FEISHU_VERIFICATION_TOKEN` 校验）：
  `contact.user.deleted`（离职）→ 移除全部空间；`contact.user.updated`（`department_ids` 变化）→ 调岗移出旧部门并加入新部门；
  `contact.department.deleted` → 移除该部门空间全部成员。
- **登录时部门匹配**：`sync_user_departments` 按 `union_id/open_id` 将登录用户加入对应部门空间。
- **手动同步**：`POST /api/workspaces/feishu/sync`（admin）返回 `departments / workspaces_created / workspaces_existing / members_added / members_updated / members_removed` 统计。

### 1.5 团队工作空间 API（§9.1/§9.3）

| 入口 | 说明 |
| --- | --- |
| `GET /api/workspaces` | 当前用户可访问空间（含成员角色与权限）；admin 无成员关系时可见租户全部空间 |
| `POST /api/workspaces` | 创建空间（创建者成为 `admin` 成员） |
| `GET /api/workspaces/<id>` | 空间详情 + 当前用户权限（非成员 404，不暴露存在性；跨租户 404） |
| `GET/POST/DELETE /api/workspaces/<id>/members[/<uid>]` | 成员列表 / 添加或更新角色（需要 `workspace:admin`）/ 移出（立即失效） |
| `GET /api/workspaces/<id>/tasks` | 空间任务列表（状态/引擎/关键词/分页过滤） |
| `GET /api/workspaces/<id>/approvals` | 待审批任务（`pending_approval_round>0` 且未终态）+ `can_approve` |
| `GET /api/workspaces/<id>/usage` | 团队用量视图：任务数、终态分布、成员数、模型调用数/成本/降级（按成员汇总） |
| `POST/GET /api/workspaces/personal/ensure` | 确保当前用户有个人空间（历史个人资源兼容） |

### 1.6 多租户/空间访问校验统一（§9.1 后半段）

- `services/task_access.py`：`decide_access(user, task_id, permission)` 三态判定（`allow` 空间成员有权限 / `deny` 非成员·缺权限·跨租户 / `fallback` 无映射或未绑定空间交由既有所有者校验）；
  `task_permissions(user, task_id)` 返回当前用户可用操作（供工作台按权限渲染审批/取消按钮）。
- `routes/task_routes.py`：`_task_access_denied(task_id, permission)` 接入空间判定（审批人可读同空间任务状态/时间线；非成员 404）；
  `GET /api/tasks/<id>` 附带 `permissions / engine / workflow_id / workspace_id / pending_approval_round / approval_round / result_ref`。
- `routes/blog_routes.py`：`_check_task_ownership(task_id, permission)` 接入空间判定（approver 无 `task:create` 时仍可审批同空间任务）。
- **新任务携带空间**：`POST /api/blog/generate` 与 `/generate/mini` 的 payload 写入 `workspace_id`（请求显式 > 会话令牌当前空间 > 空），
  非法空间返回 404/403（`workspace_not_found` / `workspace_denied` / `tenant_denied` / `permission_denied`）；`task_queue` 增加 `workspace_id` 列。
- **审批/取消**：`ApprovalHandler.submit_approval/cancel`（阶段 2 已接）按当前成员关系与角色复核，调岗/离职/撤权立即拒绝。

### 1.7 任务时间线与 SSO 订阅（前端恢复所需后端）

- `GET /api/tasks/<id>/timeline`（本人或空间成员）：业务状态 + 事件序列（去重按 `event_id`、seq 排序）+ 审批记录 + 待确认大纲 + 游标 `last_seq` + `permissions` + `awaiting_approval / pending_approval_round`。
  数据以业务库为权威（事件投影表 / 映射 / 结算 / 审批请求），SSE 只做实时通知；旧引擎任务回落到 `task_queue`。
- 事件投影（`events.py`）在 `awaiting_approval` 投影时同步映射 `status=interrupted, pending_approval_round=round`，在 `outline_confirmed` 时清零并记录 `approval_round`——工作台刷新/待审批列表无需等待对账周期。
- SSE `/api/tasks/<id>/stream` 支持 `?token=`（仅无 Authorization 头时）与 `last_id` 续传。

### 1.8 前端改版（§9.2 空间入口、写作工作台、任务详情）

| 模块 | 交付 | 文件 |
| --- | --- | --- |
| 空间切换 | 导航栏左上角空间下拉（含角色标签、刷新按钮）；SSO 登录入口（已配置飞书/OIDC 且无工作空间时显示）；`workspace-changed` 事件 + `switchEpoch` | `components/workspace/WorkspaceSwitcher.vue`、`stores/workspace.ts`、`components/home/AppNavbar.vue` |
| 空间任务携带 | `createBlogTask / createMiniBlogTask` 自动带当前 `workspace_id` 与 `Authorization`；显式 `workspace_id` 优先 | `services/api.ts` |
| 团队空间页 | 任务列表（状态/引擎/关键词筛选、分页、去审批快捷入口）、待审批（无权限提示）、成员管理（添加/移出/角色、飞书同步按钮）、用量（模型调用/成本/降级/按成员） | `views/Workspace.vue`、`router/index.ts`（`/workspace`） |
| 写作工作台 | 业务时间线组件（大纲与确认 → 资料检索 → 章节写作 → 审校与组装 → 交付；待确认事项；章节进度；最近业务事件）；`Generate.vue` 挂载时间线 + 权限错误横幅 | `components/workbench/TaskTimeline.vue`、`composables/useTaskTimeline.ts` |
| 刷新/重连恢复 | `restoreFromTimeline`：从 `/timeline` 恢复步骤、待确认大纲、轮次、产物（`result_ref` 补齐正文/引用）、终态不建 SSE；`connectSSE` 带 `last_id` 续传 + `event_id` 去重；断线最多重连 3 次 | `composables/useTaskStream.ts`、`views/Generate.vue` |
| TS 事件适配 | `progress` 事件按 `event_type` 区分 `outline_ready / awaiting_approval / outline_confirmed / section_done`；`complete` 带 `result_ref` 时从 `/api/history/<id>` 补齐正文与引用；新增 `cancelled` 事件处理 | 同上 |
| 审批轮次 | `resumeTaskWithRound`：确认/修改大纲携带当前待审批轮次，陈旧页面不会对已变更轮次重复投递（409 时自动重新恢复时间线） | `services/api.ts`、`useTaskStream.confirmOutline` |
| 空间切换联动 | 工作台监听 `workspace-changed`：活跃任务按归属重新核验时间线并重连；旧订阅响应按原任务归属处理 | `views/Generate.vue`、`views/Workspace.vue` |
| SSO 回调 | `App.vue` 消费 `?token=` 落盘并从地址栏移除 | `App.vue` |

### 1.9 配置

`backend/.env.example` 追加阶段 3 变量：`WORKFLOW_ROLLOUT_*`、`ALERT_*`、`USER_OPS_ADMIN_ONLY`、`BACKEND_PUBLIC_URL / SSO_*`、`FEISHU_TENANT_KEY / FEISHU_VERIFICATION_TOKEN`、`OIDC_*`（见文件末尾注释）。

## 2. 测试结果

| 范围 | 命令 | 结果 |
| --- | --- | --- |
| 阶段 3 Python | `pytest --no-cov tests/test_workflow_phase3.py` | **27 passed**：灰度（关闭默认/显式引擎优先/白名单与百分比/稳定分桶/暂停回退/判定持久化 6）；运营（列表筛选分页关键词/诊断原因/取消旧引擎幂等/受控重试守卫与审计/告警阈值/回滚核验 6）；SSO（state 签名与过期/飞书 OAuth 回调签令牌+个人空间+claims/OIDC 回调与 claims 校验/auth/me 4）；飞书组织同步（部门树→空间+成员+调岗离职增量+跨部门隔离/通讯录事件调岗离职部门删除/登录部门匹配 3）；空间 API（CRUD/成员隔离/审批待办/用量并移出即失效、成员控制建任务 2）；运营/同步路由鉴权（2）；空间成员任务访问与时间线（审批人读状态/时间线非成员跨租户 404/creator 权限与 SSE token/权限辅助与所有者回落/事件投影同步待审批轮次 4） |
| 阶段 3 回归组合 | `pytest --no-cov tests/test_workflow_phase3.py tests/test_workflow_engine.py tests/test_workflow_phase2.py tests/test_workflow_clean_checkout.py tests/test_user_isolation.py tests/test_deploy_config.py tests/unit/test_db_dialect.py tests/api` | **222 passed / 7 skipped**（MySQL 真实集成 skip） |
| 前端全量 | `npx vitest run`（`frontend/node_modules` 本地安装） | **473 passed / 1 failed**；失败为既有 `__tests__/integration/components/BlogHistoryList.test.ts` 的 `should emit switchTab when tab is clicked`（改动前基线同失败，与本次无关）。新增 `__tests__/unit/workspace.test.ts`（14）、`__tests__/unit/taskTimeline.test.ts`（8）、`__tests__/integration/components/WorkspaceView.test.ts`（7）共 29 条全通过 |
| 前端构建 | `npx vite build` | 成功（仅既有 chunk > 500 kB 提示）；`frontend/dist` 已在 `.gitignore` |
| workflow-ts | 本阶段无 TS 改动（沿用阶段 2：`tsc --noEmit` 干净、vitest 24 passed） | — |

**前端新增单测覆盖要点**：令牌/当前空间持久化；`createBlogTask/createMiniBlogTask` 自动带 `workspace_id` 与 `Authorization`、显式空间优先、无空间不传；SSE URL 带 `token`/`last_id`；`getTaskTimeline` 带鉴权头；`resumeTaskWithRound` 携带/省略 round；工作空间 REST 封装；store `load` 当前空间不可访问时回落、`setCurrent` 触发事件与 epoch、`create` 追加并切换；timeline 阶段归组/事件去重排序/待审批与审校问题推导/完成态章节进度；`useTaskStream` 从时间线恢复待确认大纲与轮次并携带 round 审批、TS `progress`（`event_type`）与 `event_id` 去重、`complete(result_ref)` 从历史记录补齐正文与引用、`cancelled` 终态；`Workspace.vue` 任务/待审批/成员/用量/切换空间重载与权限差异；`TaskTimeline.vue` 渲染。

## 3. 已知限制与未验证项

1. **真实依赖未验证**：本机无 Docker/MySQL/Redis/真实 Temporal；真实飞书 OAuth/通讯录 API、真实 OIDC IdP 未联调（均以 `httpx.MockTransport` 验证请求/响应契约）。
2. **真实放量/回退演练**：脚本与接口就绪（`/api/ops/rollout`、`/api/ops/alerts`、`/api/ops/rollback/verify`），需在预发环境按 §4 步骤执行并留存记录。
3. **SSO 令牌前端存储**：令牌写 `localStorage`（与现有前端一致），未做 HttpOnly Cookie 化；`?token=` 仅用于 EventSource 订阅，需确保接入网关不记录查询串。
4. **OIDC 签名校验**：当前按 IdP 网关/内网信任模型校验 `iss/aud/exp/nbf`，未内置 JWKS 验签（方案允许可配置）。
5. **`frontend/node_modules`**：本次为运行测试临时安装（未入库）；CI 仍按 `npm --prefix frontend test -- --run` 口径。
6. **既有前端失败**：`BlogHistoryList.test.ts` 1 条为改动前既有失败，未处理。

## 4. 放量、告警与回退操作手册（§7 阶段 3 / §10）

**分阶段放量**（同一制品，配置变更即生效，无需重新发布）：
1. 预发验证后开启灰度：`WORKFLOW_ROLLOUT_ENABLED=true`，先 `WORKFLOW_ROLLOUT_USERS=<试点用户>` 或 `WORKFLOW_ROLLOUT_WORKSPACES=<试点空间>`，`WORKFLOW_ROLLOUT_PERCENT=0`；
2. 观察 `/api/ops/alerts` 无告警、`/api/workflow/metrics` 终态同步延迟与降级率正常，逐步 `WORKFLOW_ROLLOUT_TENANTS` → `WORKFLOW_ROLLOUT_PERCENT=10 → 30 → 50 → 100`；
3. 每档留存：`GET /api/ops/rollout`（灰度配置与统计）、`GET /api/workflow/metrics`（指标快照）、`GET /api/ops/alerts`（告警评估）与 `workflow_rollout_decisions` 抽样（`reason=bucket_hit`）。

**暂停/回退**：`WORKFLOW_ROLLOUT_PAUSED=true` → 新任务全部回落 `python`（显式 `workflow_engine` 的受控重试除外）；
然后在途 Temporal 任务继续收尾（映射与事件投影不变）。验证：`GET /api/ops/rollback/verify` 返回 `passed=true` 且记录 `in_flight_temporal_tasks`。
更彻底回退：`WORKFLOW_ENGINE=python` + `WORKFLOW_ROLLOUT_ENABLED=false`；前端入口回退不影响既有任务与产物（读路径走业务库时间线）。

**故障定位**：`GET /api/ops/tasks?tenant_id=&workspace_id=&status=` → `GET /api/ops/tasks/<id>/diagnose`（根因 + trace）→
修复根因后 `POST /api/ops/tasks/<id>/retry`（管理员、仅终态、原引擎原参数、写 `workflow_retry_audit`）或 `POST /api/ops/tasks/<id>/cancel`。

**交接清单**（平台/前端/运营责任人）：
- 平台：灰度配置与阈值（`ALERT_*`）、`/api/ops/*` 管理员名单（`USER_ADMIN_IDS`）、`/health` 组件与 `/api/workflow/metrics` 监控接入；
- 前端：`/workspace` 入口、`localStorage` 令牌与当前空间、SSE `?token=` 网关放行与日志脱敏；
- 运营：飞书通讯录事件回调地址（`/api/workspaces/feishu/events`）与 `FEISHU_VERIFICATION_TOKEN`、组织全量同步入口与定时任务、调岗/离职撤权演练。
