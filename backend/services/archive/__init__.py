"""会话归档模块（阶段 E，§2.10）：热/温/冷分层、按需回读、过期清理。"""
from .config import ArchiveSettings, resolve_archive_dir
from .service import (
    ArchiveService,
    COLD,
    HOT,
    WARM,
    get_archive_service,
    set_archive_service,
)
from .store import (
    ArchiveStore,
    ArchiveStoreError,
    LocalArchiveStore,
    OSSArchiveStore,
    build_archive_store,
)

__all__ = [
    "ArchiveService",
    "ArchiveSettings",
    "ArchiveStore",
    "ArchiveStoreError",
    "COLD",
    "HOT",
    "WARM",
    "LocalArchiveStore",
    "OSSArchiveStore",
    "build_archive_store",
    "get_archive_service",
    "resolve_archive_dir",
    "set_archive_service",
]
