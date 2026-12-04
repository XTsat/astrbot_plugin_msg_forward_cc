"""LLM 自然语言工具：权限闸、状态文本与发送队列确认逻辑。"""

from __future__ import annotations

import asyncio

import astrbot_plugin_msg_forward_cc.main as m
import astrbot_plugin_msg_forward_cc.core.queue as queue_mod

from conftest import make_plugin, make_rule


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
    p.queue_file = None
    p._queue_tasks = {}
    return p


def _enqueue(p: m.MsgForward, count: int, interval: int = 3600) -> None:
    for _ in range(count):
        p._enqueue_send(
            "t", None, interval, [], "", False, False, None,
            rule_key="rk",
        )


class _Conf(dict):
    """带 save_config 的假配置（规则切换/删除会调用它）。"""

    def save_config(self) -> None:
        self.saved = True


class _Ev:
    """最小事件桩：只提供 LLM 工具用到的 is_admin / unified_msg_origin。"""

    def __init__(self, admin: bool) -> None:
        self._admin = admin
        self.unified_msg_origin = "qq-main:GroupMessage:111"

    def is_admin(self) -> bool:
        return self._admin


class TestLlmTools:
    async def test_help_returns_overview(self):
        p = _plugin()
        text = await p.llm_mf_help(_Ev(False))
        assert "队列" in text and "规则" in text

    async def test_queue_status_readable_by_member(self):
        p = _plugin()
        text = await p.llm_mf_queue_status(_Ev(False))
        assert "发送队列状态" in text

    async def test_write_tool_denied_for_member(self):
        p = _plugin()
        text = await p.llm_mf_queue_control(_Ev(False), "pause")
        assert "权限不足" in text
        assert p._queue_paused is False

    async def test_write_tool_allowed_for_admin(self):
        p = _plugin()
        msg = await p.llm_mf_queue_control(_Ev(True), "pause")
        assert "已暂停" in msg
        assert p._queue_paused is True
        msg2 = await p.llm_mf_queue_control(_Ev(True), "resume")
        assert "已恢复" in msg2
        assert p._queue_paused is False

    async def test_rule_toggle_and_delete(self):
        p = _plugin()
        p.config = _Conf({"rules": [make_rule(), make_rule()], "queue": {}})
        msg = await p.llm_mf_rule_toggle(_Ev(True), "1")
        assert "已停用" in msg
        assert p.config["rules"][0]["enabled"] is False

        msg2 = await p.llm_mf_rule_delete(_Ev(True), "2")
        assert "已删除" in msg2
        assert len(p.config["rules"]) == 1

    async def test_tool_flush_requires_confirm_when_digest_enabled(self):
        p = _plugin("start", digest_enabled=True)
        _enqueue(p, 2)
        msg = await p.llm_mf_queue_flush(_Ev(True), confirm=False)
        assert "定时汇总" in msg and "confirm=true" in msg
        assert p._queue_flush_force is False

        msg2 = await p.llm_mf_queue_flush(_Ev(True), confirm=True)
        assert "已触发立即排空" in msg2
        assert p._queue_flush_force is True
        if p._queue_flush_guard_task is not None:
            p._queue_flush_guard_task.cancel()

    async def test_tool_flush_direct_when_digest_disabled(self):
        p = _plugin("start", digest_enabled=False)
        _enqueue(p, 1)
        msg = await p.llm_mf_queue_flush(_Ev(True))
        assert "已触发立即排空" in msg
        if p._queue_flush_guard_task is not None:
            p._queue_flush_guard_task.cancel()
