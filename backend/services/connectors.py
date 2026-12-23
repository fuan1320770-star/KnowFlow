"""External knowledge source connector registry."""
from __future__ import annotations

import os
import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from services.connector_contract import ConnectorSource, EnterpriseConnector


@dataclass(frozen=True)
class ConnectorDescriptor:
    id: str
    name: str
    kind: str
    status: str
    capabilities: tuple[str, ...]
    description: str


class ConnectorRegistry:
    """Describe and dispatch knowledge source adapters."""

    def list_connectors(self) -> list[dict[str, Any]]:
        local_path = Path(os.getenv("CONNECTOR_LOCAL_DIRECTORY", "materials"))
        feishu_ready = bool(os.getenv("FEISHU_APP_ID") and os.getenv("FEISHU_APP_SECRET"))
        confluence_ready = bool(os.getenv("CONFLUENCE_BASE_URL") and os.getenv("CONFLUENCE_API_TOKEN"))
        sharepoint_ready = bool(os.getenv("MS_GRAPH_TENANT_ID") and os.getenv("MS_GRAPH_CLIENT_ID") and os.getenv("MS_GRAPH_CLIENT_SECRET"))
        descriptors = [
            ConnectorDescriptor(
                "local_files", "本地文件", "file", "ready" if local_path.exists() else "needs_setup",
                ("sync", "parse", "chunk", "index"), "读取 PDF、Markdown、TXT 并复用现有知识入库流程。",
            ),
            ConnectorDescriptor(
                "feishu_docs", "飞书文档", "collaboration", "configured" if feishu_ready else "needs_setup",
                ("sync", "webhook"), "同步飞书云文档 Block，并进入统一 Document Schema。",
            ),
            ConnectorDescriptor(
                "confluence", "Confluence", "wiki", "configured" if confluence_ready else "needs_setup",
                ("scan", "fetch", "normalize", "incremental"), "Confluence REST API adapter; requires base URL and API token.",
            ),
            ConnectorDescriptor(
                "sharepoint_onedrive", "SharePoint / OneDrive", "cloud", "configured" if sharepoint_ready else "needs_setup",
                ("scan", "fetch", "normalize", "incremental", "webhook"), "Microsoft Graph adapter; requires tenant, client ID and client secret.",
            ),
            ConnectorDescriptor(
            "wecom_docs", "企业微信文档", "collaboration", "needs_setup",
                ("sync", "webhook"), "企业微信文档与群机器人接入适配器。",
            ),
            ConnectorDescriptor(
                "dingtalk_docs", "钉钉文档", "collaboration", "needs_setup",
                ("sync", "webhook"), "钉钉文档与工作通知接入适配器。",
            ),
            ConnectorDescriptor(
                "cloud_drive", "企业网盘", "cloud", "needs_setup",
                ("sync", "incremental"), "OneDrive、百度网盘和阿里云盘的统一同步入口。",
            ),
        ]
        return [asdict(item) for item in descriptors]

    def sync(self, connector_id: str, payload: dict[str, Any], app=None) -> dict[str, Any]:
        if connector_id == "confluence":
            if not (os.getenv("CONFLUENCE_BASE_URL") and os.getenv("CONFLUENCE_API_TOKEN")):
                raise NotImplementedError("connector 'confluence' requires CONFLUENCE_BASE_URL and CONFLUENCE_API_TOKEN")
            from services.confluence_connector import ConfluenceConnector
            return ConfluenceConnector().sync(payload, app=app, parse_async=True)
        if connector_id == "sharepoint_onedrive":
            if not (os.getenv("MS_GRAPH_TENANT_ID") and os.getenv("MS_GRAPH_CLIENT_ID") and os.getenv("MS_GRAPH_CLIENT_SECRET")):
                raise NotImplementedError("connector 'sharepoint_onedrive' requires Microsoft Graph credentials")
            from services.sharepoint_onedrive_connector import SharePointOneDriveConnector
            return SharePointOneDriveConnector().sync(payload, app=app, parse_async=True)
        if connector_id == "feishu_docs":
            if not (os.getenv("FEISHU_APP_ID") and os.getenv("FEISHU_APP_SECRET")):
                raise NotImplementedError("connector 'feishu_docs' is not configured")
            supplied_ids = payload.get('document_ids') or payload.get('document_id') or payload.get('url') or ''
            document_ids = [value.strip() for value in supplied_ids.split(',')] if isinstance(supplied_ids, str) else list(supplied_ids)
            if not document_ids:
                raise ValueError("document_id or document_ids is required for feishu_docs")
            from services.feishu_connector import FeishuDocxConnector
            connector = FeishuDocxConnector()
            if len(document_ids) == 1:
                return connector.sync(document_ids[0], app=app, parse_async=True)
            return connector.sync_many(document_ids, app=app, parse_async=True)
        if connector_id != "local_files":
            raise NotImplementedError(f"connector '{connector_id}' is not configured")

        configured_root = os.getenv("CONNECTOR_LOCAL_DIRECTORY", "").strip()
        requested = Path(payload.get("directory") or configured_root or "materials").expanduser().resolve()
        # Desktop users may select an arbitrary local directory. Set
        # CONNECTOR_LOCAL_RESTRICTED=true to enforce the configured root.
        if os.getenv("CONNECTOR_LOCAL_RESTRICTED", "false").lower() == "true":
            root = Path(configured_root or "materials").expanduser().resolve()
            if root not in requested.parents and requested != root:
                raise ValueError("directory must stay inside CONNECTOR_LOCAL_DIRECTORY")
        if not requested.exists() or not requested.is_dir():
            raise ValueError(f"directory does not exist: {requested}")

        from services.database_service import get_db_service
        from services.document_ingest_service import create_document_from_path, is_supported_document, remove_document_indexes

        db = get_db_service()
        created, updated, skipped, deleted = [], [], [], []
        discovered = set()
        for path in sorted(requested.rglob("*")):
            if path.is_file() and is_supported_document(path.name):
                source_id = str(path.resolve())
                discovered.add(source_id)
                checksum = hashlib.sha256(path.read_bytes()).hexdigest()
                record = db.get_sync_record(connector_id, source_id)
                if record and record.get('checksum') == checksum and record.get('sync_status') == 'success':
                    skipped.append(record.get('document_id'))
                    continue
                existing = db.find_document_by_source('local_files', source_id)
                if existing:
                    remove_document_indexes(existing['id'])
                    db.soft_delete_document(existing['id'])
                    updated.append(existing['id'])
                try:
                    ingest_metadata = {
                        'source': 'local_files', 'source_id': source_id, 'checksum': checksum,
                        'tenant_id': str(payload.get('tenant_id') or 'default'), 'owner_id': str(payload.get('owner_id') or 'connector'),
                    }
                    try:
                        document_id = create_document_from_path(str(path), path.name, app=app, parse_async=True, metadata=ingest_metadata)
                    except TypeError as exc:
                        # Preserve compatibility with third-party adapters using the legacy signature.
                        if 'metadata' not in str(exc):
                            raise
                        document_id = create_document_from_path(str(path), path.name, app=app, parse_async=True)
                    db.upsert_sync_record(connector_id, source_id, document_id=document_id, checksum=checksum, sync_status='success')
                    created.append(document_id)
                except Exception as exc:
                    db.upsert_sync_record(connector_id, source_id, checksum=checksum, sync_status='error', error_message=str(exc))
        for record in db.list_sync_records(connector_id):
            source_id = record.get('source_id', '')
            # A connector can manage more than one local root. Only reconcile
            # records physically inside this run's requested directory.
            try:
                source_path = Path(source_id).resolve()
                if requested not in source_path.parents and source_path != requested:
                    continue
            except (OSError, ValueError):
                continue
            if source_id and source_id not in discovered:
                if record.get('document_id'):
                    remove_document_indexes(record['document_id'])
                    db.soft_delete_document(record['document_id'])
                    deleted.append(record['document_id'])
                db.upsert_sync_record(connector_id, source_id, document_id=record.get('document_id'), checksum=record.get('checksum'), sync_status='deleted')
        return {'connector_id': connector_id, 'directory': str(requested), 'document_ids': created, 'count': len(created), 'updated': updated, 'skipped': skipped, 'deleted': deleted}


connector_registry = ConnectorRegistry()
