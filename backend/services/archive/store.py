"""
归档存储后端（阶段 E，§2.10）：本地目录（默认）/ 阿里云 OSS（配置 OSS_* 时）。

统一接口：`put(key, data) -> uri`、`get(uri) -> bytes`、`delete(uri) -> bool`、
`exists(uri) -> bool`。URI 形如 `file:///abs/path` 或 `oss://<remote_path>`，
存到 `history_records.archive_uri` 后由 `ArchiveStore.fetch` 回读。
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

LOCAL_SCHEME = "file://"
OSS_SCHEME = "oss://"


class ArchiveStoreError(RuntimeError):
    pass


class ArchiveStore:
    """归档对象存储抽象。"""

    def put(self, key: str, data: bytes) -> str:
        raise NotImplementedError

    def get(self, uri: str) -> bytes:
        raise NotImplementedError

    def delete(self, uri: str) -> bool:
        raise NotImplementedError

    def exists(self, uri: str) -> bool:
        raise NotImplementedError


def _safe_key_parts(key: str) -> list[str]:
    parts = [p for p in key.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ArchiveStoreError(f"非法归档 key: {key!r}")
    return parts


class LocalArchiveStore(ArchiveStore):
    """本地目录归档存储（默认 `backend/archive`）。"""

    def __init__(self, base_dir: str, prefix: str = ""):
        self.base_dir = os.path.abspath(base_dir)
        self.prefix = (prefix or "").strip("/")
        os.makedirs(self.base_dir, exist_ok=True)

    def _resolve(self, key: str) -> str:
        parts = _safe_key_parts(f"{self.prefix}/{key}" if self.prefix else key)
        full = os.path.abspath(os.path.join(self.base_dir, *parts))
        if not (full == self.base_dir or full.startswith(self.base_dir + os.sep)):
            raise ArchiveStoreError(f"归档路径越界: {key!r}")
        return full

    def put(self, key: str, data: bytes) -> str:
        full = self._resolve(key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, full)
        return LOCAL_SCHEME + full.replace("\\", "/")

    def get(self, uri: str) -> bytes:
        full = self._path_from_uri(uri)
        if not os.path.exists(full):
            raise ArchiveStoreError(f"归档对象不存在: {uri}")
        with open(full, "rb") as fh:
            return fh.read()

    def delete(self, uri: str) -> bool:
        try:
            full = self._path_from_uri(uri)
        except ArchiveStoreError:
            return False
        if os.path.exists(full):
            os.remove(full)
            return True
        return False

    def exists(self, uri: str) -> bool:
        try:
            return os.path.exists(self._path_from_uri(uri))
        except ArchiveStoreError:
            return False

    def _path_from_uri(self, uri: str) -> str:
        if not uri or not uri.startswith(LOCAL_SCHEME):
            raise ArchiveStoreError(f"不是本地归档 URI: {uri!r}")
        path = uri[len(LOCAL_SCHEME):]
        full = os.path.abspath(path)
        if not (full == self.base_dir or full.startswith(self.base_dir + os.sep)):
            raise ArchiveStoreError(f"归档 URI 越界: {uri!r}")
        return full


class OSSArchiveStore(ArchiveStore):
    """阿里云 OSS 归档存储（复用 `services.oss_service.OSSService`）。"""

    def __init__(self, oss_service, prefix: str = "archive/"):
        if oss_service is None or not getattr(oss_service, "is_available", False):
            raise ArchiveStoreError("OSS 归档需要可用的 OSSService")
        self.oss = oss_service
        self.prefix = (prefix or "archive/").strip("/") + "/"

    def _remote(self, key: str) -> str:
        parts = _safe_key_parts(key)
        return self.prefix + "/".join(parts)

    def put(self, key: str, data: bytes) -> str:
        remote = self._remote(key)
        result = self.oss.upload_bytes(data, remote, content_type="application/gzip")
        if not result or not result.get("success"):
            raise ArchiveStoreError(f"OSS 上传失败: {result}")
        return OSS_SCHEME + remote

    def get(self, uri: str) -> bytes:
        if not uri.startswith(OSS_SCHEME):
            raise ArchiveStoreError(f"不是 OSS 归档 URI: {uri!r}")
        remote = uri[len(OSS_SCHEME):]
        try:
            result = self.oss._bucket.get_object(remote)
            return result.read()
        except Exception as exc:
            raise ArchiveStoreError(f"OSS 回读失败: {exc}") from exc

    def delete(self, uri: str) -> bool:
        if not uri.startswith(OSS_SCHEME):
            return False
        try:
            return bool(self.oss.delete_file(uri[len(OSS_SCHEME):]))
        except Exception:
            return False

    def exists(self, uri: str) -> bool:
        if not uri.startswith(OSS_SCHEME):
            return False
        try:
            return bool(self.oss.file_exists(uri[len(OSS_SCHEME):]))
        except Exception:
            return False


def build_archive_store(settings) -> ArchiveStore:
    """按配置选择存储：ARCHIVE_STORE=local → 本地；auto 时优先 OSS(可用) 否则本地。"""
    backend = (getattr(settings, "store_backend", "auto") or "auto").lower()
    if backend in ("auto", "oss"):
        try:
            from services.oss_service import get_oss_service

            oss = get_oss_service()
            if oss is not None and getattr(oss, "is_available", False):
                return OSSArchiveStore(oss, prefix=settings.oss_prefix)
        except Exception as exc:
            logger.warning("初始化 OSS 归档存储失败，回退本地目录: %s", exc)
    return LocalArchiveStore(settings.archive_dir)


def copy_outputs_to_archive(src_dir: str, dst_dir: str) -> int:
    """把 outputs/ 下文件复制到归档目录（本地归档时用；返回复制的文件数）。"""
    if not src_dir or not os.path.isdir(src_dir) or not dst_dir:
        return 0
    count = 0
    for root, _dirs, files in os.walk(src_dir):
        rel = os.path.relpath(root, src_dir)
        target_root = os.path.join(dst_dir, rel) if rel != "." else dst_dir
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            shutil.copy2(os.path.join(root, name), os.path.join(target_root, name))
            count += 1
    return count