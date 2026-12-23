"""
Redis 客户端工厂（同步 redis-py）。

配置：
  REDIS_URL=redis://[:password@]host:port/db    默认 redis://127.0.0.1:6379/0

说明：
- 高并发模式（QUEUE_BACKEND=redis）下 Redis 是队列/事件流/限流/选主的支撑，不做静默降级；
- 测试可传入 fakeredis 实例（`redis_client=` 参数），不必起真实服务。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Optional

logger = logging.getLogger(__name__)

_clients: dict[str, "object"] = {}
_lock = threading.Lock()

_ENV_REDIS_URL = "REDIS_URL"
_DEFAULT_URL = "redis://127.0.0.1:6379/0"


def redis_url() -> str:
    return os.getenv(_ENV_REDIS_URL, _DEFAULT_URL).strip() or _DEFAULT_URL


def create_redis(url: Optional[str] = None):
    """创建一条新的 redis 客户端（decode_responses=True，字符串直接可读）。"""
    try:
        import redis
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Redis 模式需要 redis 包：pip install redis") from exc
    url = url or redis_url()
    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=float(os.getenv("REDIS_SOCKET_TIMEOUT", "15")),
        socket_connect_timeout=float(os.getenv("REDIS_CONNECT_TIMEOUT", "5")),
        health_check_interval=30,
    )


def get_redis():
    """按 URL 缓存单例客户端（线程安全；redis-py 客户端本身线程安全）。"""
    url = redis_url()
    with _lock:
        client = _clients.get(url)
        if client is None:
            client = create_redis(url)
            _clients[url] = client
            logger.info("Redis 客户端已创建: %s", _redact(url))
        return client


def set_redis(client, url: Optional[str] = None) -> None:
    """测试/嵌入场景：注入自定义客户端（如 fakeredis）。"""
    url = url or redis_url()
    with _lock:
        _clients[url] = client


def reset_clients() -> None:
    with _lock:
        _clients.clear()


def ping(client=None) -> bool:
    try:
        (client or get_redis()).ping()
        return True
    except Exception as exc:
        logger.warning("Redis 健康检查失败: %s", exc)
        return False


def _redact(url: str) -> str:
    """日志里隐藏 Redis 密码。"""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest:
        creds, host = rest.split("@", 1)
        if ":" in creds:
            user, _ = creds.split(":", 1)
            return f"{scheme}://{user}:***@{host}"
    return url