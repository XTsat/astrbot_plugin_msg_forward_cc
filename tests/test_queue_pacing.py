"""队列发送节奏：finish（完成计时）/ start（开始计时）/ independent（独立计时）。"""

from __future__ import annotations

import asyncio

import main as m
from astrbot.core.message.components import Forward, Plain
from astrbot.core.message.message_event_result import MessageEventResult

from conftest import FakeBot, FakeEvent, make_plugin, make_rule


def _queue_plugin(mode: str = "start", **rule_overrides):
    return make_plugin(
        {
            "rules": [make_rule(queue_interval_seconds=5, **rule_overrides)],
            "queue": {"queue_enabled": True, "queue_pacing_mode": mode},
        }
    )


class GatedBot(FakeBot):
    """聊天记录拉取卡在闸门上，模拟「展开比普通消息慢」。"""

    def __init__(self) -> None:
        super().__init__()
        self.reached = asyncio.Event()
        self.gate = asyncio.Event()

    async def call_action(self, action: str, **params):
        if action == "get_forward_msg":
            self.reached.set()
            await self.gate.wait()
        return await super().call_action(action, **params)


async def _wait_until(pred, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.001)


class TestPacingMode:
    def test_defaults_to_start(self):
        assert make_plugin({"rules": []})._queue_pacing_mode() == "start"

    def test_known_modes_and_unknown_fallback(self):
        for mode in ("finish", "start", "independent"):
            p = make_plugin({"queue": {"queue_pacing_mode": mode}})
            assert p._queue_pacing_mode() == mode
        p = make_plugin({"queue": {"queue_pacing_mode": "xxx"}})
        assert p._queue_pacing_mode() == "start"

    def test_early_aliases(self):
        # 早期草稿里的写法继续可用，避免手改配置后失效
        assert make_plugin({"queue": {"queue_pacing_mode": "legacy"}})._queue_pacing_mode() == "finish"
        assert make_plugin({"queue": {"queue_pacing_mode": "split"}})._queue_pacing_mode() == "independent"


class TestNextSendAt:
    def test_finish_counts_from_finish(self, monkeypatch):
        # 开始于 100、间隔 90，但发送到 130 才结束 → 旧计时再等满 90，到 220
        monkeypatch.setattr(m.time, "monotonic", lambda: 130.0)
        p = make_plugin({"queue": {"queue_pacing_mode": "finish"}})
        assert p._queue_next_send_at("lane", 100.0, 90) == 220.0

    def test_start_counts_from_start(self, monkeypatch):
        monkeypatch.setattr(m.time, "monotonic", lambda: 130.0)
        p = make_plugin({"queue": {"queue_pacing_mode": "start"}})
        assert p._queue_next_send_at("lane", 100.0, 90) == 190.0

    def test_independent_counts_from_start(self, monkeypatch):
        monkeypatch.setattr(m.time, "monotonic", lambda: 130.0)
        p = make_plugin({"queue": {"queue_pacing_mode": "independent"}})
        assert p._queue_next_send_at("lane", 100.0, 90) == 190.0


class TestIndependentLanes:
    def test_independent_enqueues_record_and_normal_into_separate_lanes(self, tmp_path):
        p = _queue_plugin("independent")
        p.queue_file = tmp_path / "queue.json"
        target = "qq-main:GroupMessage:222"
        p._enqueue_send(
            target, MessageEventResult(chain=[Forward(id="f")]), 5,
            [Forward(id="f")], "", False, False, None, rule_key="rk",
        )
        p._enqueue_send(
            target, MessageEventResult(chain=[Plain(text="hi")]), 5,
            [Plain(text="hi")], "", False, False, None, rule_key="rk",
        )
        assert set(p._rule_queues) == {"rk#record", "rk#normal"}

    def test_start_mode_keeps_single_lane(self, tmp_path):
        p = _queue_plugin("start")
        p.queue_file = tmp_path / "queue.json"
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=[Forward(id="f")]),
            5, [Forward(id="f")], "", False, False, None, rule_key="rk",
        )
        assert set(p._rule_queues) == {"rk"}


class TestIndependentDoesNotWaitForRecord:
    async def test_independent_mode_plain_enqueues_while_record_still_building(self):
        bot = GatedBot()
        p = _queue_plugin("independent")
        record = asyncio.create_task(
            p.forward_message(FakeEvent([Forward(id="abc")], bot))
        )
        await _wait_until(bot.reached.is_set)

        plain = asyncio.create_task(
            p.forward_message(FakeEvent([Plain(text="第二条")]))
        )
        await _wait_until(lambda: any(k.endswith("#normal") for k in p._rule_queues))
        assert any(k.endswith("#normal") for k in p._rule_queues)

        bot.gate.set()
        await asyncio.gather(record, plain)

    async def test_start_mode_plain_waits_for_record(self):
        bot = GatedBot()
        p = _queue_plugin("start")
        record = asyncio.create_task(
            p.forward_message(FakeEvent([Forward(id="abc")], bot))
        )
        await _wait_until(bot.reached.is_set)

        plain = asyncio.create_task(
            p.forward_message(FakeEvent([Plain(text="第二条")]))
        )
        await asyncio.sleep(0.05)
        assert not p._rule_queues, "单车道模式下普通消息应等记录处理完再入队"

        bot.gate.set()
        await asyncio.gather(record, plain)


async def test_worker_dispatches_both_lanes():
    """worker 必须能同时推进两条车道（记录在发时普通消息不被卡住）。"""
    p = make_plugin(
        {"rules": [make_rule()], "queue": {"queue_pacing_mode": "independent"}}
    )
    p._rule_queues = {"rk#record": asyncio.Queue(), "rk#normal": asyncio.Queue()}
    p._rule_next_send = {}
    p._queue_paused = False
    p._queue_rule_counts = {}
    p._queue_wake = asyncio.Event()

    sent: list[str] = []

    async def fake_send(item):
        sent.append(item["uid"])
        await asyncio.sleep(0.05)

    p._send_queued_item = fake_send
    p._rule_queues["rk#record"].put_nowait({"uid": "r", "interval": 0, "rule_key": "rk"})
    p._rule_queues["rk#normal"].put_nowait({"uid": "n", "interval": 0, "rule_key": "rk"})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: len(sent) == 2)
    finally:
        task.cancel()

    assert set(sent) == {"r", "n"}
