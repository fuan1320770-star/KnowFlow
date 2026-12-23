"""
Redis 任务队列与事件流（Streams + 消费组）。

对应 docs/plans/2026-12-23-mysql-redis-concurrency.md §2.2 / §2.7：

- 队列：`vb:queue:{high|normal|low}`（Stream），消费组 `vb-workers`；
  入队前必须先把任务行写入 MySQL（status=queued），消息体只携带 task_id。
- 认领：`XREADGROUP ... >`（新消息）+ `XAUTOCLAIM`（崩溃恢复，idle > 2 倍租约）。
- 取消：`vb:cancel:<task_id>`（TTL 24h）。
- SSE 事件流：`vb:stream:<task_id>`，事件 `{id, ts, event, data}`；终态事件后设 TTL。
- 心跳：`vb:worker:<worker_id>`（TTL 60s）。
- 交互式 resume 指令：`vb:resume:<worker_id>`（Stream，Worker 监听）。
- Cron 选主：`vb:cron:leader` 租约。
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from services.redis_client import get_redis

logger = logging.getLogger(__name__)

PREFIX = "vb"
CONSUMER_GROUP = "vb-workers"
PRIORITY_ORDER = ("high", "normal", "low")

TERMINAL_EVENTS = ("complete", "cancelled")
NON_RECOVERABLE_ERROR_EVENT = "error"


def queue_key(priority: str = "normal") -> str:
    return f"{PREFIX}:queue:{priority}"


QUEUE_KEYS = tuple(queue_key(p) for p in PRIORITY_ORDER)


def stream_key(task_id: str) -> str:
    return f"{PREFIX}:stream:{task_id}"


def cancel_key(task_id: str) -> str:
    return f"{PREFIX}:cancel:{task_id}"


def task_lock_key(task_id: str) -> str:
    return f"{PREFIX}:task:{task_id}:lock"


def worker_key(worker_id: str) -> str:
    return f"{PREFIX}:worker:{worker_id}"


def resume_key(worker_id: str) -> str:
    return f"{PREFIX}:resume:{worker_id}"


def priority_name(priority: int) -> str:
    """TaskPriority: LOW=0, NORMAL=5, HIGH=10。"""
    try:
        value = int(priority)
    except (TypeError, ValueError):
        return "normal"
    if value >= 10:
        return "high"
    if value >= 5:
        return "normal"
    return "low"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass
class QueueMessage:
    """一条被认领的队列消息。"""
    stream: str
    message_id: str
    task_id: str
    fields: Dict[str, Any] = field(default_factory=dict)


class RedisTaskQueue:
    """Redis Streams 任务队列（生产者 + 消费者两侧共用）。"""

    def __init__(
        self,
        client=None,
        group: str = CONSUMER_GROUP,
        maxlen: int = 20000,
        stream_ttl: int = None,
        max_delivery: int = 5,
    ):
        self._client = client
        self.group = group
        self.maxlen = maxlen
        self.stream_ttl = stream_ttl if stream_ttl is not None else _env_int("SSE_STREAM_TTL_SECONDS", 1800)
        self.max_delivery = max_delivery

    @property
    def client(self):
        if self._client is None:
            self._client = get_redis()
        return self._client

    # ── 生产者 ──

    def enqueue(self, task_id: str, priority: int = 5, **extra) -> str:
        """把 task_id 写入对应优先级流；返回消息 ID。"""
        pname = priority_name(priority)
        payload = {"task_id": task_id, **{k: str(v) for k, v in extra.items() if v is not None}}
        return self.client.xadd(
            queue_key(pname),
            payload,
            maxlen=self.maxlen,
            approximate=True,
        )

    def request_cancel(self, task_id: str, ttl: int = 24 * 3600) -> None:
        self.client.set(cancel_key(task_id), "1", ex=ttl)

    def is_cancel_requested(self, task_id: str) -> bool:
        try:
            return bool(self.client.exists(cancel_key(task_id)))
        except Exception:
            return False

    def clear_cancel(self, task_id: str) -> None:
        try:
            self.client.delete(cancel_key(task_id))
        except Exception:
            pass

    def try_task_lock(self, task_id: str, ttl: int = 3600) -> bool:
        """双重去重：同一 task_id 同时只允许一条队列消息在飞。"""
        return bool(self.client.set(task_lock_key(task_id), "1", nx=True, ex=ttl))

    def release_task_lock(self, task_id: str) -> None:
        try:
            self.client.delete(task_lock_key(task_id))
        except Exception:
            pass

    # ── 消费组 ──

    def ensure_group(self, streams: Sequence[str] = QUEUE_KEYS, start_id: str = "0") -> None:
        for stream in streams:
            try:
                self.client.xgroup_create(stream, self.group, id=start_id, mkstream=True)
            except Exception as exc:
                if "BUSYGROUP" not in str(exc):
                    raise

    def claim(
        self,
        consumer: str,
        count: int = 1,
        block_ms: int = 1000,
        streams: Sequence[str] = QUEUE_KEYS,
    ) -> List[QueueMessage]:
        """
        按优先级依次 XREADGROUP：高优先级有消息就不看低优先级。
        """
        for stream in streams:
            try:
                resp = self.client.xreadgroup(
                    self.group, consumer, {stream: ">"}, count=count, block=block_ms
                )
            except Exception as exc:
                if "NOGROUP" in str(exc):
                    self.ensure_group(streams)
                    continue
                raise
            messages = self._parse_read_result(resp)
            if messages:
                return messages
        return []

    def autoclaim(
        self,
        consumer: str,
        min_idle_ms: int,
        count: int = 10,
        streams: Sequence[str] = QUEUE_KEYS,
    ) -> List[QueueMessage]:
        """接管 pending 超时的消息（崩溃 Worker 的遗留）。"""
        claimed: List[QueueMessage] = []
        for stream in streams:
            try:
                resp = self.client.xautoclaim(
                    stream, self.group, consumer, min_idle_time=min_idle_ms, start_id="0-0", count=count
                )
            except Exception as exc:
                if "NOGROUP" in str(exc):
                    self.ensure_group(streams)
                    continue
                if "unknown command" in str(exc).lower():
                    logger.warning("Redis 服务器不支持 XAUTOCLAIM，跳过恢复扫描")
                    return claimed
                raise
            # redis-py 返回 (next_start_id, messages[, deleted_ids])
            messages = resp[1] if isinstance(resp, (list, tuple)) and len(resp) >= 2 else []
            for message_id, fields in messages or []:
                if not fields:
                    continue
                claimed.append(_message_from_fields(stream, message_id, fields))
        return claimed

    def ack(self, stream: str, message_id: str) -> None:
        try:
            self.client.xack(stream, self.group, message_id)
        except Exception as exc:
            logger.debug("XACK 失败 %s/%s: %s", stream, message_id, exc)

    def pending_count(self) -> int:
        total = 0
        for stream in QUEUE_KEYS:
            try:
                info = self.client.xpending(stream, self.group)
                total += int(info.get("pending", 0) if isinstance(info, dict) else info[0])
            except Exception:
                continue
        return total

    def depth(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for pname in PRIORITY_ORDER:
            try:
                out[pname] = int(self.client.xlen(queue_key(pname)))
            except Exception:
                out[pname] = 0
        return out

    def consumer_count(self) -> int:
        total = 0
        for stream in QUEUE_KEYS:
            try:
                consumers = self.client.xinfo_consumers(stream, self.group)
                total += len(consumers or [])
            except Exception:
                continue
        return total

    # ── 心跳 ──

    def heartbeat(self, worker_id: str, ttl: int = 60, info: Optional[dict] = None) -> None:
        payload = json.dumps({"ts": time.time(), **(info or {})}, ensure_ascii=False)
        self.client.set(worker_key(worker_id), payload, ex=ttl)

    def clear_heartbeat(self, worker_id: str) -> None:
        try:
            self.client.delete(worker_key(worker_id))
        except Exception:
            pass

    def list_workers(self) -> List[dict]:
        workers: List[dict] = []
        try:
            keys = list(self.client.scan_iter(match=f"{PREFIX}:worker:*"))
        except Exception:
            return workers
        for key in keys:
            try:
                raw = self.client.get(key)
                info = json.loads(raw) if raw else {}
            except Exception:
                info = {}
            info["worker_id"] = key.split(f"{PREFIX}:worker:", 1)[-1]
            workers.append(info)
        return sorted(workers, key=lambda w: w.get("worker_id", ""))

    # ── resume 指令 ──

    def publish_resume(self, worker_id: str, payload: Dict[str, Any], ttl: int = 1800) -> str:
        key = resume_key(worker_id)
        message_id = self.client.xadd(key, {"payload": json.dumps(payload, ensure_ascii=False)}, maxlen=100, approximate=True)
        try:
            self.client.expire(key, ttl)
        except Exception:
            pass
        return message_id

    def read_resume(self, worker_id: str, last_id: str = "$", block_ms: int = 1000) -> List[Dict[str, Any]]:
        key = resume_key(worker_id)
        try:
            resp = self.client.xread({key: last_id}, count=10, block=block_ms)
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for _stream, messages in resp or []:
            for _message_id, fields in messages:
                try:
                    out.append(json.loads(fields.get("payload", "{}")))
                except (TypeError, ValueError):
                    continue
        return out

    @staticmethod
    def _parse_read_result(resp) -> List[QueueMessage]:
        messages: List[QueueMessage] = []
        for stream, entries in resp or []:
            for message_id, fields in entries or []:
                if not fields:
                    continue
                messages.append(_message_from_fields(stream, message_id, fields))
        return messages


def _message_from_fields(stream: str, message_id: str, fields: Dict[str, Any]) -> QueueMessage:
    task_id = fields.get("task_id", "")
    return QueueMessage(stream=stream, message_id=message_id, task_id=task_id, fields=dict(fields))


class RedisEventStream:
    """按 task_id 的 SSE 事件流（Redis Stream）。"""

    def __init__(self, client=None, ttl: Optional[int] = None, maxlen: int = 20000):
        self._client = client
        self.ttl = ttl if ttl is not None else _env_int("SSE_STREAM_TTL_SECONDS", 1800)
        self.maxlen = maxlen

    @property
    def client(self):
        if self._client is None:
            self._client = get_redis()
        return self._client

    def publish(
        self,
        task_id: str,
        event: str,
        data: Dict[str, Any],
        event_id: Optional[str] = None,
        ts: Optional[float] = None,
    ) -> str:
        event_id = event_id or uuid.uuid4().hex[:12]
        ts = ts if ts is not None else time.time()
        try:
            payload = json.dumps(data, ensure_ascii=False, default=str)
        except TypeError:
            payload = json.dumps({"_repr": repr(data)}, ensure_ascii=False)
        message_id = self.client.xadd(
            stream_key(task_id),
            {"id": event_id, "ts": repr(ts), "event": event, "data": payload},
            maxlen=self.maxlen,
            approximate=True,
        )
        if self._is_terminal(event, data):
            self.expire(task_id)
        return message_id

    def expire(self, task_id: str) -> None:
        try:
            self.client.expire(stream_key(task_id), self.ttl)
        except Exception:
            pass

    def exists(self, task_id: str) -> bool:
        try:
            return bool(self.client.exists(stream_key(task_id)))
        except Exception:
            return False

    def last_id(self, task_id: str) -> str:
        try:
            info = self.client.xinfo_stream(stream_key(task_id))
            return str(info.get("last-generated-id", "0-0"))
        except Exception:
            return "0-0"

    def read(
        self,
        task_id: str,
        last_id: str = "0-0",
        block_ms: int = 10000,
        count: int = 200,
    ) -> List[Dict[str, Any]]:
        """读取 last_id 之后的事件；无事件时最多阻塞 block_ms。"""
        key = stream_key(task_id)
        try:
            resp = self.client.xread({key: last_id}, count=count, block=block_ms)
        except Exception as exc:
            logger.debug("读取事件流失败 %s: %s", task_id, exc)
            return []
        events: List[Dict[str, Any]] = []
        for _stream, messages in resp or []:
            for message_id, fields in messages:
                events.append(self._decode_message(message_id, fields))
        return events

    def replay(self, task_id: str, last_id: str = "0-0", count: int = 2000) -> List[Dict[str, Any]]:
        """非阻塞地取回 last_id 之后的全部事件（断线续传）。"""
        key = stream_key(task_id)
        events: List[Dict[str, Any]] = []
        cursor = last_id
        while True:
            try:
                resp = self.client.xread({key: cursor}, count=count, block=None)
            except Exception:
                return events
            batch = []
            for _stream, messages in resp or []:
                for message_id, fields in messages:
                    batch.append((message_id, fields))
            if not batch:
                return events
            for message_id, fields in batch:
                events.append(self._decode_message(message_id, fields))
            cursor = batch[-1][0]
            if len(batch) < count:
                return events

    def clear(self, task_id: str) -> None:
        try:
            self.client.delete(stream_key(task_id))
        except Exception:
            pass

    @staticmethod
    def _is_terminal(event: str, data: Dict[str, Any]) -> bool:
        if event in TERMINAL_EVENTS:
            return True
        if event == NON_RECOVERABLE_ERROR_EVENT and not data.get("recoverable", False):
            return True
        return False

    @staticmethod
    def _decode_message(message_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        try:
            ts = float(fields.get("ts", "0"))
        except (TypeError, ValueError):
            ts = 0.0
        try:
            data = json.loads(fields.get("data", "{}"))
        except (TypeError, ValueError):
            data = {}
        return {
            "stream_id": message_id,
            "id": fields.get("id", message_id),
            "ts": ts,
            "event": fields.get("event", "progress"),
            "data": data,
        }


class RedisCronLock:
    """Cron 选主租约：任意时刻只有一个实例持有 `vb:cron:leader`。"""

    KEY = f"{PREFIX}:cron:leader"
    _RENEW_LUA = (
        "if redis.call('get', KEYS[1]) == ARGV[1] then "
        "  return redis.call('pexpire', KEYS[1], ARGV[2]) "
        "else return 0 end"
    )

    def __init__(self, instance_id: str, client=None, ttl_ms: int = 30000):
        self.instance_id = instance_id
        self._client = client
        self.ttl_ms = ttl_ms

    @property
    def client(self):
        if self._client is None:
            self._client = get_redis()
        return self._client

    def try_acquire(self) -> bool:
        try:
            return bool(self.client.set(self.KEY, self.instance_id, nx=True, px=self.ttl_ms))
        except Exception as exc:
            logger.warning("Cron 选主失败（Redis 不可用）: %s", exc)
            return False

    def renew(self) -> bool:
        try:
            return bool(self.client.eval(self._RENEW_LUA, 1, self.KEY, self.instance_id, self.ttl_ms))
        except Exception:
            return False

    def release(self) -> None:
        try:
            if self.client.get(self.KEY) == self.instance_id:
                self.client.delete(self.KEY)
        except Exception:
            pass

    def holder(self) -> Optional[str]:
        try:
            return self.client.get(self.KEY)
        except Exception:
            return None

    def is_leader(self) -> bool:
        return self.holder() == self.instance_id


class RedisTokenBucket:
    """分布式令牌桶（Lua 原子更新）：key `vb:rl:<domain>`。"""

    _LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then tokens = burst end
if ts == nil then ts = now end
local elapsed = math.max(0, now - ts) / 1000.0
tokens = math.min(burst, tokens + elapsed * rate)
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', key, ttl_ms)
return allowed
"""

    def __init__(self, domain: str, rate: float, burst: float = 1, client=None, ttl_ms: int = 3600000):
        self.domain = domain
        self.rate = max(rate, 1e-6)
        self.burst = max(burst, 1.0)
        self._client = client
        self.ttl_ms = ttl_ms

    @property
    def client(self):
        if self._client is None:
            self._client = get_redis()
        return self._client

    @property
    def key(self) -> str:
        return f"{PREFIX}:rl:{self.domain}"

    def try_acquire(self) -> bool:
        now_ms = int(time.time() * 1000)
        result = self.client.eval(
            self._LUA, 1, self.key, self.rate, self.burst, now_ms, self.ttl_ms
        )
        return bool(int(result))

    def acquire(self, max_wait_seconds: float = 30.0, sleep_seconds: float = 0.05) -> bool:
        """阻塞直到拿到令牌；超过 max_wait_seconds 返回 False。Redis 故障直接抛出。"""
        deadline = time.monotonic() + max(max_wait_seconds, 0)
        while True:
            if self.try_acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(sleep_seconds)

    async def acquire_async(self, max_wait_seconds: float = 30.0, sleep_seconds: float = 0.05) -> bool:
        """异步阻塞版本（在调用方事件循环里轮询，Redis 调用走线程避免阻塞循环）。"""
        import asyncio

        deadline = time.monotonic() + max(max_wait_seconds, 0)
        while True:
            if await asyncio.to_thread(self.try_acquire):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(sleep_seconds)
