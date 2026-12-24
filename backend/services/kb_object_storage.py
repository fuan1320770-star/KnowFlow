"""知识库对象存储：上传/连接器文件先落到对象存储，再由知识库取回解析。

- 默认本地目录后端（`backend/data/kb_objects`，环境变量 `KB_OBJECT_STORAGE_DIR` 覆盖），
  URI 形如 `file:///abs/path`；
- 配置 OSS（OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET / OSS_BUCKET_NAME）且
  `KB_STORAGE_BACKEND` 为 auto/oss 时使用阿里云 OSS，URI 形如 `oss://kb/...`；
- 对象 key 按租户/归属人/文档 ID 分层：`{prefix}/{tenant_id}/{owner_id}/{doc_id}/{filename}`，
  每个对象旁边可写 `.meta.json` 记录 ACL 元数据（租户、归属人、可见性、授权用户/角色/用户组）。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

LOCAL_SCHEME = "file://"
OSS_SCHEME = "oss://"


class KBObjectStoreError(RuntimeError):
    pass


def _safe_segment(value: str, fallback: str = "unknown") -> str:
    raw = re.sub(r"[^\w.\-]+", "_", str(value or "").strip(), flags=re.UNICODE)
    raw = raw.strip("._-")
    if raw in ("", ".", ".."):
        return fallback
    return raw[:120]


def _safe_key_parts(key: str) -> list[str]:
    parts = [p for p in key.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." or "\x00" in p for p in parts):
        raise KBObjectStoreError(f"非法对象 key: {key!r}")
    return parts


def build_kb_object_key(tenant_id: str, owner_id: str, document_id: str, filename: str, prefix: str = "") -> str:
    """生成租户隔离的对象 key。"""
    safe_name = _safe_segment(Path(filename).name, "document")
    segments = [
        _safe_segment(tenant_id, "default"),
        _safe_segment(owner_id, "anonymous"),
        _safe_segment(document_id, "doc"),
        safe_name,
    ]
    base = "/".join(_safe_key_parts(prefix)) if prefix else ""
    return f"{base}/{'/'.join(segments)}" if base else "/".join(segments)


def guess_content_type(filename: str) -> str:
    return mimetypes.guess_type(filename or "")[0] or "application/octet-stream"


class KBObjectStore:
    """对象存储抽象。put 返回可持久化的 URI。"""

    name = "base"

    def put(self, key: str, data: bytes, content_type: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> str:
        raise NotImplementedError

    def get(self, uri: str) -> bytes:
        raise NotImplementedError

    def delete(self, uri: str) -> bool:
        raise NotImplementedError

    def exists(self, uri: str) -> bool:
        raise NotImplementedError

    def get_metadata(self, uri: str) -> Dict[str, Any]:
        return {}


class LocalKBObjectStore(KBObjectStore):
    """本地目录对象存储（开发/测试默认后端）。"""

    name = "local"

    def __init__(self, base_dir: str, prefix: str = ""):
        self.base_dir = os.path.abspath(base_dir)
        self.prefix = (prefix or "").strip("/")
        os.makedirs(self.base_dir, exist_ok=True)

    def _resolve(self, key: str) -> str:
        parts = _safe_key_parts(f"{self.prefix}/{key}" if self.prefix else key)
        full = os.path.abspath(os.path.join(self.base_dir, *parts))
        if not (full == self.base_dir or full.startswith(self.base_dir + os.sep)):
            raise KBObjectStoreError(f"对象路径越界: {key!r}")
        return full

    def put(self, key: str, data: bytes, content_type: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> str:
        full = self._resolve(key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, full)
        if metadata:
            with open(full + ".meta.json", "w", encoding="utf-8") as fh:
                json.dump({"content_type": content_type, "metadata": metadata}, fh, ensure_ascii=False)
        return LOCAL_SCHEME + full.replace("\\", "/")

    def _path_from_uri(self, uri: str) -> str:
        if not uri or not uri.startswith(LOCAL_SCHEME):
            raise KBObjectStoreError(f"不是本地对象 URI: {uri!r}")
        full = os.path.abspath(uri[len(LOCAL_SCHEME):])
        if not (full == self.base_dir or full.startswith(self.base_dir + os.sep)):
            raise KBObjectStoreError(f"对象 URI 越界: {uri!r}")
        return full

    def get(self, uri: str) -> bytes:
        full = self._path_from_uri(uri)
        if not os.path.exists(full):
            raise KBObjectStoreError(f"对象不存在: {uri}")
        with open(full, "rb") as fh:
            return fh.read()

    def delete(self, uri: str) -> bool:
        try:
            full = self._path_from_uri(uri)
        except KBObjectStoreError:
            return False
        removed = False
        for path in (full, full + ".meta.json"):
            if os.path.exists(path):
                os.remove(path)
                removed = True
        return removed

    def exists(self, uri: str) -> bool:
        try:
            return os.path.exists(self._path_from_uri(uri))
        except KBObjectStoreError:
            return False

    def get_metadata(self, uri: str) -> Dict[str, Any]:
        try:
            full = self._path_from_uri(uri)
            meta_path = full + ".meta.json"
            if os.path.exists(meta_path):
                with open(meta_path, encoding="utf-8") as fh:
                    return (json.load(fh) or {}).get("metadata") or {}
        except (KBObjectStoreError, OSError, ValueError):
            pass
        return {}


class OSSKBObjectStore(KBObjectStore):
    """阿里云 OSS 对象存储（复用 services.oss_service.OSSService）。"""

    name = "oss"

    def __init__(self, oss_service, prefix: str = "kb"):
        if oss_service is None or not getattr(oss_service, "is_available", False):
            raise KBObjectStoreError("OSS 对象存储需要可用的 OSSService")
        self.oss = oss_service
        self.prefix = (prefix or "kb").strip("/")

    def _remote(self, key: str) -> str:
        parts = _safe_key_parts(key)
        return f"{self.prefix}/{'/'.join(parts)}"

    def put(self, key: str, data: bytes, content_type: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> str:
        remote = self._remote(key)
        headers = {"Content-Type": content_type or "application/octet-stream"}
        if metadata:
            headers["x-oss-meta-acl"] = json.dumps(metadata, ensure_ascii=False)
        try:
            result = self.oss._bucket.put_object(remote, data, headers=headers)
        except Exception as exc:
            raise KBObjectStoreError(f"OSS 上传失败: {exc}") from exc
        if getattr(result, "status", None) != 200:
            raise KBObjectStoreError(f"OSS 上传失败: status={getattr(result, 'status', None)}")
        return OSS_SCHEME + remote

    def get(self, uri: str) -> bytes:
        if not uri or not uri.startswith(OSS_SCHEME):
            raise KBObjectStoreError(f"不是 OSS 对象 URI: {uri!r}")
        remote = uri[len(OSS_SCHEME):]
        try:
            return self.oss._bucket.get_object(remote).read()
        except Exception as exc:
            raise KBObjectStoreError(f"OSS 回读失败: {exc}") from exc

    def delete(self, uri: str) -> bool:
        if not uri or not uri.startswith(OSS_SCHEME):
            return False
        try:
            return bool(self.oss.delete_file(uri[len(OSS_SCHEME):]))
        except Exception:
            return False

    def exists(self, uri: str) -> bool:
        if not uri or not uri.startswith(OSS_SCHEME):
            return False
        try:
            return bool(self.oss.file_exists(uri[len(OSS_SCHEME):]))
        except Exception:
            return False


_store: Optional[KBObjectStore] = None


def build_kb_object_store() -> KBObjectStore:
    backend = (os.getenv("KB_STORAGE_BACKEND", "auto") or "auto").strip().lower()
    prefix = os.getenv("KB_OBJECT_STORAGE_PREFIX", "kb").strip()
    if backend in ("auto", "oss"):
        try:
            from services.oss_service import get_oss_service

            oss = get_oss_service()
            if oss is not None and getattr(oss, "is_available", False):
                return OSSKBObjectStore(oss, prefix=os.getenv("KB_OSS_PREFIX", "kb"))
        except Exception as exc:
            logger.warning("初始化 OSS 知识库对象存储失败，回退本地：%s", exc)
    base_dir = os.getenv("KB_OBJECT_STORAGE_DIR") or str(Path(__file__).resolve().parents[1] / "data" / "kb_objects")
    return LocalKBObjectStore(base_dir, prefix=prefix if prefix and prefix != "kb" else "")


def get_kb_object_store() -> KBObjectStore:
    global _store
    if _store is None:
        _store = build_kb_object_store()
    return _store


def reset_kb_object_store() -> None:
    """测试用：清空单例，下次按当前环境变量重新构建。"""
    global _store
    _store = None


def delete_object_best_effort(uri: Optional[str]) -> bool:
    if not uri:
        return False
    try:
        return get_kb_object_store().delete(uri)
    except Exception as exc:
        logger.warning("删除知识库对象失败: %s, %s", uri, exc)
        return False
