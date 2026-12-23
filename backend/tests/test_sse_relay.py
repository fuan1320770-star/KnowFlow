"""
SSE 转发测试（Redis 模式）：
- 事件流发布 → SSE 客户端收到完整事件（id/event/data）；
- 断线重连带 Last-Event-ID / ?last_id 续传（不重复、不丢）；
- 三元事件（complete / 不可恢复 error / cancelled）后流结束；
- 事件流不存在时仍能连上并等待（随后发布的事件被收到）。
用 fakeredis 注入 RedisEventStream；Flask 测试客户端驱动 SSE 生成器。
"""
import json

import pytest

fakeredis = pytest.importorskip("fakeredis")

from services.queue_redis import RedisEventStream


@pytest.fixture
def fake_client():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def patched_stream(monkeypatch, fake_client):
    from routes import task_routes

    def _make_stream(*args, **kwargs):
        return RedisEventStream(client=fake_client, ttl=60)

    monkeypatch.setattr(task_routes, "_redis_mode", lambda: True)
    # _stream_from_redis 内部 `from services.queue_redis import RedisEventStream`，替换该名字
    monkeypatch.setattr("services.queue_redis.RedisEventStream", _make_stream)
    return fake_client


@pytest.fixture
def app():
    """最小 Flask 应用：只注册 task_bp，避免拉起重型可选依赖（playwright 等）。"""
    from flask import Flask
    from routes.task_routes import task_bp

    flask_app = Flask(__name__)
    flask_app.register_blueprint(task_bp)
    return flask_app


def _parse_sse(chunks):
    """把 SSE 文本块解析成 [(id, event, data)]。"""
    text = "".join(c.decode("utf-8") if isinstance(c, bytes) else c for c in chunks)
    events = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event_id = event_name = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("id:"):
                event_id = line[3:].strip()
            elif line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not event_name:
            continue
        try:
            data = json.loads("\n".join(data_lines)) if data_lines else {}
        except ValueError:
            data = {"_raw": "\n".join(data_lines)}
        events.append((event_id, event_name, data))
    return events


def test_sse_stream_emits_published_events(patched_stream, app):
    stream = RedisEventStream(client=patched_stream, ttl=60)
    stream.publish("sse-1", "progress", {"stage": "writer", "progress": 45})
    stream.publish("sse-1", "complete", {"ok": True, "id": "sse-1"})

    client = app.test_client()
    resp = client.get("/api/tasks/sse-1/stream")
    assert resp.status_code == 200
    assert resp.mimetype == "text/event-stream"
    events = _parse_sse(resp.response)
    names = [e[1] for e in events]
    assert "connected" in names
    assert "progress" in names
    assert "complete" in names
    # 事件 id 使用 Redis Stream ID，可用于 Last-Event-ID
    progress = [e for e in events if e[1] == "progress"][0]
    assert progress[0] and "-" in progress[0]
    assert progress[2]["stage"] == "writer"


def test_sse_resume_with_last_event_id(patched_stream, app):
    stream = RedisEventStream(client=patched_stream, ttl=60)
    stream.publish("sse-2", "progress", {"n": 1})
    stream.publish("sse-2", "progress", {"n": 2})
    stream.publish("sse-2", "progress", {"n": 3})
    stream.publish("sse-2", "complete", {"ok": True})

    all_events = stream.replay("sse-2")
    first_stream_id = all_events[0]["stream_id"]

    client = app.test_client()
    resp = client.get(
        "/api/tasks/sse-2/stream",
        headers={"Last-Event-ID": first_stream_id},
    )
    events = _parse_sse(resp.response)
    nums = [e[2].get("n") for e in events if e[1] == "progress"]
    assert nums == [2, 3]


def test_sse_resume_with_query_param(patched_stream, app):
    stream = RedisEventStream(client=patched_stream, ttl=60)
    stream.publish("sse-3", "progress", {"n": 1})
    stream.publish("sse-3", "progress", {"n": 2})
    stream.publish("sse-3", "complete", {"ok": True})
    first = stream.replay("sse-3")[0]["stream_id"]

    client = app.test_client()
    resp = client.get(f"/api/tasks/sse-3/stream?last_id={first}")
    events = _parse_sse(resp.response)
    nums = [e[2].get("n") for e in events if e[1] == "progress"]
    assert nums == [2]


def test_sse_non_recoverable_error_ends_stream(patched_stream, app):
    stream = RedisEventStream(client=patched_stream, ttl=60)
    stream.publish("sse-4", "error", {"message": "boom", "recoverable": False})

    client = app.test_client()
    resp = client.get("/api/tasks/sse-4/stream")
    events = _parse_sse(resp.response)
    names = [e[1] for e in events]
    assert "error" in names
    assert names[-1] == "error"


def test_sse_cancelled_ends_stream(patched_stream, app):
    stream = RedisEventStream(client=patched_stream, ttl=60)
    stream.publish("sse-5", "cancelled", {"task_id": "sse-5"})

    client = app.test_client()
    resp = client.get("/api/tasks/sse-5/stream")
    events = _parse_sse(resp.response)
    assert events[-1][1] == "cancelled"


def test_sse_disabled_returns_503(monkeypatch, app):
    from routes import task_routes

    monkeypatch.setattr(task_routes, "_sse_enabled", lambda: False)
    monkeypatch.setattr(task_routes, "_redis_mode", lambda: False)
    client = app.test_client()
    resp = client.get("/api/tasks/whatever/stream")
    assert resp.status_code == 503
    assert "SSE_ENABLED" in resp.get_json()["error"]


def test_format_sse_contains_id_event_data():
    from routes.task_routes import _format_sse

    text = _format_sse({
        "stream_id": "123-0", "event": "progress", "data": {"stage": "writer"}, "ts": 1.5,
    })
    assert text.startswith("id: 123-0\nevent: progress\ndata: ")
    assert '"_ts": 1.5' in text or '"_ts":1.5' in text
