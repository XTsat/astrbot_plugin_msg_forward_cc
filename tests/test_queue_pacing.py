"""队列发送节奏：finish（完成计时）/ start（开始发送计时）/ per_message（每条到达计时、不等上一条）。"""

from __future__ import annotations

import asyncio
import time

import main as m
from astrbot.core.message.components import Forward, Plain
from astrbot.core.message.message_event_result import MessageEventResult

from conftest import FakeBot, FakeCtx, FakeEvent, make_plugin, make_rule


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
    """per_message：每条按「到达 + 间隔」各自定时，到点就发，不等上一条发完。"""

    def test_mode_and_label(self):
        p = make_plugin({"queue": {"queue_pacing_mode": "per_message"}})
        assert p._queue_pacing_mode() == "per_message"
        assert "到达" in p._queue_pacing_label()

    def test_idle_first_item_is_immediate(self, tmp_path):
        # 队列空闲时的第一条不等间隔，直接发
        p = _queue_plugin("per_message")
        p.queue_file = tmp_path / "queue.json"
        chain = [Plain(text="hi")]
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=chain), 90,
            chain, "", False, False, None, rule_key="rk", arrived_at=100.0,
        )
        assert p._rule_queues["rk"].head_due() == 0.0

    def test_later_item_uses_arrival_plus_interval(self, tmp_path):
        p = _queue_plugin("per_message")
        p.queue_file = tmp_path / "queue.json"
        chain = [Plain(text="hi")]
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=chain), 90,
            chain, "", False, False, None, rule_key="rk", arrived_at=100.0,
        )
        p._enqueue_send(
            "qq-main:GroupMessage:222", MessageEventResult(chain=chain), 90,
            chain, "", False, False, None, rule_key="rk", arrived_at=101.0,
        )
        q = p._rule_queues["rk"]
        assert q.head_due() == 0.0
        q.get_nowait()
        assert q.head_due() == 191.0

    def test_due_at_is_only_the_item_due(self):
        # per_message 的 due 只取条目自己的计划时刻，不看桶级时刻
        p = _queue_plugin("per_message")
        q = p._rule_queue("rk")
        q.put_nowait({"due_at": 190.0, "interval": 90, "rule_key": "rk"})
        assert p._queue_due_at("rk", q) == 190.0
        p._rule_next_send["rk"] = 250.0
        assert p._queue_due_at("rk", q) == 190.0

    def test_does_not_split_record_and_normal(self, tmp_path):
        # 记录与普通消息仍在同一个队列里，按到达顺序排队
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


def _paced_plugin(mode: str = "per_message"):
    p = make_plugin(
        {"rules": [make_rule()], "queue": {"queue_pacing_mode": mode}}
    )
    p._rule_queues = {"rk": m._PacedQueue()}
    p._rule_next_send = {}
    p._queue_paused = False
    p._queue_rule_counts = {}
    p._queue_wake = asyncio.Event()
    p._queue_tasks = {}
    return p


class TimedCtx(FakeCtx):
    """记录每次 send_message 的单调时刻，用来断言队列节奏。"""

    def __init__(self) -> None:
        super().__init__()
        self.sent_at: list[float] = []

    async def send_message(self, target: str, result) -> None:
        self.sent_at.append(time.monotonic())
        await super().send_message(target, result)


async def test_first_queued_message_sends_immediately():
    """队首条目 due_at=0（空闲首条）时立即发。"""
    p = _paced_plugin()
    sent: list[str] = []

    async def fake_send(item):
        sent.append(item["uid"])

    p._send_queued_item = fake_send
    p._rule_queues["rk"].put_nowait({"uid": "a", "interval": 90, "rule_key": "rk", "due_at": 0.0})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: sent == ["a"], timeout=0.5)
    finally:
        task.cancel()


async def test_item_waits_until_its_own_due():
    """没到自己的计划时刻不发；到点后按顺序发。"""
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


async def test_per_message_does_not_wait_for_previous_send():
    """核心区别：到点就发，哪怕上一条还没发完（同一个桶可以同时在发）。"""
    p = _paced_plugin()
    loop = asyncio.get_running_loop()
    starts: list[tuple[str, float]] = []

    async def fake_send(item):
        starts.append((item["uid"], loop.time()))
        if item["uid"] == "a":
            await asyncio.sleep(0.3)   # 模拟上一条发送/本地重建很慢

    p._send_queued_item = fake_send
    now = loop.time()
    p._rule_queues["rk"].put_nowait({"uid": "a", "interval": 90, "rule_key": "rk", "due_at": now})
    p._rule_queues["rk"].put_nowait({"uid": "b", "interval": 90, "rule_key": "rk", "due_at": now + 0.1})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: len(starts) == 2, timeout=1.0)
    finally:
        task.cancel()

    a_start = next(t for uid, t in starts if uid == "a")
    b_start = next(t for uid, t in starts if uid == "b")
    assert b_start < a_start + 0.25, "b 应在自己的到点时刻发出，不等 a 发完"


async def test_start_mode_waits_for_previous_send():
    """对照：start 桶内串行，上一条没发完不会发下一条。"""
    p = _paced_plugin("start")
    loop = asyncio.get_running_loop()
    starts: list[tuple[str, float]] = []

    async def fake_send(item):
        starts.append((item["uid"], loop.time()))
        if item["uid"] == "a":
            await asyncio.sleep(0.3)

    p._send_queued_item = fake_send
    p._rule_queues["rk"].put_nowait({"uid": "a", "interval": 0.05, "rule_key": "rk"})
    p._rule_queues["rk"].put_nowait({"uid": "b", "interval": 0.05, "rule_key": "rk"})

    task = asyncio.create_task(p._queue_worker())
    try:
        await _wait_until(lambda: len(starts) == 2, timeout=1.0)
    finally:
        task.cancel()

    a_start = next(t for uid, t in starts if uid == "a")
    b_start = next(t for uid, t in starts if uid == "b")
    assert b_start >= a_start + 0.25, "start 应等上一条发完再发下一条"


async def test_queue_first_message_sends_immediately(tmp_path):
    """完整入口：队列空闲时第一条不等间隔，入队后立刻发。"""
    ctx = TimedCtx()
    p = make_plugin(
        {
            "rules": [make_rule(queue_interval_seconds=1)],
            "queue": {"queue_enabled": True, "queue_pacing_mode": "per_message"},
        },
        ctx=ctx,
    )
    p.queue_file = tmp_path / "queue.json"
    task = asyncio.create_task(p._queue_worker())
    try:
        started = time.monotonic()
        await p.forward_message(FakeEvent([Plain(text="hi")]))
        await _wait_until(lambda: len(ctx.sent_at) == 1, timeout=1.0)
        assert ctx.sent_at[0] - started < 0.5, "首条应立即发出，不等一个间隔"
    finally:
        task.cancel()


async def test_queue_second_message_waits_its_own_due(tmp_path):
    """完整入口：第二条按自己的「到达 + 间隔」发。"""
    ctx = TimedCtx()
    p = make_plugin(
        {
            "rules": [make_rule(queue_interval_seconds=1)],
            "queue": {"queue_enabled": True, "queue_pacing_mode": "per_message"},
        },
        ctx=ctx,
    )
    p.queue_file = tmp_path / "queue.json"
    task = asyncio.create_task(p._queue_worker())
    try:
        await p.forward_message(FakeEvent([Plain(text="hi")]))
        await _wait_until(lambda: len(ctx.sent_at) == 1, timeout=1.0)
        await p.forward_message(FakeEvent([Plain(text="hi again")]))
        await _wait_until(lambda: len(ctx.sent_at) == 2, timeout=2.0)
        gap = ctx.sent_at[1] - ctx.sent_at[0]
        assert gap >= 0.9, f"第二条应在自己到达约一个间隔后发出，实际 {gap:.3f}s"
    finally:
        task.cancel()
