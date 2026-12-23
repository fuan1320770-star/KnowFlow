"""Canonical document schema and structure-aware chunking for knowledge ingestion."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


class DoclingNormalizer:
    """Normalize Docling Markdown into a stable, source-independent block schema."""

    def normalize(self, markdown: str, filename: str, document_id: str = "", metadata: Optional[Dict[str, Any]] = None, acl: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        lines, blocks, paragraph = markdown.splitlines(), [], []
        offset, current_page, current_slide = 0, None, None
        paragraph_page, paragraph_slide = None, None

        def flush_paragraph() -> None:
            nonlocal paragraph
            text = "\n".join(paragraph).strip()
            if text:
                block_type = "list" if all(re.match(r"^[-*+]\s+|^\d+[.)]\s+", item) for item in paragraph) else "paragraph"
                blocks.append({"type": block_type, "text": text, "page": paragraph_page, "slide": paragraph_slide, "start_pos": offset - len(text)})
            paragraph = []

        index = 0
        while index < len(lines):
            line = lines[index]
            page_marker = re.search(r"(?:<!--\s*)?page\s*(\d+)(?:\s*-->)?", line, re.IGNORECASE)
            if page_marker:
                current_page = int(page_marker.group(1))
                offset += len(line) + 1
                index += 1
                continue
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
            if heading:
                flush_paragraph()
                slide_marker = re.match(r"^slide\s+(\d+)\b", heading.group(2), re.IGNORECASE)
                if slide_marker:
                    current_slide = int(slide_marker.group(1))
                blocks.append({"type": "heading", "level": len(heading.group(1)), "text": heading.group(2), "page": current_page, "slide": current_slide, "start_pos": offset})
            elif self._is_table_start(lines, index):
                flush_paragraph()
                table_lines = [lines[index]]
                index += 1
                table_lines.append(lines[index])
                while index + 1 < len(lines) and "|" in lines[index + 1]:
                    index += 1
                    table_lines.append(lines[index])
                rows = [self._table_cells(item) for item in table_lines]
                blocks.append({"type": "table", "headers": rows[0], "rows": rows[2:], "text": "\n".join(table_lines), "page": current_page, "slide": current_slide, "start_pos": offset})
            elif line.strip():
                if not paragraph:
                    paragraph_page, paragraph_slide = current_page, current_slide
                paragraph.append(line)
            else:
                flush_paragraph()
            offset += len(line) + 1
            index += 1
        flush_paragraph()
        return {"document_id": document_id, "title": Path(filename).stem, "blocks": blocks, "metadata": {"file_name": filename, **(metadata or {})}, "acl": acl or {}}

    def normalize_docling_document(self, document: Any, markdown: str, filename: str, document_id: str = "", metadata: Optional[Dict[str, Any]] = None, acl: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Use Docling item types directly; fall back to its Markdown export when needed."""
        if not hasattr(document, "iterate_items"):
            return self.normalize(markdown, filename, document_id, metadata, acl)
        blocks: List[Dict[str, Any]] = []
        position = 0
        source_format = str((metadata or {}).get("source_format", "")).lower()
        try:
            items = document.iterate_items()
            for item, _depth in items:
                item_type = type(item).__name__
                label = str(getattr(getattr(item, "label", None), "value", getattr(item, "label", ""))).lower()
                if label in {"page_header", "page_footer", "footnote"}:
                    continue
                page = self._provenance_page(getattr(item, "prov", []))
                block: Dict[str, Any] | None = None
                if item_type == "SectionHeaderItem" or label in {"section_header", "title"}:
                    block = {"type": "heading", "level": max(1, int(getattr(item, "level", 1) or 1)), "text": str(getattr(item, "text", "")).strip()}
                elif item_type == "TableItem" or label == "table":
                    headers, rows = self._docling_table(item)
                    block = {"type": "table", "headers": headers, "rows": rows, "text": ""}
                elif "picture" in item_type.lower() or label in {"picture", "image"}:
                    captions = " ".join(str(value) for value in getattr(item, "captions", []) if value)
                    classification = self._docling_picture_classification(item)
                    if classification in {"logo", "icon", "page_thumbnail"}:
                        continue
                    block = {"type": "picture", "text": captions or "[image]", "caption": captions, "classification": classification}
                elif getattr(item, "text", None):
                    block = {"type": "list" if "list" in label else "paragraph", "text": str(item.text).strip()}
                if block and (block.get("text") or block.get("headers")):
                    block.update({"slide": page, "start_pos": position} if source_format == "pptx" else {"page": page, "start_pos": position})
                    blocks.append(block)
                    position += len(str(block.get("text") or " ".join(block.get("headers", [])))) + 1
        except Exception:
            return self.normalize(markdown, filename, document_id, metadata, acl)
        if not blocks:
            return self.normalize(markdown, filename, document_id, metadata, acl)
        return {"document_id": document_id, "title": Path(filename).stem, "blocks": blocks, "metadata": {"file_name": filename, **(metadata or {})}, "acl": acl or {}}

    @staticmethod
    def _provenance_page(provenance: Any) -> Optional[int]:
        for item in provenance or []:
            page = getattr(item, "page_no", None)
            if page is not None:
                return int(page)
            if isinstance(item, dict) and item.get("page_no") is not None:
                return int(item["page_no"])
        return None

    @staticmethod
    def _docling_picture_classification(item: Any) -> str:
        """Read Docling's optional picture-classifier annotation when available."""
        for annotation in getattr(item, "annotations", []) or []:
            if getattr(annotation, "kind", "") != "classification":
                continue
            classes = getattr(annotation, "predicted_classes", []) or []
            if classes:
                best = max(classes, key=lambda value: float(getattr(value, "confidence", 0.0)))
                return str(getattr(best, "class_name", "")).lower()
        return ""

    @staticmethod
    def _docling_table(item: Any) -> tuple[List[str], List[List[str]]]:
        grid = getattr(getattr(item, "data", None), "grid", None)
        if grid is None and isinstance(getattr(item, "data", None), dict):
            grid = item.data.get("grid")
        values = [[str(getattr(cell, "text", cell.get("text", "") if isinstance(cell, dict) else "")).strip() for cell in row] for row in (grid or [])]
        return (values[0] if values else [], values[1:] if len(values) > 1 else [])

    @staticmethod
    def _is_table_start(lines: List[str], index: int) -> bool:
        return index + 1 < len(lines) and "|" in lines[index] and re.match(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?$", lines[index + 1].strip()) is not None

    @staticmethod
    def _table_cells(line: str) -> List[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]


class StructureAwareChunker:
    """Chunk normalized blocks while retaining title path, tables, and provenance."""

    def __init__(self, max_tokens: int = 450, overlap_tokens: int = 50):
        self.max_tokens = max(1, max_tokens)
        self.overlap_tokens = max(0, min(overlap_tokens, self.max_tokens // 2))

    def chunk(self, document: Dict[str, Any]) -> List[Dict[str, Any]]:
        heading_stack: List[str] = []
        sections: Dict[str, List[Dict[str, Any]]] = {}
        section_paths: Dict[str, List[str]] = {}
        children: List[Dict[str, Any]] = []
        buffer: List[Dict[str, Any]] = []

        def current_parent_id() -> str:
            path = " > ".join(heading_stack) or "root"
            return "parent_" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]

        def flush_buffer() -> None:
            nonlocal buffer
            if not buffer:
                return
            for group in self._split_blocks(buffer):
                content = self._render_blocks(group)
                if content:
                    path = list(heading_stack)
                    children.append({"chunk_type": "section", "title": path[-1] if path else document.get("title", ""), "content": content, "search_text": self._search_text(path, content), "parent_id": current_parent_id(), "heading_path": path, "token_count": self._estimate_tokens(content), "start_pos": group[0].get("start_pos", 0), "end_pos": group[-1].get("start_pos", 0) + len(group[-1].get("text", "")), "page_num": self._page_number(group), "slide_num": self._slide_number(group)})
            buffer = []

        for block in document.get("blocks", []):
            block_type = block.get("type")
            if block_type == "heading":
                flush_buffer()
                level = max(1, int(block.get("level", 1)))
                heading_stack[:] = heading_stack[: level - 1]
                heading_stack.append(str(block.get("text", "")).strip())
            elif block_type == "table":
                flush_buffer()
                content, path = self._render_table(block), list(heading_stack)
                children.append({"chunk_type": "table", "title": path[-1] if path else document.get("title", ""), "content": content, "search_text": self._search_text(path, content), "parent_id": current_parent_id(), "heading_path": path, "token_count": self._estimate_tokens(content), "start_pos": block.get("start_pos", 0), "end_pos": block.get("start_pos", 0) + len(content), "page_num": block.get("page"), "slide_num": block.get("slide")})
                sections.setdefault(current_parent_id(), []).append(block)
                section_paths.setdefault(current_parent_id(), list(heading_stack))
            elif block_type in {"paragraph", "list", "picture"} and str(block.get("text", "")).strip():
                buffer.append(block)
                sections.setdefault(current_parent_id(), []).append(block)
                section_paths.setdefault(current_parent_id(), list(heading_stack))
        flush_buffer()

        parents = []
        for section_id, blocks in sections.items():
            content = self._render_blocks(blocks)
            if content:
                path = section_paths.get(section_id, [])
                parents.append({"chunk_type": "parent", "title": path[-1] if path else document.get("title", ""), "content": content, "search_text": self._search_text(path, content), "parent_id": section_id, "heading_path": path, "token_count": self._estimate_tokens(content), "start_pos": blocks[0].get("start_pos", 0), "end_pos": blocks[-1].get("start_pos", 0) + len(blocks[-1].get("text", "")), "page_num": self._page_number(blocks), "slide_num": self._slide_number(blocks)})
        return parents + children

    def _split_blocks(self, blocks: List[Dict[str, Any]]) -> Iterable[List[Dict[str, Any]]]:
        current, current_tokens = [], 0
        for block in blocks:
            tokens = self._estimate_tokens(self._render_block(block))
            if current and current_tokens + tokens > self.max_tokens:
                yield current
                current = self._tail_with_overlap(current)
                current_tokens = sum(self._estimate_tokens(self._render_block(item)) for item in current)
            current.append(block)
            current_tokens += tokens
        if current:
            yield current

    def _tail_with_overlap(self, blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        selected, tokens = [], 0
        for block in reversed(blocks):
            block_tokens = self._estimate_tokens(self._render_block(block))
            if selected and tokens + block_tokens > self.overlap_tokens:
                break
            selected.insert(0, block)
            tokens += block_tokens
        return selected

    def _render_blocks(self, blocks: List[Dict[str, Any]]) -> str:
        return "\n\n".join(filter(None, (self._render_block(block) for block in blocks))).strip()

    def _render_block(self, block: Dict[str, Any]) -> str:
        return self._render_table(block) if block.get("type") == "table" else str(block.get("text", "")).strip()

    @staticmethod
    def _render_table(block: Dict[str, Any]) -> str:
        headers = [str(value) for value in block.get("headers", [])]
        rows = [[str(value) for value in row] for row in block.get("rows", [])]
        if not headers:
            return str(block.get("text", "")).strip()
        lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
        lines.extend("| " + " | ".join(row + [""] * (len(headers) - len(row))) + " |" for row in rows)
        return "\n".join(lines)

    @staticmethod
    def _search_text(path: List[str], content: str) -> str:
        return " > ".join(path + [content]).strip()

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        return max(1, len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9_]+", text)))

    @staticmethod
    def _page_number(blocks: List[Dict[str, Any]]) -> Optional[int]:
        return next((block.get("page") for block in blocks if block.get("page") is not None), None)

    @staticmethod
    def _slide_number(blocks: List[Dict[str, Any]]) -> Optional[int]:
        return next((block.get("slide") for block in blocks if block.get("slide") is not None), None)
