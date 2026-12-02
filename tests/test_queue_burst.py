"""回归：连续触发时三种节奏都必须保持间隔，不能退化成「首条之后连着直发」。

历史问题：per_message 曾经按「每条自己的到达时刻」计时、不等上一条，
来源连发时实际发送间隔会退化成到达间隔（90s 规则下两条只隔几秒）；
后来又出现过「队列空闲时第一条直接发」的例外。这里用真实 worker 锁住行为。
"""

from __future__ import annotations

import astrbot_plugin_msg_forward_cc.main as m
import astrbot_plugin_msg_forward_cc.core.queue as queue_mod

import asyncio

from conftest import make_plugin, make_rule


def _plugin(mode: str) -> m.MsgForward:
    p = make_plugin(
        {"rules": [make_rule()], "queue": {"queue_pacing_mode": mode}}
    )
    p._rule_queues = {"rk": queue_mod._PacedQueue()}
    p._rule_next_send = {}
    p._queue_wake = asyncio.Event()
    p._queue_paused = False
    p.queue_file = None
    p._queue_tasks = {}
    return p


async def _run_burst(mode: str, *, count: int, gap: float, interval: float,
                     send_cost: float = 0.0) -> list[float]:
    """按 gap 秒的节奏连续入队 count 条，返回每条的实际发出时刻（相对起点）。"""
    p = _plugin(mode)
    loop = asyncio.get_running_loop()
    sent: list[float] = []

    async def fake_send(item):
        if send_cost:
            await asyncio.sleep(send_cost)   # 模拟本地重建 / 发送耗时
        sent.append(loop.time())

    p._send_queued_item = fake_send
    started = loop.time()
    task = asyncio.create_task(p._queue_worker())
    try:
        for i in range(count):
            await asyncio.sleep(max(0.0, started + i * gap - loop.time()))
            p._enqueue_send(
                "t", None, interval, [], "", False, False, None,
                rule_key="rk", arrived_at=loop.time(),
            )
        deadline = started + count * (interval + send_cost) + 15
        while len(sent) < count and loop.time() < deadline:
            await asyncio.sleep(0.005)
    finally:
        task.cancel()
    return [round(t - started, 3) for t in sent]


def _min_gap(sent: list[float]) -> float:
    return min((sent[i + 1] - sent[i] for i in range(len(sent) - 1)), default=0.0)


async def test_continuous_trigger_keeps_interval():
    """到达比间隔快：三种模式相邻两条都不能短于间隔。"""
    for mode in ("finish", "start", "per_message"):
        sent = await _run_burst(mode, count=5, gap=0.05, interval=0.3)
        assert len(sent) == 5, f"{mode} 只发出 {len(sent)} 条：{sent}"
        assert _min_gap(sent) >= 0.25, f"{mode} 相邻间隔退化：{sent}"


async def test_simultaneous_burst_keeps_interval():
    """同一时刻涌入一批：三种模式都逐条按间隔发，不会一次连着发完。"""
    for mode in ("finish", "start", "per_message"):
        sent = await _run_burst(mode, count=5, gap=0.0, interval=0.3)
        assert len(sent) == 5, f"{mode} 只发出 {len(sent)} 条：{sent}"
        assert _min_gap(sent) >= 0.25, f"{mode} 相邻间隔退化：{sent}"


async def test_slow_send_still_keeps_order_and_gap():
    """每条发送都超过间隔：finish 会更慢，但三种都不出现「连着直发」。"""
    for mode in ("finish", "start", "per_message"):
        sent = await _run_burst(mode, count=4, gap=0.05, interval=0.3, send_cost=0.4)
        assert len(sent) == 4, f"{mode} 只发出 {len(sent)} 条：{sent}"
        assert _min_gap(sent) >= 0.3, f"{mode} 出现连着直发：{sent}"
        assert sent == sorted(sent), f"{mode} 顺序错乱：{sent}"


async def test_per_message_idle_first_item_is_immediate():
    """per_message：队列空闲时首条直接发（满一个间隔没发过东西）。"""
    sent = await _run_burst("per_message", count=1, gap=0.0, interval=0.3)
    assert len(sent) == 1
    assert sent[0] <= 0.1, f"空闲首条应当直接发：{sent}"


async def test_per_message_waits_when_previous_send_is_recent():
    """per_message：上一条刚发过、还没满一个间隔时，下一条要等到点。"""
    sent = await _run_burst("per_message", count=2, gap=0.05, interval=0.5)
    assert len(sent) == 2, f"只发出 {len(sent)} 条：{sent}"
    assert sent[0] <= 0.1, f"首条应直接发：{sent}"
    assert sent[1] - sent[0] >= 0.4, f"第二条应等到满一个间隔：{sent}"
