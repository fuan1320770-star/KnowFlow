# 工作流编排台（`/workflows`）说明

页面文件：`frontend/src/views/WorkflowWorkbench.vue`；后端接口：`backend/routes/workflow_routes.py`（前缀 `/api/workflows`）；模板与状态：`backend/services/enterprise_workflow.py`；运行时回调：`backend/services/enterprise_runtime.py`；python 引擎执行器：`backend/services/enterprise_workflow_executor.py`；TS 侧 Temporal Workflow：`workflow-ts/src/workflows/enterprise-review.ts`（规则：`enterprise-rules.ts`）。

> 模板现在真正决定执行行为：每个模板有自己的生成提示词、生成步骤名、必需章节与是否执行质量检查（见第 3、4 节）。

## 1. 页面功能

- **启动业务流程**：选择「流程模板」（下拉来自 `GET /api/workflows/templates`，显示为「中文名（英文名）」）、填写「流程名称」（可空，默认取模板名）、填写「业务请求」（必填 `topic`）；选择模板后下方会显示该模板的描述与本地化步骤链（受理 → 检索 → 起草/回答/审查分析 → 质量检查 → 人工审核）。点击「启动工作流」调用 `POST /api/workflows/runs`，请求体为 `{template_id, name, input: {topic}}`。
- **运行实例**：卡片显示名称、`模板名 · template_id · run_id`、状态徽标、业务请求、模板步骤节点（中文标签，`completed/running/pending` 着色）、质量检查面板（仅含 `quality_check` 步骤的模板有结果时显示：通过 / 需要修订 + 必需章节、引用标记、最小长度三项明细与问题列表）、「查看生成内容」折叠区（展示 `input.draft`）、进度条与 `current_step · progress%`。`pending_review` 提供「通过 / 返工 / 拒绝」（「返工」弹出输入框填写修改意见并随审批提交）；`running` 提供「取消」。右上统计「运行中」与「待审核」。
- 页面顶部「管理数据源 Connector →」跳转到 `/connectors`。

## 2. 接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/workflows/templates` | 模板摘要（不含提示词正文）：`id`、`name`、`display_name`、`description`、`steps`、`generation_step`、`review_required` |
| `POST /api/workflows/runs` | 创建运行：`template_id` 必填，可选 `name`、`input`（`topic`、`department`、`document_ids`、`feishu_chat_id / notify_target` 等）、`tenant_id`、`workspace_id`、`engine`。按引擎返回 201 |
| `GET /api/workflows/runs` | 当前身份可见的运行实例（管理员、创建者，或未指定部门 / 同部门） |
| `GET /api/workflows/runs/<id>` | 单条运行详情（同上可见性） |
| `POST /api/workflows/runs/<id>/approval` | 人工审批：`{action: 'approve' \| 'revise' \| 'reject', comment, request_id}`；temporal 引擎走 TS 审批 Signal 并立即本地幂等回写，python 引擎走本地状态机。`revise` 的 `comment` 作为下一轮提示词的审核修改意见 |
| `POST /api/workflows/runs/<id>/cancel` | 取消非终态运行；temporal 引擎同时请求 TS 取消 |

身份通过 `X-User-Id`、`X-Department`、`X-Roles` 请求头（或请求体 `actor`）传入。

## 3. 流程模板（`TEMPLATES`）

| `id` | 显示名 | 生成步骤 `generation_step` | 步骤链 | 质量检查 | 必需章节（`required_sections`） |
| --- | --- | --- | --- | --- | --- |
| `knowledge_qa` | 知识问答（Knowledge Q&A） | `answer` | intake → retrieve → answer → human_review | 否 | 结论、依据 |
| `solution_proposal`（默认选中） | 方案提案（Solution Proposal） | `draft` | intake → retrieve → draft → quality_check → human_review | 是 | 背景、方案、实施、风险 |
| `document_review` | 文档审查（Document Review） | `analyze` | intake → retrieve → analyze → quality_check → human_review | 是 | 审查范围、关键发现、风险、修改建议 |

每个模板定义还包含 `prompt` 字段（完整提示词正文，不随 `/templates` 接口下发）：

- **知识问答**：角色为企业知识助手，只依据授权资料作答，先给 1–3 句直接结论再分条列依据并标注 `[document_id:chunk_id]`，资料冲突要指出；输出 `## 结论`、`## 依据`。
- **方案提案**：角色为企业解决方案顾问，把客户/业务请求整理成待审核方案，资料不足处标「待确认」；输出 `## 背景与需求`、`## 方案设计`、`## 实施计划`、`## 风险与应对`、`## 参考依据`。
- **文档审查**：角色为企业文档审查员，做合规与质量审查，每条发现标注严重级别（高/中/低）与来源；输出 `## 审查范围`、`## 关键发现`、`## 风险`、`## 修改建议`。

`review_required` 均为 `True`，即所有模板都要求人工审核。模板决定了：运行记录里的 `template_id / template_name`（卡片显示）、`steps` 节点列表（决定进度条与步骤状态）、生成阶段使用的提示词与生成步骤名、是否执行质量检查与必需章节清单。

## 4. 执行链路（按模板）

所有模板都走「检索 → 生成 →（可选）质量检查 → 人工审核」，但生成与检查按模板配置执行：

1. **检索（retrieve）**：按运行所属部门（`input.department`）与显式文档 ID（`input.document_ids`）从知识库加载有权限的文档分块，按 `topic` 分词重叠度取前 8 条作为证据；返回结果附带 `generation_step`、`quality_check_enabled`、`required_sections`；检索不可用时降级为空结果并记录 `degraded`。
2. **生成（`answer` / `draft` / `analyze`）**：提示词由 `enterprise_runtime.build_generation_prompt(template, topic, evidence, feedback, quality_issues)` 拼装 = 模板 `prompt` 正文 + 业务请求 + 授权资料 +（返工时）审核修改意见 +（上一轮质量检查问题时）问题清单 + 引用约束。TS 侧三个模板共用同一个 `enterpriseDraftActivity`，请求携带 `template_id`，返回 `generation_step` / `template_id`。LLM 不可用或调用失败时按模板必需章节输出可追溯回退稿（最后一节附授权资料原文摘录与引用，其余节标明「模型不可用，需人工审核补充」；没有资料时提示当前权限范围内没有可验证资料）。
3. **质量检查（quality_check，仅方案提案与文档审查）**：`enterprise_runtime.evaluate_quality(template, draft, citations)` 是确定性规则，检查三项：`required_sections`（草稿 Markdown 标题是否覆盖模板必需章节）、`citations`（有授权资料时草稿是否含 `[id:chunk]` 引用标记）、`length`（正文至少 60 字符）。结果写入 `input.quality_check`（`status: passed | needs_revision`、`checks`、`issues`、`checked_at`），不会自动阻断流程，供人工审核参考；下一轮生成会把 `issues` 带进提示词。没有 `quality_check` 步骤的模板返回 `skipped`，不写该字段。
4. **人工审核（human_review）**：写回 `pending_review` 与 `pending_approval_round`，若 `input` 提供 `feishu_chat_id` 或 `notify_target` 则尽力发送飞书通知卡片。
5. **审批**：
   - `approve` → `completed`，进度 100%；
   - `reject` → `rejected`；
   - `revise` → 进入新修订轮次（`revision_round+1`），回到模板的生成步骤（`answer` / `draft` / `analyze`），该步骤置为 `running`，其余非 `intake`/`retrieve` 步骤（含 `quality_check`、`human_review`）回到 `pending`；上一轮 `quality_check` 被移除，其 `issues` 暂存到 `input.quality_issues` 供下一轮提示词使用，新草稿生成后清空；超过 `ENTERPRISE_WORKFLOW_MAX_ROUNDS`（默认 3）→ `failed`（`revision_exhausted`）。
   - 等待审核超时（`ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS`，默认 1800 秒）→ `failed`（`approval_timeout`，保留草稿）。
6. **取消**：非终态可取消为 `cancelled`。

## 5. 引擎与存储

- 引擎由请求 `engine` / `workflow_engine` 或环境变量 `ENTERPRISE_WORKFLOW_ENGINE` 决定，默认 `python`：
  - `python`：`services/enterprise_workflow_executor.py` 后台线程执行（旧 LangGraph 路径）。`build_workflow(template_id)` 按模板步骤动态构图：`knowledge_qa` 为 intake → retrieve → answer → human_review；`solution_proposal` 为 intake → retrieve → draft → quality_check → human_review；`document_review` 为 intake → retrieve → analyze → quality_check → human_review；未知模板回落 intake → retrieve → draft → human_review。生成节点共用同一实现（提示词与回退由模板决定），质量检查节点写 `input.quality_check`。
  - `temporal`：通过 `services/workflow_engine/client.py` 调 TS 控制面启动 `enterpriseReviewWorkflow`（稳定 `workflow_id = enterprise-<run_id>`，启动失败标 `handoff_failed`）；需要 Temporal Server、workflow-ts 控制面与 Worker（见 `workflow-ts/README.md` 与 `backend/.env.example`「持久化执行编排」段）。TS 侧按模板计划调度：retrieve Activity 之后按 `quality_check_enabled` 决定是否调用 `enterpriseQualityCheckActivity`，生成步骤名来自模板（`resolveTemplatePlan`，未知模板回落默认方案模板），修订轮次同样先重新生成再重新质量检查。
- 内部回调（HMAC 签名，`/internal/workflow/enterprise/*`）：`retrieve`、`draft`（按模板提示词生成，返回 `generation_step`/`template_id`）、`quality-check`（新增：`{run_id, tenant_id, draft, citations, round, revision_round}` → 检查结果并写回运行）、`awaiting`、`decision`、`begin-revision`、`fail`、`cancel`。TS 工具注册表新增 `enterprise_quality_check`（v1，`generate:write`），`enterprise_draft` 增加 `template_id` 参数。
- 存储：`ENTERPRISE_WORKFLOW_STORE` 留空时使用进程内内存存储 `EnterpriseWorkflowStore`，**后端重启后运行实例会丢失**；设为 `sql`/`mysql`（或 `DB_BACKEND=mysql` 自动启用）时使用 `SqlWorkflowStore` 持久化到 `enterprise_workflow_runs` 表（含 `engine / workflow_id / tenant_id / workspace_id / pending_approval_round / approval_round / revision_round / last_request_id` 等列，启动时幂等补列）。

## 6. 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ENTERPRISE_WORKFLOW_ENGINE` | `python` | `python`（默认，旧执行器回落）/ `temporal`（TS Temporal Workflow） |
| `ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS` | `1800` | 人工审核等待超时（秒），超时转失败并保留草稿 |
| `ENTERPRISE_WORKFLOW_MAX_ROUNDS` | `3` | 修订（revise）轮次上限，超过转失败 |
| `ENTERPRISE_WORKFLOW_STORE` | 空 | 留空内存存储；`sql/mysql` 使用 SQL 存储层 |

## 7. 测试

- 后端：`backend/tests/test_workflow_templates.py`（8 个：模板摘要不含提示词、三模板各自提示词、无 LLM 按必需章节回退、质量检查仅对含步骤模板生效与通过/缺项判定、返工回到模板生成步骤并携带审核意见与上一轮质量问题、python 引擎构图与执行、内部 quality-check 接口鉴权与跨租户拒绝、SQL 存储返工步骤）；`test_workflow_routes.py`、`test_workflow_phase4.py` 回归通过。
- TS：`workflow-ts/test/enterprise-publish-rules.test.ts`（模板计划解析与修订步骤）、`generation-agent.test.ts`（`enterprise_draft` 携带 `template_id`、`enterprise_quality_check` 分派）；`npm run typecheck`、`vitest run`（43 个）、`npm run build` 通过。
- 前端：`frontend/__tests__/unit/WorkflowWorkbench.templates.test.ts`（3 个：模板下拉中文名与步骤提示、质量检查面板与生成内容折叠、切换模板并启动、返工弹窗提交意见）。
- 本地联调（Temporal dev server + workflow-ts worker + 控制面 + Flask，`ENTERPRISE_WORKFLOW_ENGINE=temporal`，无 LLM Key）：`document_review` 走 受理→检索→审查分析→质量检查→人工审核，质量检查通过（必需章节齐全、引用标记 7 处、正文 15392 字符），待审核时可查看生成内容；点击返工后回到「审查分析」步骤（`running`），质量检查面板清空，等待新草稿重新检查；`knowledge_qa` 走 受理→检索→回答→人工审核，无质量检查字段。

## 8. 已知限制

1. 模板仍是代码中的三个常量（`TEMPLATES`），没有后台可视化编辑模板/提示词的界面；新增模板需要改代码。
2. 质量检查是确定性规则（章节标题、引用标记、最小长度），不调用 LLM 评审；结果只供人工审核参考，不会自动触发返工。
3. 前端「业务请求」只传 `topic`，未提供选择 `document_ids` / `department` / 飞书通知对象的输入（后端接口已支持）；运行卡片也不展示 `citations`。
4. 默认内存存储不持久化，重启后端后运行实例清空。
5. 未在真实 Temporal + 飞书 + 真实 LLM Key 环境下做端到端联调（本地仅验证到无 LLM 的回退稿；TS 侧由 vitest 规则/控制 API 测试与 `backend/tests/test_workflow_phase4.py` 覆盖）。
