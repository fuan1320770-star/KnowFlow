"""Optional Docling adapter for the enterprise document ingestion pipeline."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)


class DoclingParserService:
    """Convert supported office documents to Markdown through Docling.

    The dependency is deliberately imported lazily. This keeps local development
    and the legacy MinerU fallback usable when the optional OCR/model runtime is
    not installed yet.
    """

    SUPPORTED_EXTENSIONS = {"pdf", "docx", "pptx"}

    def __init__(self, enabled: bool = False, max_pages: int = 100, max_file_size: int = 50 * 1024 * 1024):
        self.enabled = enabled
        self.max_pages = max_pages
        self.max_file_size = max_file_size

    @property
    def available(self) -> bool:
        if not self.enabled:
            return False
        try:
            import docling.document_converter  # noqa: F401
            return True
        except ImportError:
            return False

    def parse(self, file_path: str, filename: str) -> Dict[str, Any]:
        extension = Path(filename).suffix.lower().lstrip(".")
        if extension not in self.SUPPORTED_EXTENSIONS:
            return {"success": False, "error": f"Docling does not support .{extension}"}
        if not self.available:
            return {"success": False, "error": "Docling is disabled or not installed"}

        try:
            from docling.document_converter import DocumentConverter

            result = DocumentConverter().convert(
                file_path,
                max_num_pages=self.max_pages,
                max_file_size=self.max_file_size,
            )
            markdown = result.document.export_to_markdown()
            if not markdown or not markdown.strip():
                return {"success": False, "error": "Docling returned empty Markdown"}
            from services.unified_document_service import DoclingNormalizer
            unified_document = DoclingNormalizer().normalize_docling_document(
                result.document,
                markdown,
                filename,
                metadata={"parser": "docling", "source_format": extension},
            )
            picture_semantics = self._picture_semantics(result.document, extension)
            return {
                "success": True,
                "markdown": markdown,
                "images": [],
                "unified_document": unified_document,
                "picture_semantics": picture_semantics,
                "parser_metadata": {
                    "parser": "docling",
                    "source_format": extension,
                    "page_limit": self.max_pages,
                },
            }
        except Exception as exc:
            logger.warning("Docling conversion failed for %s: %s", filename, exc)
            return {"success": False, "error": f"Docling parse failed: {exc}"}

    @staticmethod
    def _picture_semantics(document: Any, extension: str) -> list[Dict[str, Any]]:
        """Expose optional Docling classifications without requiring the classifier."""
        semantics = []
        if not hasattr(document, "iterate_items"):
            return semantics
        for item, _depth in document.iterate_items():
            label = str(getattr(getattr(item, "label", None), "value", "")).lower()
            if label not in {"picture", "chart"}:
                continue
            page_num = None
            for provenance in getattr(item, "prov", []) or []:
                page_num = getattr(provenance, "page_no", None)
                if page_num is not None:
                    break
            classification = DoclingNormalizer._docling_picture_classification(item)
            captions = " ".join(str(value) for value in getattr(item, "captions", []) if value)
            semantics.append({"slide_num": int(page_num) if extension == "pptx" and page_num else None, "page_num": int(page_num) if extension != "pptx" and page_num else None, "classification": classification, "caption": captions})
        return semantics
