"""发送队列「立即排空」：queue flush 绕过间隔节流、确认逻辑与清空复用。"""

from __future__ import annotations

import asyncio

import astrbot_plugin_msg_forward_cc.main as m
import astrbot_plugin_msg_forward_cc.core.queue as queue_mod

from conftest import FakeEvent, make_plugin, make_rule


def _plugin(mode: str = "start", interval: int = 3600, digest_enabled: bool = False) -> m.MsgForward:
    p = make_plugin(
        {
            "rules": [make_rule(queue_interval_seconds=interval)],
            "queue": {
                "queue_enabled": True,
                "queue_pacing_mode": mode,
                "digest_enabled": digest_enabled,
            },
        }
    )
    p._rule_queues = {"rk": queue_mod._PacedQueue()}
    p._rule_next_send = {}
    p._queue_wake = asyncio.Event()
    p._queue_paused = False
    p._queue_flush_force = False
    p._queue_flush_guard_task = None
    p._queue_flush_pending_at = None
    p.queue_file = None
    p._queue_tasks = {}
    return p


async def _wait_until(pred, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.005)


def _enqueue(p: m.MsgForward, count: int, interval: int = 3600) -> None:
    for _ in range(count):
        p._enqueue_send(
            "t", None, interval, [], "", False, False, None,
            rule_key="rk",
        )


class TestQueueFlush:
    async def test_flush_bypasses_interval_pacing(self):
        """巨大间隔下正常只发 1 条；flush 后剩余积压被立刻发完。"""
        for mode in ("finish", "start", "per_message"):
            p = _plugin(mode)
            sent: list = []

            async def fake_send(item, _sent=sent):
                _sent.append(item)

            p._send_queued_item = fake_send
            _enqueue(p, 3)
            assert p._queue_total_size() == 3

            worker = asyncio.create_task(p._queue_worker())
            try:
                # 没有 flush：巨大间隔下 1 条之后就该停下
                await _wait_until(lambda: len(sent) >= 1)
                await asyncio.sleep(0.1)
                assert len(sent) == 1, f"{mode} 未按间隔节流：{len(sent)}"

                n = p._start_queue_flush()
                assert n >= 1
                assert p._queue_flush_force is True
                await _wait_until(lambda: len(sent) == 3)
                assert len(sent) == 3, f"{mode} flush 后仍未发完：{len(sent)}"
                # guard 收尾后 force 复位
                await _wait_until(lambda: p._queue_flush_force is False)
            finally:
                worker.cancel()
                if p._queue_flush_guard_task is not None:
                    p._queue_flush_guard_task.cancel()

    async def test_flush_auto_resumes_pause(self):
        p = _plugin("start")
        _enqueue(p, 2)
        p._queue_paused = True
        n = p._start_queue_flush()
        assert n == 2
        assert p._queue_paused is False
        assert p._queue_flush_force is True
        if p._queue_flush_guard_task is not None:
            p._queue_flush_guard_task.cancel()

    async def test_flush_empty_returns_zero(self):
        p = _plugin("start")
        assert p._start_queue_flush() == 0
        assert p._queue_flush_force is False

    async def test_clear_queue_now_empties(self):
        p = _plugin("start")
        _enqueue(p, 3)
        n, _cache = p._clear_queue_now()
        assert n == 3
        assert p._queue_total_size() == 0

    async def test_command_confirm_flow_when_digest_enabled(self):
        """开启汇总池时，/mf queue flush 第一次只提示，再发一次才真发。"""
        p = _plugin("start", digest_enabled=True)
        _enqueue(p, 2)
        ev = FakeEvent([])
        first = "\n".join([str(x) async for x in p.cmd_queue_flush(ev)])
        assert "定时汇总" in first and "再发送一次" in first
        assert p._queue_flush_force is False
        assert p._queue_total_size() == 2

        second = "\n".join([str(x) async for x in p.cmd_queue_flush(ev)])
        assert "已触发立即排空" in second
        assert p._queue_flush_force is True
        if p._queue_flush_guard_task is not None:
            p._queue_flush_guard_task.cancel()

    async def test_command_direct_when_digest_disabled(self):
        p = _plugin("start", digest_enabled=False)
        _enqueue(p, 2)
        ev = FakeEvent([])
        out = "\n".join([str(x) async for x in p.cmd_queue_flush(ev)])
        assert "已触发立即排空" in out
        assert p._queue_flush_force is True
        if p._queue_flush_guard_task is not None:
            p._queue_flush_guard_task.cancel()


