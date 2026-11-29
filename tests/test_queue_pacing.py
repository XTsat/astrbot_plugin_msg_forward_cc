"""队列发送节奏：finish（完成计时）/ start（开始计时）/ per_message（每条消息各自计时）。"""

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


class FakeConf(dict):
    """带 save_config 的假配置（迁移方法会调用它）。"""

    def save_config(self) -> None:
        self.saved = True


class TestPacingMode:
    def test_defaults_to_start(self):
        assert make_plugin({"rules": []})._queue_pacing_mode() == "start"

    def test_known_modes_and_unknown_fallback(self):
        for mode in ("finish", "start", "per_message"):
            p = make_plugin({"queue": {"queue_pacing_mode": mode}})
            assert p._queue_pacing_mode() == mode
        p = make_plugin({"queue": {"queue_pacing_mode": "xxx"}})
        assert p._queue_pacing_mode() == "start"

    def test_early_aliases(self):
        # 早期草稿写法继续可用；已移除的 independent / split 折算成 per_message
        assert make_plugin({"queue": {"queue_pacing_mode": "legacy"}})._queue_pacing_mode() == "finish"
        assert make_plugin({"queue": {"queue_pacing_mode": "split"}})._queue_pacing_mode() == "per_message"
        assert make_plugin({"queue": {"queue_pacing_mode": "independent"}})._queue_pacing_mode() == "per_message"

    def test_migrates_removed_option_in_saved_config(self):
        conf = FakeConf({"queue": {"queue_pacing_mode": "independent"}})
        p = make_plugin(conf)
        p._migrate_queue_pacing_mode()
        assert conf["queue"]["queue_pacing_mode"] == "per_message"
        assert getattr(conf, "saved", False) is True

    def test_migration_leaves_other_values_alone(self):
        conf = FakeConf({"queue": {"queue_pacing_mode": "start"}})
        p = make_plugin(conf)
        p._migrate_queue_pacing_mode()
        assert conf["queue"]["queue_pacing_mode"] == "start"
        assert not getattr(conf, "saved", False)


class TestNextSendAt:
    def test_finish_counts_from_finish(self, monkeypatch):
        # 开始于 100、间隔 90，但发送到 130 才结束 → 旧计时再等满 90，到 220
        monkeypatch.setattr(m.time, "monotonic", lambda: 130.0)
        p = make_plugin({"queue": {"queue_pacing_mode": "finish"}})
        assert p._queue_next_send_at("rk", 100.0, 90) == 220.0

    def test_start_counts_from_start(self, monkeypatch):
        monkeypatch.setattr(m.time, "monotonic", lambda: 130.0)
        p = make_plugin({"queue": {"queue_pacing_mode": "start"}})
        assert p._queue_next_send_at("rk", 100.0, 90) == 190.0


class TestSingleLaneEnqueue:
    def test_keeps_one_bucket_per_rule(self, tmp_path):
        # 记录与普通消息同一桶：顺序优先，不再按类型拆车道
        p = _queue_plugin("per_message")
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
        assert set(p._rule_queues) == {"rk"}
        assert p._rule_queues["rk"].qsize() == 2

    def test_start_mode_keeps_single_bucket(self, tmp_path):
        p = _queue_plugin("start")
        p.queue_file = tmp_path / "queue.json"
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=[Forward(id="f")]),
            5, [Forward(id="f")], "", False, False, None, rule_key="rk",
        )
        assert set(p._rule_queues) == {"rk"}


class TestEnqueueOrder:
    async def test_plain_waits_for_record(self):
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
        assert not p._rule_queues, "普通消息应等记录处理完再入队（同一规则只有一个桶）"

        bot.gate.set()
        await asyncio.gather(record, plain)


class TestPerMessagePacing:
    """per_message：每条消息各自从到达时刻计时，单车道保序，到点即发。"""

    def test_mode_and_label(self):
        p = make_plugin({"queue": {"queue_pacing_mode": "per_message"}})
        assert p._queue_pacing_mode() == "per_message"
        assert "每条消息" in p._queue_pacing_label()

    def test_due_at_is_arrival_plus_interval(self, tmp_path):
        p = _queue_plugin("per_message")
        p.queue_file = tmp_path / "queue.json"
        chain = [Plain(text="hi")]
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=chain), 90,
            chain, "", False, False, None, rule_key="rk", arrived_at=100.0,
        )
        q = p._rule_queues["rk"]
        assert isinstance(q, m._PacedQueue)
        assert q.head_due() == 190.0

    def test_does_not_split_record_and_normal(self, tmp_path):
        # 顺序优先：记录与普通消息仍进同一个桶，队首永远是先到的那条
        p = _queue_plugin("per_message")
        p.queue_file = tmp_path / "queue.json"
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=[Forward(id="f")]),
            90, [Forward(id="f")], "", False, False, None, rule_key="rk", arrived_at=100.0,
        )
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=[Plain(text="hi")]),
            90, [Plain(text="hi")], "", False, False, None, rule_key="rk", arrived_at=101.0,
        )
        assert set(p._rule_queues) == {"rk"}
        assert p._rule_queues["rk"].qsize() == 2
        assert p._rule_queues["rk"].head_due() == 190.0


def _paced_plugin(mode: str = "per_message"):
    p = make_plugin(
        {"rules": [make_rule()], "queue": {"queue_pacing_mode": mode}}
    )
    p._rule_queues = {"rk": m._PacedQueue()}
    p._rule_next_send = {}
    p._queue_paused = False
    p._queue_rule_counts = {}
    p._queue_wake = asyncio.Event()
    return p


async def test_forward_message_sets_due_from_event_arrival(tmp_path):
    """完整入口：入队时刻约为「事件到达 + 间隔」，不受展开/等锁耗时影响。"""
    p = _queue_plugin("per_message")
    p.queue_file = tmp_path / "queue.json"
    before = asyncio.get_running_loop().time()
    await p.forward_message(FakeEvent([Plain(text="hi")]))
    after = asyncio.get_running_loop().time()
    assert len(p._rule_queues) == 1
    due = next(iter(p._rule_queues.values())).head_due()
    assert before + 5 <= due <= after + 5


async def test_per_message_sends_due_items_in_order_without_extra_wait():
    """两条都已到点：按入队顺序连着发，不额外等一个间隔。"""
    p = _paced_plugin()
    sent: list[str] = []

    async def fake_send(item):
        sent.append(item["uid"])

    p._send_queued_item = fake_send
    past = asyncio.get_running_loop().time() - 1
    p._rule_queues["rk"].put_nowait({"uid": "a", "interval": 90, "rule_key": "rk", "due_at": past})
    p._rule_queues["rk"].put_nowait({"uid": "b", "interval": 90, "rule_key": "rk", "due_at": past})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: len(sent) == 2)
    finally:
        task.cancel()

    assert sent == ["a", "b"]


async def test_per_message_waits_until_own_due():
    """没到点的条目不提前发；到点后按顺序发。"""
    p = _paced_plugin()
    sent: list[str] = []

    async def fake_send(item):
        sent.append(item["uid"])

    p._send_queued_item = fake_send
    loop = asyncio.get_running_loop()
    p._rule_queues["rk"].put_nowait(
        {"uid": "a", "interval": 90, "rule_key": "rk", "due_at": loop.time() + 0.2}
    )

    task = asyncio.create_task(p._queue_worker())
    try:
        await asyncio.sleep(0.05)
        assert sent == [], "未到计划时刻不应发送"
        await _wait_until(lambda: sent == ["a"])
    finally:
        task.cancel()


async def test_per_message_overdue_after_slow_send_fires_immediately():
    """上一条发得久、后面已到点：发完立刻补发，不再多等一个间隔（跳过等待）。"""
    p = _paced_plugin()
    sent: list[str] = []

    async def fake_send(item):
        sent.append(item["uid"])
        await asyncio.sleep(0.1)

    p._send_queued_item = fake_send
    past = asyncio.get_running_loop().time() - 1
    p._rule_queues["rk"].put_nowait({"uid": "a", "interval": 90, "rule_key": "rk", "due_at": past})
    p._rule_queues["rk"].put_nowait({"uid": "b", "interval": 90, "rule_key": "rk", "due_at": past})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: len(sent) == 2, timeout=1.0)
    finally:
        task.cancel()

    assert sent == ["a", "b"]
