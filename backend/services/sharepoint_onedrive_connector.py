"""Microsoft Graph Drive connector for SharePoint and OneDrive files."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any

import requests

from services.connector_contract import ConnectorSource
from services.document_ingest_service import is_supported_document


GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class SharePointOneDriveConnector:
    connector_id = "sharepoint_onedrive"

    def __init__(self, tenant_id: str | None = None, client_id: str | None = None, client_secret: str | None = None, timeout: int = 30):
        self.tenant_id = tenant_id or os.getenv("MS_GRAPH_TENANT_ID", "")
        self.client_id = client_id or os.getenv("MS_GRAPH_CLIENT_ID", "")
        self.client_secret = client_secret or os.getenv("MS_GRAPH_CLIENT_SECRET", "")
        self.timeout = timeout
        self._access_token = ""
        if not all((self.tenant_id, self.client_id, self.client_secret)):
            raise RuntimeError("MS_GRAPH_TENANT_ID, MS_GRAPH_CLIENT_ID and MS_GRAPH_CLIENT_SECRET are required")

    def authenticate(self) -> str:
        response = requests.post(
            f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
            data={"client_id": self.client_id, "client_secret": self.client_secret, "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        self._access_token = response.json().get("access_token", "")
        if not self._access_token:
            raise RuntimeError("Microsoft Graph authentication returned no access token")
        return self._access_token

    def _headers(self) -> dict[str, str]:
        if not self._access_token:
            self.authenticate()
        return {"Authorization": f"Bearer {self._access_token}"}

    def _request(self, path: str, **kwargs: Any) -> dict[str, Any]:
        response = requests.get(f"{GRAPH_BASE}{path}", headers=self._headers(), timeout=self.timeout, **kwargs)
        response.raise_for_status()
        return response.json()

    def _download(self, path: str) -> bytes:
        response = requests.get(f"{GRAPH_BASE}{path}", headers=self._headers(), timeout=self.timeout, allow_redirects=True)
        response.raise_for_status()
        return response.content

    def scan(self, payload: dict[str, Any]) -> list[ConnectorSource]:
        drive_id = str(payload.get("drive_id") or "").strip()
        if not drive_id:
            raise ValueError("drive_id is required for sharepoint_onedrive")
        folder_id = str(payload.get("folder_id") or "root").strip()
        path = f"/drives/{drive_id}/root/children" if folder_id == "root" else f"/drives/{drive_id}/items/{folder_id}/children"
        sources: list[ConnectorSource] = []
        while path:
            page = self._request(path)
            for item in page.get("value", []):
                name = str(item.get("name") or "")
                if item.get("file") and is_supported_document(name):
                    sources.append(ConnectorSource(source_id=str(item["id"]), title=name, revision=str(item.get("eTag") or item.get("lastModifiedDateTime") or ""), metadata={"drive_id": drive_id, "folder_id": folder_id, "web_url": item.get("webUrl"), "mime_type": item.get("file", {}).get("mimeType")}))
            next_link = page.get("@odata.nextLink")
            path = next_link.replace(GRAPH_BASE, "") if isinstance(next_link, str) and next_link.startswith(GRAPH_BASE) else ""
        return sources

    def fetch(self, source: ConnectorSource) -> bytes:
        drive_id = source.metadata.get("drive_id")
        if not drive_id:
            raise ValueError("Graph source is missing drive_id")
        return self._download(f"/drives/{drive_id}/items/{source.source_id}/content")

    def normalize(self, source: ConnectorSource, raw: bytes) -> dict[str, Any]:
        return {"filename": source.title, "content": raw, "revision": source.revision or "", "metadata": {"source": self.connector_id, "source_id": source.source_id, **source.metadata}}

    def checkpoint(self, source: ConnectorSource, document_id: str, status: str, revision: str = "", checksum: str = "") -> None:
        from services.database_service import get_db_service
        get_db_service().upsert_sync_record(self.connector_id, source.source_id, document_id=document_id, revision=revision, checksum=checksum, sync_status=status)

    def delete(self, source_id: str) -> None:
        from services.database_service import get_db_service
        from services.document_ingest_service import remove_document_indexes
        db, record = get_db_service(), get_db_service().get_sync_record(self.connector_id, source_id)
        if record and record.get("document_id"):
            remove_document_indexes(record["document_id"])
            db.soft_delete_document(record["document_id"])
        self.checkpoint(ConnectorSource(source_id=source_id, title=source_id), record.get("document_id", "") if record else "", "deleted")

    def sync(self, payload: dict[str, Any], app=None, parse_async: bool = True) -> dict[str, Any]:
        from services.database_service import get_db_service
        from services.document_ingest_service import create_document_from_path, remove_document_indexes

        db, started, created, skipped, failures = get_db_service(), time.perf_counter(), [], [], []
        target_dir = Path(os.getenv("UPLOAD_FOLDER", Path(__file__).resolve().parents[1] / "uploads")) / "sharepoint"
        target_dir.mkdir(parents=True, exist_ok=True)
        for source in self.scan(payload):
            try:
                normalized = self.normalize(source, self.fetch(source))
                checksum = hashlib.sha256(normalized["content"]).hexdigest()
                existing = db.get_sync_record(self.connector_id, source.source_id)
                if existing and existing.get("checksum") == checksum and existing.get("sync_status") == "success":
                    skipped.append(existing.get("document_id"))
                    continue
                current = db.find_document_by_source(self.connector_id, source.source_id)
                if current:
                    remove_document_indexes(current["id"])
                    db.soft_delete_document(current["id"])
                target = target_dir / f"{source.source_id}_{Path(normalized['filename']).name}"
                target.write_bytes(normalized["content"])
                document_id = create_document_from_path(str(target), normalized["filename"], app=app, parse_async=parse_async, metadata={"source": self.connector_id, "source_id": source.source_id, "checksum": checksum, "tenant_id": str(payload.get("tenant_id") or "default"), "owner_id": str(payload.get("owner_id") or "connector")})
                self.checkpoint(source, document_id, "success", normalized["revision"], checksum)
                created.append(document_id)
            except Exception as exc:
                self.checkpoint(source, "", "error")
                failures.append({"source_id": source.source_id, "error": str(exc)})
        return {"connector_id": self.connector_id, "count": len(created), "document_ids": created, "skipped": skipped, "failures": failures, "sync_duration_ms": round((time.perf_counter() - started) * 1000)}
