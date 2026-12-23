"""灰度路由（方案 §7 阶段 3 / §10 阶段 3）：按租户、空间、用户控制新任务的引擎归属，支持暂停放量与回退。

规则（全部来自环境变量，默认安全：不开启灰度时沿用 WORKFLOW_ENGINE 全局开关）：
  WORKFLOW_ROLLOUT_ENABLED=true|false   灰度总开关（false 时用全局 WORKFLOW_ENGINE）
  WORKFLOW_ROLLOUT_TENANTS=tn1,tn2     允许走 Temporal 的租户（白名单，空 = 不按租户限制）
  WORKFLOW_ROLLOUT_WORKSPACES=ws1,ws2  允许走 Temporal 的空间（白名单）
  WORKFLOW_ROLLOUT_USERS=u1,u2         允许走 Temporal 的用户（白名单）
  WORKFLOW_ROLLOUT_PERCENT=0-100       百分比灰度（按 task_id 稳定哈希，保证同一任务重复提交归属一致）
  WORKFLOW_ROLLOUT_PAUSED=true         紧急暂停：新任务全部回退 python，已在途 Temporal 任务继续收尾

语义：
- 暂停（PAUSED）优先于任何白名单：新任务走 python；在途 Temporal 任务不受影响（映射里 engine=temporal 继续收尾）；
- 白名单维度之间是 AND（租户白名单 + 空间白名单 + 用户白名单同时满足才进入百分比判定；空列表不限制）；
- 百分比按 task_id 的稳定哈希分桶（同一任务重投结果一致，不会出现「提交时 temporal、重投时 python」）；
- 回退：把 ROLLOUT_ENABLED=false 或 PAUSED=true 即可让新任务回到 python；已绑定 temporal 的任务按映射继续处理。
"""
from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ENGINE_PYTHON = "python"
ENGINE_TEMPORAL = "temporal"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str) -> List[str]:
    raw = os.getenv(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class RolloutConfig:
    enabled: bool = False
    paused: bool = False
    tenants: List[str] = field(default_factory=list)
    workspaces: List[str] = field(default_factory=list)
    users: List[str] = field(default_factory=list)
    percent: int = 0

    @classmethod
    def from_env(cls) -> "RolloutConfig":
        try:
            percent = int(os.getenv("WORKFLOW_ROLLOUT_PERCENT", "0") or 0)
        except ValueError:
            percent = 0
        return cls(
            enabled=_env_bool("WORKFLOW_ROLLOUT_ENABLED", False),
            paused=_env_bool("WORKFLOW_ROLLOUT_PAUSED", False),
            tenants=_env_list("WORKFLOW_ROLLOUT_TENANTS"),
            workspaces=_env_list("WORKFLOW_ROLLOUT_WORKSPACES"),
            users=_env_list("WORKFLOW_ROLLOUT_USERS"),
            percent=max(0, min(100, percent)),
        )


def bucket_for_task(task_id: str) -> int:
    """稳定分桶（0-99）：同一 task_id 永远落入同一桶（重复提交/重投归属一致）。"""
    digest = hashlib.sha256(str(task_id or "").encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100


def decide_rollout(
    task_id: str,
    *,
    tenant_id: str = "",
    workspace_id: str = "",
    user_id: str = "",
    explicit_engine: Optional[str] = None,
    default_engine: Optional[str] = None,
    cfg: Optional[RolloutConfig] = None,
) -> Dict[str, Any]:
    """决定新任务引擎归属，返回 {engine, reason, bucket, matched}。"""
    if explicit_engine in (ENGINE_PYTHON, ENGINE_TEMPORAL):
        # 任务显式指定（例如运维受控重试固定原引擎 / 回滚验证）：直接采用，不参与灰度判定
        return {"engine": explicit_engine, "reason": "explicit", "bucket": None, "matched": []}
    cfg = cfg or RolloutConfig.from_env()
    global_default = default_engine or (os.getenv("WORKFLOW_ENGINE", ENGINE_PYTHON).strip().lower() or ENGINE_PYTHON)
    if global_default not in (ENGINE_PYTHON, ENGINE_TEMPORAL):
        global_default = ENGINE_PYTHON
    if not cfg.enabled:
        # 未开启灰度：沿用全局开关（WORKFLOW_ENGINE），回滚时只需关掉它
        return {"engine": global_default, "reason": "global_default", "bucket": None, "matched": []}
    if cfg.paused:
        return {"engine": ENGINE_PYTHON, "reason": "rollout_paused", "bucket": None, "matched": []}
    if global_default != ENGINE_TEMPORAL and not cfg.enabled:
        return {"engine": ENGINE_PYTHON, "reason": "global_default", "bucket": None, "matched": []}

    matched: List[str] = []
    if cfg.tenants:
        if str(tenant_id or "") not in cfg.tenants:
            return {"engine": ENGINE_PYTHON, "reason": "tenant_not_in_rollout", "bucket": None, "matched": matched}
        matched.append("tenant")
    if cfg.workspaces:
        if str(workspace_id or "") not in cfg.workspaces:
            return {"engine": ENGINE_PYTHON, "reason": "workspace_not_in_rollout", "bucket": None, "matched": matched}
        matched.append("workspace")
    if cfg.users:
        if str(user_id or "") not in cfg.users:
            return {"engine": ENGINE_PYTHON, "reason": "user_not_in_rollout", "bucket": None, "matched": matched}
        matched.append("user")
    bucket = bucket_for_task(task_id)
    if cfg.percent >= 100 or bucket < cfg.percent:
        matched.append("percent")
        return {"engine": ENGINE_TEMPORAL, "reason": "rollout_matched", "bucket": bucket, "matched": matched}
    return {"engine": ENGINE_PYTHON, "reason": "outside_percent", "bucket": bucket, "matched": matched}


def describe_rollout(cfg: Optional[RolloutConfig] = None) -> Dict[str, Any]:
    cfg = cfg or RolloutConfig.from_env()
    return {
        "enabled": cfg.enabled,
        "paused": cfg.paused,
        "tenants": cfg.tenants,
        "workspaces": cfg.workspaces,
        "users": cfg.users,
        "percent": cfg.percent,
        "global_default": os.getenv("WORKFLOW_ENGINE", ENGINE_PYTHON),
    }
