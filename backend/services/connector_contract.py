"""Common contract for enterprise knowledge source connectors."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ConnectorSource:
    source_id: str
    title: str
    revision: str | None = None
    checksum: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class EnterpriseConnector(Protocol):
    """All source adapters follow this lifecycle: scan -> fetch -> normalize -> checkpoint/delete."""

    def scan(self, payload: dict[str, Any]) -> list[ConnectorSource]: ...
    def fetch(self, source: ConnectorSource) -> Any: ...
    def normalize(self, source: ConnectorSource, raw: Any) -> dict[str, Any]: ...
    def checkpoint(self, source: ConnectorSource, document_id: str, status: str) -> None: ...
    def delete(self, source_id: str) -> None: ...
