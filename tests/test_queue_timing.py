"""队列发送节奏：间隔从「开始发送」起算，慢记录不再把后面整体推后。"""

from __future__ import annotations

import astrbot_plugin_msg_forward_cc.core.queue as queue_mod

import asyncio


from conftest import make_plugin, make_rule


class TestNextSendAt:
    def test_fast_send_keeps_interval_from_start(self):
        # 发送只用 0.5s，间隔 90s → 下一条在开始后 90s，而不是 90.5s
        assert queue_mod._next_send_at(100.0, 90, 100.5) == 190.0

    def test_slow_send_does_not_stack(self):
        # 记录重建 / 上传用了 30s，间隔 90s → 下一条仍在开始后 90s
        assert queue_mod._next_send_at(100.0, 90, 130.0) == 190.0

    def test_send_longer_than_interval_catches_up(self):
        # 发送耗时超过间隔 → 不额外等待，结束后立即补发
        assert queue_mod._next_send_at(100.0, 90, 220.0) == 220.0

    def test_zero_or_invalid_interval(self):
        assert queue_mod._next_send_at(100.0, 0, 100.2) == 100.2
        assert queue_mod._next_send_at(100.0, "bad", 100.2) == 100.2


async def test_worker_uses_next_send_at(monkeypatch):
    """写死调用点：worker 必须用「开始发送时刻 + 间隔」计算下次时刻。"""
    p = make_plugin({"rules": [make_rule()]})
    p._rule_queues = {}
    p._rule_next_send = {}
    p._queue_wake = asyncio.Event()
    p._queue_paused = False
    p._queue_rule_counts = {}

    q = asyncio.Queue()
    q.put_nowait({"target": "qq-main:GroupMessage:222", "interval": 90, "uid": "u1"})
    p._rule_queues["rule-a"] = q

    sent: list[dict] = []

    async def fake_send(item):
        sent.append(item)

    p._send_queued_item = fake_send

    called: list[tuple] = []
    monkeypatch.setattr(
        queue_mod, "_next_send_at", lambda start, interval, now: called.append((start, interval)) or 0.0
    )

    task = asyncio.create_task(p._queue_worker())
    try:
        for _ in range(200):
            if called:
                break
            await asyncio.sleep(0.001)
    finally:
        task.cancel()

    assert sent, "队列里的一条消息应该被发出"
    assert called and called[0][1] == 90
