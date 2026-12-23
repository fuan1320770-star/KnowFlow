"""静默输入解析（方案 §8.2）。

字段来源优先级（高 → 低）：
  1. explicit   显式业务参数（调用方随任务提交、用户已填写的合法业务参数）
  2. silent     结构化静默业务输入（系统上下文/历史设置，不含身份字段）
  3. extracted  从用户文本或允许抽取的静默文本中由模型抽取
  4. default    契约定义的默认值

系统字段（user_id / tenant_id / workspace_id / task_id / roles / permissions）由服务端从认证会话与持久化任务映射确定，
不参与授权决策，也**不**进入业务参数补齐（夹带的身份字段会被丢弃并记录审计判定）。
资源标识（如“上次使用的知识库”）由服务端按任务归属查询并校验可访问性后再返回；缺必填或多匹配 → awaiting_input。
恢复/重试沿用已采用的参数值、来源和 config_version（持久化在 workflow_task_params）。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CONFIG_VERSION = "silent-input/v1"

SOURCE_EXPLICIT = "explicit"
SOURCE_SILENT = "silent"
SOURCE_EXTRACTED = "extracted"
SOURCE_DEFAULT = "default"

SYSTEM_FIELDS = {
    "user_id", "tenant_id", "workspace_id", "task_id", "roles", "role_ids", "group_ids",
    "permissions", "is_admin", "owner_id", "auth", "token",
}

# 业务参数契约：字段 -> 默认值（None 表示必填，缺失进入 awaiting_input）
CONTRACT_DEFAULTS: Dict[str, Any] = {
    "topic": None,
    "article_type": "tutorial",
    "target_audience": "intermediate",
    "target_length": "medium",
    "image_style": "",
    "document_ids": None,       # None 表示未指定，由服务端自动检索；[] 表示显式不用文档
    "interactive": False,
    "deep_thinking": False,
    "background_investigation": True,
    "generate_cover_video": False,
    "video_aspect_ratio": "16:9",
}

RESOURCE_ID_FIELDS = {"document_ids", "knowledge_base_id", "source_ids", "publish_account_id"}


class SilentInputResolver:
    def __init__(self, *, knowledge_loader: Optional[Callable[[str, Dict[str, Any]], Tuple[str, bool]]] = None,
                 extractor: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None):
        # knowledge_loader(query, identity) -> (resource_id, accessible)；缺省按任务归属查询可访问资源
        self._knowledge_loader = knowledge_loader
        self._extractor = extractor

    def resolve(
        self,
        *,
        explicit: Dict[str, Any],
        silent_input: Optional[Dict[str, Any]],
        text: str = "",
        identity: Dict[str, Any],
        allowed_extract_fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """返回 {params, awaiting_input, dropped_identity_fields, audit}。"""
        explicit = dict(explicit or {})
        silent = dict(silent_input or {})
        audit: List[Dict[str, Any]] = []
        dropped: List[str] = []

        # 1) 清理夹带的身份字段（不得参与授权，也不参与业务参数）
        for container_name, container in (("explicit", explicit), ("silent", silent)):
            for key in list(container.keys()):
                if key.lower() in SYSTEM_FIELDS:
                    container.pop(key)
                    dropped.append(f"{container_name}.{key}")
                    audit.append({"field": key, "source": container_name, "decision": "dropped_identity_field"})

        # 2) 模型抽取（仅允许抽取的字段；身份字段一律忽略）
        extracted: Dict[str, Any] = {}
        if self._extractor is not None and text:
            try:
                raw = self._extractor(text, {k: v for k, v in silent.items() if k.lower() not in SYSTEM_FIELDS}) or {}
            except Exception as exc:
                logger.debug("参数抽取失败: %s", exc)
                raw = {}
            allowed = set(allowed_extract_fields or [k for k in CONTRACT_DEFAULTS if k not in RESOURCE_ID_FIELDS])
            for key, value in raw.items():
                if key.lower() in SYSTEM_FIELDS:
                    dropped.append(f"extracted.{key}")
                    audit.append({"field": key, "source": "extracted", "decision": "dropped_identity_field"})
                    continue
                if key in allowed and value not in (None, ""):
                    extracted[key] = value
        elif text and self._extractor is None:
            extracted = self._rule_extract(text)

        params: Dict[str, Any] = {}
        sources: Dict[str, str] = {}
        awaiting: List[str] = []

        def _apply(field: str, value: Any, source: str) -> None:
            if field in RESOURCE_ID_FIELDS:
                if value in ("ambiguous",):
                    awaiting.append(field)
                    params[field] = None
                    sources[field] = source
                    audit.append({"field": field, "source": source, "decision": "resource_ambiguous"})
                    return
                if value in ("last", "上次", "上次使用的知识库"):
                    resolved_id, accessible, note = self._resolve_resource(value, identity)
                    audit.append({"field": field, "source": source, "decision": note})
                    if not accessible or not resolved_id:
                        awaiting.append(field)
                        params[field] = None
                        sources[field] = source
                        return
                    value = resolved_id
            params[field] = value
            sources[field] = source

        for field, default in CONTRACT_DEFAULTS.items():
            value, source = self._pick(field, explicit, silent, extracted, default, audit)
            if value is None and default is None:
                awaiting.append(field)
                params[field] = None
                sources[field] = source
                continue
            _apply(field, value, source)

        # 契约外的资源标识字段（如 knowledge_base_id）：仅当调用方给出时处理，缺失不进入 awaiting
        for field in RESOURCE_ID_FIELDS - set(CONTRACT_DEFAULTS):
            if field not in explicit and field not in silent:
                continue
            raw_value, source = self._pick(field, explicit, silent, extracted, None, audit)
            if raw_value not in (None, ""):
                _apply(field, raw_value, source)

        params_out = {
            key: {"value": value, "source": sources.get(key, SOURCE_DEFAULT), "config_version": CONFIG_VERSION}
            for key, value in params.items()
        }
        for extra_key, extra_value in explicit.items():
            if extra_key not in params_out and extra_key.lower() not in SYSTEM_FIELDS:
                params_out[extra_key] = {"value": extra_value, "source": SOURCE_EXPLICIT, "config_version": CONFIG_VERSION}
        return {
            "params": params_out,
            "awaiting_input": sorted(set(awaiting)),
            "dropped_identity_fields": dropped,
            "audit": audit,
            "config_version": CONFIG_VERSION,
        }

    # ── 内部 ──

    @staticmethod
    def _pick(field: str, explicit: Dict[str, Any], silent: Dict[str, Any], extracted: Dict[str, Any],
              default: Any, audit: List[Dict[str, Any]]) -> Tuple[Any, str]:
        if field in explicit and explicit[field] not in (None, ""):
            audit.append({"field": field, "source": SOURCE_EXPLICIT, "decision": "used"})
            return explicit[field], SOURCE_EXPLICIT
        if field in silent and silent[field] not in (None, ""):
            audit.append({"field": field, "source": SOURCE_SILENT, "decision": "used"})
            return silent[field], SOURCE_SILENT
        if field in extracted and extracted[field] not in (None, ""):
            audit.append({"field": field, "source": SOURCE_EXTRACTED, "decision": "used"})
            return extracted[field], SOURCE_EXTRACTED
        audit.append({"field": field, "source": SOURCE_DEFAULT, "decision": "default"})
        return default, SOURCE_DEFAULT

    def _resolve_resource(self, reference: Any, identity: Dict[str, Any]) -> Tuple[Optional[str], bool, str]:
        if self._knowledge_loader is not None:
            try:
                resource_id, accessible = self._knowledge_loader(str(reference), identity)
                return resource_id, accessible, "resource_resolved" if (accessible and resource_id) else "resource_denied"
            except Exception as exc:
                logger.debug("资源标识解析失败: %s", exc)
                return None, False, "resource_error"
        try:
            from services.database_service import get_db_service

            docs = get_db_service().list_accessible_documents(
                str(identity.get("tenant_id") or "default"),
                str(identity.get("user_id") or "anonymous"),
                identity.get("role_ids") or [],
                identity.get("group_ids") or [],
            )
        except Exception:
            return None, False, "resource_unavailable"
        if not docs:
            return None, False, "no_accessible_resource"
        if len(docs) > 1:
            return None, False, "ambiguous_resource"
        return str(docs[0].get("id")), True, "resource_resolved"

    @staticmethod
    def _rule_extract(text: str) -> Dict[str, Any]:
        """无模型时的轻量抽取：标题/主题等可直接推断字段（确定性规则）。"""
        out: Dict[str, Any] = {}
        cleaned = re.sub(r"\s+", " ", (text or "")).strip()
        if not cleaned:
            return out
        m = re.search(r"(?:主题|题目|topic)\s*[:：]\s*(.{2,80})", cleaned, re.IGNORECASE)
        if m:
            out["topic"] = m.group(1).strip()
        if any(word in cleaned for word in ("小红书", "xhs")):
            out["article_type"] = "tutorial"
        if "代码" in cleaned or "代码块" in cleaned:
            out["target_length"] = "long"
        return out


def _source_of(value: Any, field: str, explicit: Dict[str, Any], silent: Dict[str, Any], extracted: Dict[str, Any]) -> str:
    if field in explicit and explicit.get(field) == value:
        return SOURCE_EXPLICIT
    if field in silent and silent.get(field) == value:
        return SOURCE_SILENT
    if field in extracted and extracted.get(field) == value:
        return SOURCE_EXTRACTED
    return SOURCE_DEFAULT


def flat_params(resolved: Dict[str, Any]) -> Dict[str, Any]:
    """把 {field: {value, source, config_version}} 展平为 {field: value}（供生成步骤使用）。

    同时接受 resolve() 的完整返回值（`{"params": {...}, ...}`）。
    """
    source = (resolved or {}).get("params") if isinstance(resolved, dict) and "params" in resolved else (resolved or {})
    return {k: v.get("value") if isinstance(v, dict) and "value" in v else v for k, v in (source or {}).items()}


def get_resolver() -> SilentInputResolver:
    return SilentInputResolver()
