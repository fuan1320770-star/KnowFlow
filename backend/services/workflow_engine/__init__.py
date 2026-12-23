"""
持久化执行工作流引擎（TypeScript + Temporal 迁移，方案 2026-12-23-durable-workflow-stagehand-plan）。

模块划分：
- `config`        环境变量与特性开关（WORKFLOW_ENGINE、TEMPORAL_*、WORKFLOW_TS_*）
- `store`         业务库表：任务引擎映射（workflow_task_map）、待投递事件（workflow_pending_events）、
                  已应用事件（workflow_applied_events）、静默输入参数（workflow_task_params）
- `identity`      服务间 HMAC 鉴权（Python -> TS）与 TS -> Python 内部回调验签
- `client`        TypeScript 工作流服务的 HTTP 客户端（启动 / 审批 Signal / 取消 / 查询）
- `events`        进度事件幂等投影：去重（event_id）、顺序（seq 不倒退）、终态防覆盖、Redis 不可用补发
- `terminal`      终态幂等回写业务状态 + 配额结算（唯一终态，单事务边界）
- `approval`      审批轮次 / 请求 ID 去重与转发（Temporal Signal 或兼容 Worker 通道）
- `reconcile`     对账：修复执行已结束但业务状态未更新的任务，补齐待投递事件
- `silent_input`  静默输入解析：显式参数 > 结构化静默输入 > 文本抽取 > 契约默认；资源标识服务端解析
- `compat`        兼容 Activity 的执行入口（Python 现有生成步骤，供 TS 通过内部接口调用）

数据库结构（业务库 SQLite/MySQL，启动时幂等建表）：
  workflow_task_map        task_id -> workflow_id / engine / status / pending_approval_round / ...
  workflow_pending_events  TS 上报事件先落库，再投影到 Redis Stream（不可用则补发）
  workflow_applied_events  已投影事件 ID（去重）与任务最大 seq（防倒退）
  workflow_task_params     已采用的业务参数值 / 来源 / config_version（静默输入契约 §8.2）
  workflow_approval_requests  (task_id, round, request_id) 审批请求去重记录
"""
