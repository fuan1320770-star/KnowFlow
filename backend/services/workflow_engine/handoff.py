"""任务交接（方案 §2 第 1–3 条）：Python 接收任务时持久化映射，Redis Worker 认领后按引擎分派。

1. 提交时（API 侧）：写 task_queue 行 + workflow_task_map（task_id、租户、空间、所有者、引擎类型、
   稳定 workflow_id）；重复提交/重投时读取同一份映射。
2. Worker 认领任务后：
   - engine=python  → 旧路径（default_executor 的 BlogService）；
   - engine=temporal → 用稳定 ID 启动 Temporal Workflow（经 TS 服务），确认 Workflow 已持久化接收后
     按现有队列契约 ACK 并释放执行槽；启动结果未知时按同一 ID 查询或重试，已接收视为交接成功。
3. 等待大纲确认期间释放执行槽（Worker 不占执行槽；任务状态由 Python 映射/权威表维护）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional, Tuple

from .client import WorkflowClientError, WorkflowTsClient, get_client
from .config import ENGINE_PYTHON, ENGINE_TEMPORAL, SCHEMA_VERSION, get_config, stable_workflow_id
from .silent_input import SilentInputResolver, flat_params
from .store import WorkflowStore

logger = logging.getLogger(__name__)


def resolve_engine(explicit_engine: Optional[str] = None, payload: Optional[Dict[str, Any]] = None,
                   *, task_id: str = "", tenant_id: str = "", workspace_id: str = "", user_id: str = "") -> str:
    """引擎归属：任务上显式指定 > payload 里的 workflow_engine > 灰度路由（阶段 3）> 环境默认 WORKFLOW_ENGINE。

    灰度路由（services/workflow_engine/rollout.py）：按租户/空间/用户白名单 + 百分比稳定分桶决定新任务是否走
    Temporal；ROLLOUT_PAUSED 或关闭灰度时回退 python；任务显式指定 engine（如运维受控重试）不参与灰度判定。
    """
    payload = payload or {}
    for candidate in (explicit_engine, payload.get("workflow_engine"), payload.get("engine")):
        if candidate in (ENGINE_PYTHON, ENGINE_TEMPORAL):
            return candidate
    cfg = get_config()
    try:
        from .rollout import decide_rollout

        decision = decide_rollout(
            task_id or str(payload.get("task_id") or ""),
            tenant_id=tenant_id or str(payload.get("tenant_id") or ""),
            workspace_id=workspace_id or str(payload.get("workspace_id") or ""),
            user_id=user_id or str(payload.get("user_id") or ""),
            explicit_engine=None,
            default_engine=cfg.default_engine,
        )
        return decision["engine"]
    except Exception:
        logger.debug("灰度路由判定异常，回落默认引擎", exc_info=True)
        return cfg.default_engine


def resolve_engine_with_reason(
    explicit_engine: Optional[str] = None, payload: Optional[Dict[str, Any]] = None,
    *, task_id: str = "", tenant_id: str = "", workspace_id: str = "", user_id: str = "",
) -> Dict[str, Any]:
    """同 resolve_engine，但返回判定依据（engine/reason/bucket/matched），供审计与运营查询。"""
    payload = payload or {}
    for candidate in (explicit_engine, payload.get("workflow_engine"), payload.get("engine")):
        if candidate in (ENGINE_PYTHON, ENGINE_TEMPORAL):
            return {"engine": candidate, "reason": "explicit", "bucket": None, "matched": []}
    try:
        from .rollout import decide_rollout

        return decide_rollout(
            task_id or str(payload.get("task_id") or ""),
            tenant_id=tenant_id or str(payload.get("tenant_id") or ""),
            workspace_id=workspace_id or str(payload.get("workspace_id") or ""),
            user_id=user_id or str(payload.get("user_id") or ""),
            explicit_engine=None,
            default_engine=get_config().default_engine,
        )
    except Exception:
        return {"engine": get_config().default_engine, "reason": "fallback_error", "bucket": None, "matched": []}


def build_identity(payload: Dict[str, Any], user=None) -> Dict[str, Any]:
    """系统字段身身份：只来自认证会话 + 持久化任务信息，不从业务文本推断。"""
    payload = payload or {}
    if user is None:
        try:
            from services.auth.context import current_user_context
            user = current_user_context()
        except Exception:
            user = None
    user_id = getattr(user, "user_id", None) or payload.get("user_id") or os.getenv("USER_DEFAULT_ID", "default")
    # 系统字段只来自认证会话（令牌 claims）与持久化信息；业务 payload 里的 tenant/workspace 仅在无会话时兜底
    tenant_id = (getattr(user, "tenant_id", None) or payload.get("tenant_id")) if user is not None else payload.get("tenant_id")
    tenant_id = tenant_id or os.getenv("WORKFLOW_DEFAULT_TENANT_ID", "default")
    workspace_id = (getattr(user, "workspace_id", None) or payload.get("workspace_id") or "") if user is not None else (payload.get("workspace_id") or "")
    role_ids = list(getattr(user, "roles", None) or [])
    return {
        "user_id": str(user_id),
        "tenant_id": str(tenant_id),
        "workspace_id": str(workspace_id),
        "role_ids": role_ids,
        "group_ids": [],
        "is_admin": bool(getattr(user, "is_admin", False)),
        "task_id": payload.get("task_id") or "",
    }


def prepare_task(
    task_id: str,
    payload: Dict[str, Any],
    *,
    engine: Optional[str] = None,
    store: Optional[WorkflowStore] = None,
    user=None,
) -> Dict[str, Any]:
    """提交时调用：解析引擎 + 静默输入参数，持久化任务映射，返回交接信息。

    重复提交/重投时读取同一份映射与已采用的参数（恢复沿用已确认业务参数）。
    """
    store = store or WorkflowStore()
    cfg = get_config()
    workflow_id = stable_workflow_id(task_id, prefix=str(payload.get("kind") or "blog"))
    identity = build_identity({**(payload or {}), "task_id": task_id}, user=user)
    decision = resolve_engine_with_reason(
        engine, payload, task_id=task_id, tenant_id=identity["tenant_id"],
        workspace_id=identity["workspace_id"], user_id=identity["user_id"],
    )
    effective_engine = decision["engine"]

    existing = store.get_map(task_id)
    if existing is not None and existing.get("workflow_id"):
        # 重复提交 / 重投：同一份映射；沿用已采用参数
        params = store.load_params(task_id)
        return {
            "task_id": task_id,
            "engine": existing.get("engine") or ENGINE_PYTHON,
            "workflow_id": existing.get("workflow_id"),
            "tenant_id": existing.get("tenant_id") or identity["tenant_id"],
            "workspace_id": existing.get("workspace_id") or identity["workspace_id"],
            "owner_id": existing.get("owner_id") or identity["user_id"],
            "params": params or _resolve_params(payload, identity),
            "reused": True,
        }

    params = _resolve_params(payload, identity)
    config_version = (params.get("config_version") if isinstance(params, dict) else None) or ""
    mapping = store.create_or_get_map(
        task_id,
        workflow_id=workflow_id,
        engine=effective_engine,
        tenant_id=identity["tenant_id"],
        workspace_id=identity["workspace_id"],
        owner_id=identity["user_id"],
        schema_version=SCHEMA_VERSION,
        config_version=config_version,
        status="submitted",
    )
    if params:
        store.save_params(task_id, params, config_version)
    if effective_engine == ENGINE_TEMPORAL:
        try:
            store.record_rollout(task_id, decision["engine"], decision["reason"], decision.get("bucket"),
                                 tenant_id=identity["tenant_id"], workspace_id=identity["workspace_id"],
                                 owner_id=identity["user_id"], detail={"matched": decision.get("matched") or []})
        except Exception:
            logger.debug("记录灰度判定失败 task=%s", task_id, exc_info=True)
    return {
        "task_id": task_id,
        "engine": effective_engine,
        "rollout": decision,
        "workflow_id": mapping.get("workflow_id") or workflow_id,
        "tenant_id": identity["tenant_id"],
        "workspace_id": identity["workspace_id"],
        "owner_id": identity["user_id"],
        "params": params,
        "reused": False,
    }


def _resolve_params(payload: Dict[str, Any], identity: Dict[str, Any]) -> Dict[str, Any]:
    """静默输入补齐：显式业务参数 > 结构化静默输入 > 文本抽取 > 契约默认。"""
    payload = dict(payload or {})
    explicit = {k: v for k, v in payload.items() if v is not None}
    silent = dict(payload.get("silent_input") or {})
    text = str(payload.get("source_material") or payload.get("topic") or "")
    extracted_text = str(payload.get("silent_text") or "")
    resolver = SilentInputResolver()
    resolved = resolver.resolve(
        explicit=explicit,
        silent_input=silent,
        text=f"{text} {extracted_text}".strip(),
        identity=identity,
    )
    resolved["topic"] = resolved["params"].get("topic") or {"value": payload.get("topic") or "", "source": "explicit", "config_version": resolved["config_version"]}
    return {
        "params": resolved["params"],
        "awaiting_input": resolved["awaiting_input"],
        "dropped_identity_fields": resolved["dropped_identity_fields"],
        "audit": resolved["audit"],
        "config_version": resolved["config_version"],
    }


def build_ts_payload(prepared: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """组装发给 TS 服务的启动请求（业务参数为展平值；系统字段由 Python 解析后显式传递）。"""
    params_meta = prepared.get("params") or {}
    flat = flat_params(params_meta) if isinstance(params_meta, dict) and "params" in params_meta else dict(params_meta or {})
    target_length = str(flat.get("target_length") or "medium")
    interactive = bool(flat.get("interactive", False)) and (payload or {}).get("target_length") != "mini"
    if os.getenv("OUTLINE_AUTO_CONFIRM", "false").lower() == "true":
        interactive = False
    cfg = get_config()
    # 阶段 2：TS 主链路节点开关（默认启用；可用环境变量回退兼容 Activity）
    research_enabled = os.getenv("WORKFLOW_TS_RESEARCH", "true").lower() not in ("0", "false", "off")
    review_enabled = os.getenv("WORKFLOW_TS_REVIEW", "true").lower() not in ("0", "false", "off")
    compat_outline = os.getenv("WORKFLOW_TS_COMPAT_OUTLINE", "false").lower() in ("1", "true", "on")
    return {
        "task_id": prepared["task_id"],
        "workflow_id": prepared["workflow_id"],
        "tenant_id": prepared["tenant_id"],
        "workspace_id": prepared["workspace_id"],
        "user_id": prepared["owner_id"],
        "params": {
            **flat,
            "interactive": interactive,
            "max_concurrent_sections": int(os.getenv("MAX_CONCURRENT_SECTIONS", "3")),
            "research": research_enabled,
            "review": review_enabled,
            "compat_outline": compat_outline,
            "target_audience": str(flat.get("target_audience") or "intermediate"),
        },
        "params_meta": params_meta if isinstance(params_meta, dict) else {},
        "config_version": cfg.schema_version if hasattr(cfg, "schema_version") else SCHEMA_VERSION,
        "interactive": interactive,
        "approval_timeout_seconds": cfg.approval_timeout_seconds,
        "schema_version": SCHEMA_VERSION,
    }


def handoff_to_temporal(
    task_id: str,
    payload: Dict[str, Any],
    *,
    client: Optional[WorkflowTsClient] = None,
    store: Optional[WorkflowStore] = None,
) -> Tuple[bool, str]:
    """Worker 侧交接：用稳定 ID 启动 Temporal Workflow；结果未知时先查询再重试。

    返回 (handed_off, workflow_id)。已接收的 Workflow 视为交接成功。
    """
    store = store or WorkflowStore()
    client = client or get_client()
    prepared = prepare_task(task_id, payload, engine=ENGINE_TEMPORAL, store=store)
    workflow_id = prepared["workflow_id"]
    ts_payload = build_ts_payload(prepared, payload)

    try:
        resp = client.start_blog_workflow(ts_payload)
        store.update_map(task_id, status="submitted", last_sync_at=_now_iso())
        logger.info("[Handoff] task=%s workflow=%s 已交接 (%s)", task_id, workflow_id, resp.get("run_id") or resp.get("status"))
        return True, workflow_id
    except WorkflowClientError as exc:
        # 启动结果未知：按同一 ID 查询；已存在视为交接成功
        try:
            existing = client.query_workflow_by_task(task_id)
            if existing and (existing.get("workflow_id") == workflow_id or existing.get("status") in ("running", "waiting", "submitted")):
                store.update_map(task_id, status="submitted", last_sync_at=_now_iso())
                logger.info("[Handoff] task=%s workflow=%s 查询确认已交接", task_id, workflow_id)
                return True, workflow_id
        except WorkflowClientError:
            pass
        # 再重试一次（客户端内部错误不明时可重试；同 workflow_id 幂等）
        try:
            client.start_blog_workflow(ts_payload)
            store.update_map(task_id, status="submitted", last_sync_at=_now_iso())
            return True, workflow_id
        except WorkflowClientError as exc2:
            logger.error("[Handoff] task=%s workflow=%s 交接失败: %s", task_id, workflow_id, exc2)
            store.update_map(task_id, status="handoff_failed", last_sync_at=_now_iso())
            return False, workflow_id


def _now_iso() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def get_handoff_store() -> WorkflowStore:
    return WorkflowStore()
