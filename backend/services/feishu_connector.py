"""Feishu Docx Connector: Block API -> unified document -> existing ingest pipeline."""
from __future__ import annotations

import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests


FEISHU_API_BASE = "https://open.feishu.cn/open-apis"


@dataclass
class UnifiedDocument:
    id: str
    title: str
    source: str
    content: list[dict[str, Any]]
    metadata: dict[str, Any]

    def to_markdown(self) -> str:
        lines = [f"# {self.title}", ""]
        for item in self.content:
            value = item.get("value", "").strip()
            if not value:
                continue
            if item["type"] == "heading":
                level = max(1, min(6, int(item.get("level", 2))))
                lines.extend([f"{'#' * level} {value}", ""])
            elif item["type"] == "code":
                language = item.get("language", "")
                lines.extend([f"```{language}", value, "```", ""])
            elif item["type"] == "quote":
                lines.extend([f"> {value}", ""])
            elif item["type"] == "table":
                lines.extend([value, ""])
            else:
                lines.extend([value, ""])
        return "\n".join(lines).strip() + "\n"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class FeishuDocxConnector:
    def __init__(self, app_id: str | None = None, app_secret: str | None = None, timeout: int = 30):
        self.app_id = app_id or os.getenv("FEISHU_APP_ID", "")
        self.app_secret = app_secret or os.getenv("FEISHU_APP_SECRET", "")
        self.timeout = timeout
        self._token = ""

    def authenticate(self) -> str:
        if not self.app_id or not self.app_secret:
            raise RuntimeError("FEISHU_APP_ID and FEISHU_APP_SECRET are required")
        response = requests.post(
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 0 or not payload.get("tenant_access_token"):
            raise RuntimeError(payload.get("msg") or "Feishu authentication failed")
        self._token = payload["tenant_access_token"]
        return self._token

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if not self._token:
            self.authenticate()
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            response = requests.request(method, f"{FEISHU_API_BASE}{path}", headers=headers, timeout=self.timeout, **kwargs)
            response.raise_for_status()
        except requests.RequestException as exc:
            status = getattr(exc.response, "status_code", "unknown")
            detail = ""
            if exc.response is not None:
                detail = exc.response.text[:300]
            raise RuntimeError(f"Feishu API request failed ({status}) {path}: {detail or exc}") from exc
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError(payload.get("msg") or f"Feishu API failed: {path}")
        return payload

    def fetch_document(self, document_id: str) -> UnifiedDocument:
        document_id = self.resolve_document_id(document_id)
        document = self._request("GET", f"/docx/v1/documents/{document_id}").get("data", {}).get("document", {})
        title = document.get("title") or document_id
        blocks = self.fetch_blocks(document_id)
        return UnifiedDocument(
            id=document_id,
            title=title,
            source="feishu",
            content=self.blocks_to_content(blocks),
            metadata={
                "document_id": document_id,
                "source": "feishu",
                "revision_id": document.get("revision_id"),
                "url": f"https://feishu.cn/docx/{document_id}",
            },
        )

    def resolve_document_id(self, value: str) -> str:
        """Resolve a docx ID, wiki token, or Feishu URL to a docx object token."""
        raw = (value or "").strip()
        if not raw:
            raise ValueError("document_id or Feishu URL is required")

        wiki_match = re.search(r"/wiki/([^/?#]+)", raw)
        if wiki_match:
            wiki_token = wiki_match.group(1)
            node = self._request("GET", "/wiki/v2/spaces/get_node", params={"token": wiki_token}).get("data", {}).get("node", {})
            if node.get("obj_type") != "docx" or not node.get("obj_token"):
                raise ValueError("Feishu Wiki page is not a readable docx document")
            return node["obj_token"]

        docx_match = re.search(r"/docx/([^/?#]+)", raw)
        if docx_match:
            return docx_match.group(1)
        return raw

    def fetch_blocks(self, document_id: str) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            payload = self._request("GET", f"/docx/v1/documents/{document_id}/blocks", params=params)
            data = payload.get("data", {})
            blocks.extend(data.get("items", []))
            if not data.get("has_more"):
                break
            page_token = data.get("page_token", "")
            if not page_token:
                break
        return blocks

    @staticmethod
    def _text(elements: list[dict[str, Any]] | None) -> str:
        return "".join(item.get("text_run", {}).get("content", "") for item in elements or [])

    @classmethod
    def blocks_to_content(cls, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = []
        for block in blocks:
            block_type = block.get("block_type")
            data = block.get("block", {})
            if block_type in {2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}:
                key = {
                    2: "text", 3: "heading1", 4: "heading2", 5: "heading3", 6: "heading4",
                    7: "heading5", 8: "heading6", 9: "bullet", 10: "ordered", 11: "code",
                    12: "quote", 13: "todo", 14: "bitable", 15: "callout", 16: "diagram",
                }.get(block_type, "text")
                value = cls._text(data.get(key, {}).get("elements"))
                if block_type in {3, 4, 5, 6, 7, 8}:
                    content.append({"type": "heading", "level": block_type - 2, "value": value})
                elif block_type == 11:
                    content.append({"type": "code", "language": data.get(key, {}).get("language", ""), "value": value})
                elif block_type == 12:
                    content.append({"type": "quote", "value": value})
                else:
                    content.append({"type": "text", "value": value})
            elif block_type == 31:
                content.append({"type": "image", "value": "[Feishu image block]", "image_token": data.get("image", {}).get("token")})
        return content

    def sync(self, document_id: str, app=None, parse_async: bool = True) -> dict[str, Any]:
        started_at = time.perf_counter()
        unified = self.fetch_document(document_id)
        from services.database_service import get_db_service
        db = get_db_service()
        revision = str(unified.metadata.get('revision_id') or '')
        existing_sync = db.get_sync_record('feishu_docs', unified.id)
        if existing_sync and revision and existing_sync.get('revision') == revision and existing_sync.get('sync_status') == 'success':
            duration_ms = round((time.perf_counter() - started_at) * 1000)
            db.upsert_sync_record('feishu_docs', unified.id, document_id=existing_sync.get('document_id'), revision=revision, sync_status='success', change_type='unchanged', sync_duration_ms=duration_ms)
            return {'document_id': existing_sync.get('document_id'), 'source_document_id': unified.id, 'status': 'skipped', 'reason': 'revision_unchanged', 'sync_duration_ms': duration_ms}
        existing_document = db.find_document_by_source('feishu_docs', unified.id)
        if existing_document:
            db.soft_delete_document(existing_document['id'])
        upload_dir = Path(os.getenv("UPLOAD_FOLDER", Path(__file__).resolve().parents[1] / "uploads"))
        upload_dir.mkdir(parents=True, exist_ok=True)
        filename = f"feishu_{document_id}.md"
        file_path = upload_dir / filename
        file_path.write_text(unified.to_markdown(), encoding="utf-8")
        from services.document_ingest_service import create_document_from_path
        local_document_id = create_document_from_path(str(file_path), filename, app=app, parse_async=parse_async, metadata={
            'source': 'feishu_docs', 'source_id': unified.id, 'tenant_id': 'default', 'owner_id': 'connector',
        })
        duration_ms = round((time.perf_counter() - started_at) * 1000)
        db.upsert_sync_record('feishu_docs', unified.id, document_id=local_document_id, revision=revision, sync_status='success', change_type='updated' if existing_document else 'created', sync_duration_ms=duration_ms)
        return {"document_id": local_document_id, "source_document_id": unified.id, "revision": revision, "status": 'synced', "sync_duration_ms": duration_ms, "unified_document": unified.to_dict()}

    def sync_many(self, document_ids: list[str], app=None, parse_async: bool = True) -> dict[str, Any]:
        """Synchronize independent Docx/Wiki sources without losing per-source revisions."""
        results = []
        failures = []
        for source_id in dict.fromkeys(value.strip() for value in document_ids if value and value.strip()):
            try:
                results.append(self.sync(source_id, app=app, parse_async=parse_async))
            except Exception as exc:
                failures.append({'source_document_id': source_id, 'error': str(exc)})
        return {'connector_id': 'feishu_docs', 'results': results, 'failures': failures, 'count': len(results), 'failed_count': len(failures)}
