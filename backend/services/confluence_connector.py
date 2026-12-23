"""Confluence REST connector with revision-aware ingestion."""

from __future__ import annotations

import hashlib
import html
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

from services.connector_contract import ConnectorSource


class ConfluenceConnector:
    connector_id = "confluence"

    def __init__(self, base_url: str | None = None, api_token: str | None = None, username: str | None = None, timeout: int = 30):
        self.base_url = (base_url or os.getenv("CONFLUENCE_BASE_URL", "")).rstrip("/")
        self.api_token = api_token or os.getenv("CONFLUENCE_API_TOKEN", "")
        self.username = username or os.getenv("CONFLUENCE_USERNAME", "")
        self.timeout = timeout
        if not self.base_url or not self.api_token:
            raise RuntimeError("CONFLUENCE_BASE_URL and CONFLUENCE_API_TOKEN are required")

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        auth = (self.username, self.api_token) if self.username else None
        headers = {"Authorization": f"Bearer {self.api_token}"} if not auth else {}
        response = requests.request(method, f"{self.base_url}{path}", headers=headers, auth=auth, timeout=self.timeout, **kwargs)
        response.raise_for_status()
        return response.json()

    def scan(self, payload: dict[str, Any]) -> list[ConnectorSource]:
        page_ids = payload.get("page_ids") or []
        if isinstance(page_ids, str):
            page_ids = [item.strip() for item in page_ids.split(",") if item.strip()]
        if page_ids:
            return [ConnectorSource(source_id=str(page_id), title=str(page_id)) for page_id in page_ids]
        params = {"type": "page", "limit": min(100, int(payload.get("limit", 100))), "expand": "version,space"}
        if payload.get("space_key"):
            params["spaceKey"] = payload["space_key"]
        pages = self._request("GET", "/rest/api/content", params=params).get("results", [])
        return [ConnectorSource(source_id=str(page["id"]), title=page.get("title") or str(page["id"]), revision=str(page.get("version", {}).get("number") or ""), metadata={"space_key": page.get("space", {}).get("key")}) for page in pages]

    def fetch(self, source: ConnectorSource) -> dict[str, Any]:
        return self._request("GET", f"/rest/api/content/{source.source_id}", params={"expand": "body.storage,version,space"})

    def normalize(self, source: ConnectorSource, raw: dict[str, Any]) -> dict[str, Any]:
        title = raw.get("title") or source.title
        storage = raw.get("body", {}).get("storage", {}).get("value", "")
        revision = str(raw.get("version", {}).get("number") or source.revision or "")
        markdown = f"# {title}\n\n{self._html_to_markdown(storage)}\n"
        return {"title": title, "markdown": markdown, "revision": revision, "metadata": {"source": self.connector_id, "source_id": source.source_id, "space_key": raw.get("space", {}).get("key")}}

    def checkpoint(self, source: ConnectorSource, document_id: str, status: str, revision: str = "", checksum: str = "") -> None:
        from services.database_service import get_db_service
        get_db_service().upsert_sync_record(self.connector_id, source.source_id, document_id=document_id, revision=revision, checksum=checksum, sync_status=status)

    def delete(self, source_id: str) -> None:
        from services.database_service import get_db_service
        from services.document_ingest_service import remove_document_indexes
        record = get_db_service().get_sync_record(self.connector_id, source_id)
        if record and record.get("document_id"):
            remove_document_indexes(record["document_id"])
            get_db_service().soft_delete_document(record["document_id"])
        self.checkpoint(ConnectorSource(source_id=source_id, title=source_id), record.get("document_id", "") if record else "", "deleted")

    def sync(self, payload: dict[str, Any], app=None, parse_async: bool = True) -> dict[str, Any]:
        from services.database_service import get_db_service
        from services.document_ingest_service import create_document_from_path, remove_document_indexes

        db, started, created, skipped, failures = get_db_service(), time.perf_counter(), [], [], []
        upload_dir = Path(os.getenv("UPLOAD_FOLDER", Path(__file__).resolve().parents[1] / "uploads")) / "confluence"
        upload_dir.mkdir(parents=True, exist_ok=True)
        for source in self.scan(payload):
            try:
                normalized = self.normalize(source, self.fetch(source))
                checksum = hashlib.sha256(normalized["markdown"].encode("utf-8")).hexdigest()
                existing = db.get_sync_record(self.connector_id, source.source_id)
                if existing and existing.get("checksum") == checksum and existing.get("sync_status") == "success":
                    skipped.append(existing.get("document_id"))
                    continue
                current = db.find_document_by_source(self.connector_id, source.source_id)
                if current:
                    remove_document_indexes(current["id"])
                    db.soft_delete_document(current["id"])
                target = upload_dir / f"confluence_{source.source_id}.md"
                target.write_text(normalized["markdown"], encoding="utf-8")
                document_id = create_document_from_path(str(target), target.name, app=app, parse_async=parse_async, metadata={"source": self.connector_id, "source_id": source.source_id, "checksum": checksum, "tenant_id": str(payload.get("tenant_id") or "default"), "owner_id": str(payload.get("owner_id") or "connector")})
                self.checkpoint(source, document_id, "success", normalized["revision"], checksum)
                created.append(document_id)
            except Exception as exc:
                self.checkpoint(source, "", "error")
                failures.append({"source_id": source.source_id, "error": str(exc)})
        return {"connector_id": self.connector_id, "count": len(created), "document_ids": created, "skipped": skipped, "failures": failures, "sync_duration_ms": round((time.perf_counter() - started) * 1000)}

    @staticmethod
    def _html_to_markdown(value: str) -> str:
        text = value or ""
        text = re.sub(r"<table[^>]*>(.*?)</table>", ConfluenceConnector._table_to_markdown, text, flags=re.I | re.S)
        for level in range(6, 0, -1):
            text = re.sub(fr"<h{level}[^>]*>(.*?)</h{level}>", lambda item: f"\n{'#' * level} {ConfluenceConnector._strip_html(item.group(1))}\n", text, flags=re.I | re.S)
        text = re.sub(r"<li[^>]*>(.*?)</li>", lambda item: f"\n- {ConfluenceConnector._strip_html(item.group(1))}", text, flags=re.I | re.S)
        text = re.sub(r"<(?:p|div|br)[^>]*>", "\n", text, flags=re.I)
        text = re.sub(r"</(?:p|div|tr|table|ul|ol)[^>]*>", "\n", text, flags=re.I)
        text = re.sub(r"<(?:td|th)[^>]*>", "| ", text, flags=re.I)
        text = re.sub(r"</(?:td|th)[^>]*>", " ", text, flags=re.I)
        return re.sub(r"\n{3,}", "\n\n", ConfluenceConnector._strip_html(text)).strip()

    @staticmethod
    def _table_to_markdown(match: re.Match) -> str:
        rows = []
        for raw_row in re.findall(r"<tr[^>]*>(.*?)</tr>", match.group(1), flags=re.I | re.S):
            cells = [ConfluenceConnector._strip_html(cell) for cell in re.findall(r"<(?:th|td)[^>]*>(.*?)</(?:th|td)>", raw_row, flags=re.I | re.S)]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        return "\n" + "\n".join([
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join("---" for _ in rows[0]) + " |",
            *("| " + " | ".join(row) + " |" for row in rows[1:]),
        ]) + "\n"

    @staticmethod
    def _strip_html(value: str) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", value or "")).strip()
