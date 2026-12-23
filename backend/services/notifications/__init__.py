"""通知模块：Transactional Outbox + 分发器。"""
from .outbox import (
    NotificationOutbox,
    OutboxDispatcher,
    OutboxItem,
    feishu_sender,
    get_outbox,
    make_dedupe_key,
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_SENT,
    STATUS_DEAD,
)

__all__ = [
    "NotificationOutbox", "OutboxDispatcher", "OutboxItem", "feishu_sender",
    "get_outbox", "make_dedupe_key",
    "STATUS_PENDING", "STATUS_SENDING", "STATUS_SENT", "STATUS_DEAD",
]
