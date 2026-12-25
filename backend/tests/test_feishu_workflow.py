"""飞书审核发布工作流的纯逻辑测试。"""

from routes.feishu_routes import _claim_message, _parse_intent, _processed_message_ids


def test_revision_intent():
    intent = _parse_intent("修改 请增加 Redis 热点 Key 的案例")
    assert intent["action"] == "revise"
    assert "热点 Key" in intent["instructions"]


def test_publish_requires_explicit_confirmation_intent():
    assert _parse_intent("发布")["action"] == "publish_request"
    confirmed = _parse_intent("确认发布到掘金")
    assert confirmed == {"action": "confirm_publish", "platforms": ["juejin"]}


def test_natural_language_generation_intent():
    intent = _parse_intent("生成一篇关于redis性能优化的博客")
    assert intent == {"action": "write_full", "topic": "redis性能优化"}


def test_natural_language_generation_with_wrapped_topic():
    intent = _parse_intent("帮我写一篇关于《Redis 热点 Key 治理》的文章")
    assert intent == {"action": "write_full", "topic": "Redis 热点 Key 治理"}


def test_plain_generate_still_uses_active_session():
    assert _parse_intent("生成") == {"action": "generate"}


def test_message_deduplication():
    _processed_message_ids.clear()
    assert _claim_message("om_test") is True
    assert _claim_message("om_test") is False
