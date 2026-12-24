# 工作流编排台（`/workflows`）说明

页面文件：`frontend/src/views/WorkflowWorkbench.vue`；后端接口：`backend/routes/workflow_routes.py`（前缀 `/api/workflows`）；状态与模板：`backend/services/enterprise_workflow.py`；运行时回调：`backend/services/enterprise_runtime.py`；TS 侧 Temporal Workflow：`workflow-ts/src/workflows/enterprise-review.ts`。

> 说明：当前三个「流程模板」只影响运行实例显示的名称与步骤节点，执行逻辑（检索 → 草稿 → 人工审核）对三个模板是同一套；详见第 3 节。

## 1. 页面功能

- **启动业务流程**：选择「流程模板」（下拉来自 `GET /api/workflows/templates`，显示英文模板名）、填写「流程名称」（可空，默认取模板名）、填写「业务请求」（必填 `topic`），点击「启动工作流」调用 `POST /api/workflows/runs`，请求体为 `{template_id, name, input: {topic}}`。
- **运行实例**：卡片显示名称、`模板名 · run_id`、状态徽标、业务请求内容、步骤节点（`run.steps`，`completed/running/pending` 三种状态着色）、进度条与 `current_step · progress%`。`pending_review` 状态提供「通过 / 返工 / 拒绝」按钮（分别调用审批接口 `approve / revise / reject`）；`running` 状态提供「取消」。页面右上统计「运行中」与「待审核」数量。
- 页面顶部「管理数据源 Connector →」跳转到 `/connectors`。

## 2. 接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/workflows/templates` | 返回 `TEMPLATES`（见第 3 节） |
| `POST /api/workflows/runs` | 创建运行：`template_id` 必填，可选 `name`、`input`（`topic`、`department`、`document_ids`、`feishu_chat_id / notify_target` 等）、`tenant_id`、`workspace_id`、`engine`。按引擎返回 201 |
| `GET /api/workflows/runs` | 当前身份可见的运行实例（管理员、创建者，或未指定部门 / 同部门） |
| `GET /api/workflows/runs/<id>` | 单条运行详情（同上可见性） |
| `POST /api/workflows/runs/<id>/approval` | 人工审批：`{action: 'approve' \| 'revise' \| 'reject', comment, request_id}`；temporal 引擎走 TS 审批 Signal 并立即本地幂等回写，python 引擎走本地状态机 |
| `POST /api/workflows/runs/<id>/cancel` | 取消非终态运行；temporal 引擎同时请求 TS 取消 |

身份通过 `X-User-Id`、`X-Department`、`X-Roles` 请求头（或请求体 `actor`）传入。

## 3. 流程模板（`TEMPLATES`）

| `id` | 名称（界面显示） | 描述（原文） | 步骤 |
| --- | --- | --- | --- |
| `knowledge_qa` | Knowledge Q&A | Retrieve governed enterprise knowledge and produce a cited answer. | intake → retrieve → answer → human_review |
| `solution_proposal`（默认选中） | Solution Proposal | Turn a customer request into a reviewed solution proposal. | intake → retrieve → draft → quality_check → human_review |
| `document_review` | Document Review | Analyze a document, record findings, and route it for approval. | intake → analyze → quality_check → human_review |

`review_required` 均为 `True`，即所有模板都要求人工审核。模板的作用：

1. 运行记录写入 `template_id / template_name`，卡片显示模板名，便于按模板归类；
2. 决定 `steps` 节点列表，进而决定进度条各节点的完成状态（进入审核时，`human_review` 以外的步骤统一标为 `completed`）；
3. 进入 `human_review` 后，`current_step=human_review`、`progress=80`。

## 4. 执行链路（当前实现）

无论哪个模板，实际执行都是同一条「检索 → 草稿 → 人工审核」链路：

1. **检索（retrieve）**：按运行所属部门（`input.department`）与显式文档 ID（`input.document_ids`）从知识库加载有权限的文档分块，按 `topic` 分词重叠度取前 8 条作为证据；检索不可用时降级为空结果并记录 `degraded`。
2. **草稿（draft）**：使用固定提示词「你是企业知识助手，只能根据给定资料回答……」调用 LLM 生成带 `[document_id:chunk_id]` 引用的草稿；LLM 不可用时回退为把引用资料按标题拼接的可追溯草稿。草稿按修订轮次缓存（`input.drafts[round]`）。
3. **人工审核（human_review）**：写回 `pending_review` 与 `pending_approval_round`，若 `input` 提供 `feishu_chat_id` 或 `notify_target` 则尽力发送飞书通知卡片。
4. **审批**：
   - `approve` → `completed`，进度 100%；
   - `reject` → `rejected`；
   - `revise` → 进入新修订轮次（`revision_round+1`），带审核意见重新生成草稿后再次等待审核；超过 `ENTERPRISE_WORKFLOW_MAX_ROUNDS`（默认 3）→ `failed`（`revision_exhausted`）。
   - 等待审核超时（`ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS`，默认 1800 秒）→ `failed`（`approval_timeout`，保留草稿）。
5. **取消**：非终态可取消为 `cancelled`。

## 5. 引擎与存储

- 引擎由请求 `engine` / `workflow_engine` 或环境变量 `ENTERPRISE_WORKFLOW_ENGINE` 决定，默认 `python`：
  - `python`：`services/enterprise_workflow_executor.py` 后台线程执行（旧 LangGraph 路径），完成后直接进入 `pending_review`；
  - `temporal`：通过 `services/workflow_engine/client.py` 调 TS 控制面启动 `enterpriseReviewWorkflow`（稳定 `workflow_id = enterprise-<run_id>`，启动失败标 `handoff_failed`）；需要 Temporal Server、workflow-ts 控制面与 Worker（见 `workflow-ts/README.md` 与 `backend/.env.example`「持久化执行编排」段）。
- 存储：`ENTERPRISE_WORKFLOW_STORE` 留空时使用进程内内存存储 `EnterpriseWorkflowStore`，**后端重启后运行实例会丢失**；设为 `sql`/`mysql`（或 `DB_BACKEND=mysql` 自动启用）时使用 `SqlWorkflowStore` 持久化到 `enterprise_workflow_runs` 表（含 `engine / workflow_id / tenant_id / workspace_id / pending_approval_round / approval_round / revision_round / last_request_id` 等列，启动时幂等补列）。

## 6. 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ENTERPRISE_WORKFLOW_ENGINE` | `python` | `python`（默认，旧执行器回落）/ `temporal`（TS Temporal Workflow） |
| `ENTERPRISE_WORKFLOW_APPROVAL_TIMEOUT_SECONDS` | `1800` | 人工审核等待超时（秒），超时转失败并保留草稿 |
| `ENTERPRISE_WORKFLOW_MAX_ROUNDS` | `3` | 修订（revise）轮次上限，超过转失败 |
| `ENTERPRISE_WORKFLOW_STORE` | 空 | 留空内存存储；`sql/mysql` 使用 SQL 存储层 |

## 7. 已知限制

1. 三个模板的执行逻辑相同，`answer / analyze / quality_check` 等步骤只是状态占位，没有对应的模板化逻辑与提示词；
2. 前端只传 `topic` 作为业务请求，未提供选择 `document_ids` / `department` / 飞书通知对象的输入（后端接口已支持）；
3. 前端模板下拉显示英文名称与英文步骤名，未展示模板描述；
4. 默认内存存储不持久化，重启后端后运行实例清空；
5. 未在真实 Temporal + 飞书环境下做端到端联调（TS 侧由 vitest 规则/控制 API 测试与 `backend/tests/test_workflow_phase4.py` 覆盖）。
