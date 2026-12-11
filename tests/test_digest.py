"""定时队列池（定时汇总）：周期内攒着不发，到点合并成一条聊天记录发出。

覆盖的范围：
- 配置解析（周期继承 / 关闭 / 总开关 / 夹取范围、合并门槛）
- 入池（分池、到点时刻、两级上限、持久化）
- 到点发送（够门槛合并成 Nodes、不够门槛逐条发、跨平台目标逐条发）
- 发送失败保留到下一轮（不丢消息）
- 重启恢复（序列化往返 + 过期立即补发）
- 与队列 / 冷却的优先级、forward_message 接线
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import pytest

import astrbot_plugin_msg_forward_cc.core.digest as digest_mod
from conftest import FakeCtx, FakeEvent, make_plugin, make_rule
from astrbot.core.message.components import Image, Node, Nodes, Plain

from astrbot_plugin_msg_forward_cc.core.forward import _ForwardNodes

SOURCE = "qq-main:GroupMessage:111"
TARGET = "qq-main:GroupMessage:222"


def _chain_of(result) -> list:
    """取发送链：队列 / 汇总路径发的是 MessageEventResult，即时路径发的是裸链。"""
    return getattr(result, "chain", result) or []


def _chain_texts(result) -> list[str]:
    """把一次发送的链压成「每段文字」列表（便于断言汇总头 / 来源头）。"""
    return [comp.text for comp in _chain_of(result) if isinstance(comp, Plain)]


def _nodes_of(result) -> list:
    for comp in _chain_of(result):
        if isinstance(comp, Nodes):
            return comp.nodes
    return []


def _summary_of(result) -> str:
    """取一条发送里的汇总提示文本（记录内部节点或单独一条文字都支持）。"""
    for comp in _chain_of(result):
        if isinstance(comp, Plain) and "定时汇总" in (comp.text or ""):
            return comp.text
        if isinstance(comp, Nodes) and comp.nodes:
            first = comp.nodes[0]
            texts = [c.text for c in first.content if isinstance(c, Plain)]
            if texts and "定时汇总" in texts[0]:
                return texts[0]
    return ""


def _pool(p, rule_key: str = "rk", target: str = TARGET) -> dict:
    return p._digest_pool_store.get(f"{rule_key}=>{target}", {})


class TestConfig:
    def test_rule_interval_inherits_global(self):
        p = make_plugin({"queue": {"default_digest_interval_minutes": 60}})
        assert p._digest_interval_for(make_rule()) == 60

    def test_rule_interval_explicit_zero_disables(self):
        p = make_plugin({"queue": {"default_digest_interval_minutes": 60}})
        assert p._digest_interval_for(make_rule(digest_interval_minutes=0)) == 0

    def test_rule_interval_overrides_global(self):
        p = make_plugin({"queue": {"default_digest_interval_minutes": 60}})
        assert p._digest_interval_for(make_rule(digest_interval_minutes=30)) == 30

    def test_master_switch_off(self):
        p = make_plugin({"queue": {"digest_enabled": False, "default_digest_interval_minutes": 60}})
        assert p._digest_interval_for(make_rule()) == 0

    def test_interval_clamped(self):
        p = make_plugin({})
        # 超大周期夹到 24 小时，避免手填 1 亿分钟
        assert p._digest_interval_for(make_rule(digest_interval_minutes=10 ** 9)) == 1440
        assert p._digest_interval_for(make_rule(digest_interval_minutes=1)) == 1

    def test_preserve_forward_default_off(self):
        assert make_plugin({})._digest_preserve_forward() is False
        p = make_plugin({"queue": {"digest_preserve_forward": True}})
        assert p._digest_preserve_forward() is True

    def test_daily_at_normalized(self):
        assert make_plugin({})._digest_daily_at_for(make_rule(digest_daily_at="23:00")) == "23:00"
        assert make_plugin({})._digest_daily_at_for(make_rule(digest_daily_at="9:5")) == "09:05"
        for bad in ("", "24:00", "23:60", "abc", "23"):
            assert make_plugin({})._digest_daily_at_for(make_rule(digest_daily_at=bad)) == ""

    def test_daily_at_respects_master_switch(self):
        p = make_plugin({"queue": {"digest_enabled": False}})
        assert p._digest_daily_at_for(make_rule(digest_daily_at="23:00")) == ""

    def test_next_daily_ts_today_or_tomorrow(self):
        p = make_plugin({})
        now = datetime(2026, 12, 3, 12, 0, 0).timestamp()
        same_day = p._digest_next_daily_ts("23:00", now)
        assert datetime.fromtimestamp(same_day).strftime("%Y-%m-%d %H:%M") == "2026-12-03 23:00"
        next_day = p._digest_next_daily_ts("09:00", now)
        assert datetime.fromtimestamp(next_day).strftime("%Y-%m-%d %H:%M") == "2026-12-04 09:00"
        assert p._digest_next_daily_ts("bad", now) == 0.0

    def test_also_send_parsing(self):
        assert make_plugin({})._digest_also_send(make_rule()) is False
        assert make_plugin({})._digest_also_send(make_rule(digest_also_send=True)) is True
        assert make_plugin({})._digest_also_send(make_rule(digest_also_send="false")) is False

    def test_merge_min_count(self):
        assert make_plugin({})._digest_merge_min_count() == 2
        assert make_plugin({"queue": {"digest_merge_min_count": 5}})._digest_merge_min_count() == 5
        # 0 / 负数一律视为 1（总是合并）
        assert make_plugin({"queue": {"digest_merge_min_count": 0}})._digest_merge_min_count() == 1


class TestEnqueue:
    def test_first_enqueue_sets_due_at_one_interval_later(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        before = time.time()
        ok = p._digest_enqueue(
            TARGET, [Plain(text="hi")], "", rule_key="rk", rule_label="#1",
            source_umo=SOURCE, sender_name="tester", sender_id="10000",
            interval_minutes=60,
        )
        assert ok is True
        pool = _pool(p)
        assert len(pool["items"]) == 1
        assert before + 3600 <= pool["due_at"] <= time.time() + 3600 + 1

    def test_second_enqueue_does_not_push_due_at(self):
        p = make_plugin({})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", interval_minutes=60)
        due = _pool(p)["due_at"]
        p._digest_enqueue(TARGET, [Plain(text="b")], "", rule_key="rk", interval_minutes=60)
        assert _pool(p)["due_at"] == due
        assert len(_pool(p)["items"]) == 2

    def test_daily_pool_due_at_is_next_clock_time(self):
        p = make_plugin({})
        ok = p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                               interval_minutes=0, daily_at="23:59")
        assert ok is True
        pool = _pool(p)
        assert pool["daily_at"] == "23:59"
        due = datetime.fromtimestamp(pool["due_at"])
        assert due.strftime("%H:%M") == "23:59"
        assert pool["due_at"] > time.time()

    def test_pools_are_split_by_target(self):
        p = make_plugin({})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", interval_minutes=60)
        p._digest_enqueue("qq-main:GroupMessage:333", [Plain(text="b")], "",
                          rule_key="rk", interval_minutes=60)
        assert len(p._digest_pool_store) == 2
        assert p._digest_total_count() == 2

    def test_global_cap_drops_message(self):
        p = make_plugin({"queue": {"queue_max_size": 1}})
        assert p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", interval_minutes=60)
        assert not p._digest_enqueue(TARGET, [Plain(text="b")], "", rule_key="rk", interval_minutes=60)
        assert p._digest_total_count() == 1

    def test_pool_hard_cap(self, monkeypatch):
        monkeypatch.setattr(digest_mod, "_DIGEST_MAX_POOL_ITEMS", 2)
        p = make_plugin({})
        for text in ("a", "b"):
            assert p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk", interval_minutes=60)
        assert not p._digest_enqueue(TARGET, [Plain(text="c")], "", rule_key="rk", interval_minutes=60)

    def test_persisted_to_file(self, tmp_path):
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        p._digest_enqueue(TARGET, [Plain(text="a")], "头", rule_key="rk",
                          rule_label="#1", source_umo=SOURCE, interval_minutes=60)
        assert p.digest_file.exists()
        restored = make_plugin({})
        restored.digest_file = p.digest_file
        restored._digest_restore()
        assert restored._digest_total_count() == 1
        item = next(iter(restored._digest_pool_store.values()))["items"][0]
        assert item["chain"][0].text == "a"
        assert item["header_text"] == "头"


class TestFlush:
    async def test_merge_when_reaching_threshold(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        for text, name, uid in (("第一条", "阿甲", "10001"), ("第二条", "阿乙", "not-numeric")):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk", rule_label="#1",
                              source_umo=SOURCE, sender_name=name, sender_id=uid,
                              interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        # 默认「提示放进记录内部」：只发一条消息，不多发一行汇总提示
        assert len(p.context.sent) == 1
        target, record_result = p.context.sent[0]
        assert target == TARGET
        assert isinstance(_chain_of(record_result)[0], _ForwardNodes), \
            "记录必须用插件自定义序列化（内置 Nodes 会把嵌套记录写成非法消息段）"
        nodes = _nodes_of(record_result)
        assert nodes[0].name == "定时汇总", "第一条是汇总提示节点"
        summary = _summary_of(record_result)
        assert "定时汇总" in summary and "2 条消息" in summary
        assert "来源：群 111" in summary
        assert [n.name for n in nodes[1:]] == ["阿甲", "阿乙"]
        assert nodes[1].content[0].text == "第一条"
        assert [n.uin for n in nodes[1:]] == ["10001", "0"], "非数字 ID 必须填 0，否则协议端拒收"
        assert p._digest_total_count() == 0

    async def test_summary_separate_mode_sends_extra_message(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2,
                                   "digest_summary_mode": "separate"}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 2, "单独发模式：先一条提示、再一条记录"
        assert "定时汇总" in "\n".join(_chain_texts(p.context.sent[0][1]))
        assert _nodes_of(p.context.sent[1][1]), "第二条是记录本身"

    async def test_summary_off_mode_sends_record_only(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2,
                                   "digest_summary_mode": "off"}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 1
        assert _summary_of(p.context.sent[0][1]) == "", "关闭时不发汇总提示"
        nodes = _nodes_of(p.context.sent[0][1])
        assert [n.content[0].text for n in nodes] == ["a", "b"]

    async def test_nested_forward_item_serializes_to_valid_segments(self):
        # 源消息本身就是一条转发记录时，展开后的链里是 _ForwardNodes；
        # 内置 Nodes 序列化会把它写成 {"messages": [...]}（无 type），协议端整条拒收
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        nested = _ForwardNodes(
            [Node(content=[Plain(text="记录里的内容")], name="阿甲", uin="10001")],
            card_preview_mode="source",
        )
        p._digest_enqueue(TARGET, [nested], "", rule_key="rk",
                          source_umo=SOURCE, sender_name="阿乙", sender_id="10002",
                          interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        record = _chain_of(p.context.sent[0][1])[0]
        assert isinstance(record, _ForwardNodes)
        payload = await record.to_dict()
        for node in payload["messages"]:
            entries = node["data"]["content"]
            assert all(
                isinstance(seg, dict) and isinstance(seg.get("type"), str) and seg["type"].strip()
                for seg in entries
            ), "节点内容里不能出现没有 type 的消息段"
        # 第一个节点是汇总提示，第二个才是那条记录；
        # 纯嵌套记录按协议端的嵌套 node 数组表达，而不是降级成文本
        assert payload["messages"][0]["data"]["content"][0]["type"] == "text"
        assert payload["messages"][1]["data"]["content"][0]["type"] == "node"

    async def test_summary_sent_once_when_record_retry(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})

        class RetryCtx(FakeCtx):
            """第 2 次发送（记录）失败一次，第三次（重试）成功。"""

            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def send_message(self, target: str, result) -> None:
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("record send failed")
                await super().send_message(target, result)

        p.context = RetryCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        # 提示在记录内部：整轮只有一条记录消息，重试不会额外冒出第二条提示
        assert len(p.context.sent) == 1
        assert _summary_of(p.context.sent[0][1]).count("定时汇总") == 1
        summaries = [text for _, result in p.context.sent for text in _chain_texts(result)
                     if "定时汇总" in text]
        assert summaries == [], "内部化模式下不再单独发汇总提示"

    async def test_summary_sent_once_when_record_retry_separate_mode(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2,
                                   "digest_summary_mode": "separate"}})

        class RetryCtx(FakeCtx):
            """第 2 次发送（记录）失败一次，第三次（重试）成功。"""

            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def send_message(self, target: str, result) -> None:
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("record send failed")
                await super().send_message(target, result)

        p.context = RetryCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        summaries = [text for _, result in p.context.sent for text in _chain_texts(result)
                     if "定时汇总" in text]
        assert len(summaries) == 1, "记录重试时汇总头不能再发一遍"

    async def test_preserve_forward_sends_records_separately(self):
        # 记录原样单独发属于「共存」行为（池内内容以单条形式出现），需要开 also_send
        p = make_plugin({"queue": {"digest_merge_min_count": 2,
                                   "digest_preserve_forward": True}})
        p.context = FakeCtx()
        record = _ForwardNodes(
            [Node(content=[Plain(text="记录内容")], name="阿甲", uin="10001")],
            card_preview_mode="source",
        )
        p._digest_enqueue(TARGET, [Plain(text="第一条")], "", rule_key="rk",
                          sender_name="甲", sender_id="1", interval_minutes=60,
                          also_send=True)
        p._digest_enqueue(TARGET, [record], "", rule_key="rk",
                          sender_name="乙", sender_id="2", interval_minutes=60,
                          also_send=True)
        p._digest_enqueue(TARGET, [Plain(text="第二条")], "", rule_key="rk",
                          sender_name="丙", sender_id="3", interval_minutes=60,
                          also_send=True)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 2, "保留的记录 + 其余消息的合并记录（提示在记录内部）"
        kept = _chain_of(p.context.sent[0][1])
        assert len(kept) == 1 and isinstance(kept[0], _ForwardNodes), "记录原样单独发"
        assert _chain_texts(p.context.sent[0][1]) == [], "记录不进汇总记录、也不加汇总头"
        summary = _summary_of(p.context.sent[1][1])
        assert "2 条消息" in summary, "汇总头只统计被合并的消息"
        assert "记录内容" not in summary
        nodes = _nodes_of(p.context.sent[1][1])[1:]
        assert [n.content[0].text for n in nodes] == ["第一条", "第二条"]
        assert p._digest_total_count() == 0

    async def test_preserve_forward_all_records_sends_no_summary(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1,
                                   "digest_preserve_forward": True}})
        p.context = FakeCtx()
        for name, uid in (("阿甲", "10001"), ("阿乙", "10002")):
            p._digest_enqueue(
                TARGET,
                [_ForwardNodes([Node(content=[Plain(text=name)], name=name, uin=uid)],
                               card_preview_mode="source")],
                "", rule_key="rk", sender_name=name, sender_id=uid, interval_minutes=60,
                also_send=True,
            )
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 2, "两条记录各自原样发出"
        for _, result in p.context.sent:
            assert _nodes_of(result), "每条都必须是记录"
            assert _chain_texts(result) == [], "没有要合并的普通消息时不发汇总头"
        assert p._digest_total_count() == 0

    async def test_preserve_forward_off_still_nests_records(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        record = _ForwardNodes(
            [Node(content=[Plain(text="记录内容")], name="阿甲", uin="10001")],
            card_preview_mode="source",
        )
        p._digest_enqueue(TARGET, [Plain(text="文字")], "", rule_key="rk",
                          sender_name="乙", sender_id="2", interval_minutes=60)
        p._digest_enqueue(TARGET, [record], "", rule_key="rk",
                          sender_name="丙", sender_id="3", interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        nodes = _nodes_of(p.context.sent[0][1])
        payload = await _ForwardNodes(nodes, card_preview_mode="source").to_dict()
        assert any(
            seg.get("type") == "node"
            for node in payload["messages"]
            for seg in node["data"]["content"]
        ), "开关关闭时记录仍嵌套在汇总记录里（旧行为）"

    async def test_preserved_record_header_not_duplicated_on_retry(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2,
                                   "digest_preserve_forward": True}})

        class RetryCtx(FakeCtx):
            """第 2 次发送（记录）失败一次，第三次（重试）成功。"""

            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def send_message(self, target: str, result) -> None:
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("record send failed")
                await super().send_message(target, result)

        p.context = RetryCtx()
        record = _ForwardNodes(
            [Node(content=[Plain(text="记录内容")], name="阿甲", uin="10001")],
            card_preview_mode="source",
        )
        p._digest_enqueue(TARGET, [record], "来源头", rule_key="rk",
                          sender_name="甲", sender_id="1", interval_minutes=60,
                          also_send=True)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        headers = [text for _, result in p.context.sent for text in _chain_texts(result)
                   if "来源头" in text]
        assert len(headers) == 1, "记录重试时来源头不能再发一遍"
        assert isinstance(_chain_of(p.context.sent[-1][1])[0], _ForwardNodes)

    async def test_daily_flush_uses_daily_header_and_reschedules(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                          interval_minutes=0, daily_at="23:59")
        key = next(iter(p._digest_pool_store))
        p._digest_pool_store[key]["due_at"] = time.time() - 1
        assert await p._digest_flush(key) is True

        summary = _summary_of(p.context.sent[0][1])
        assert "每日 23:59" in summary, "每日定点池的汇总头按每天几点展示"
        assert p._digest_total_count() == 0

        p._digest_enqueue(TARGET, [Plain(text="b")], "", rule_key="rk",
                          interval_minutes=0, daily_at="23:59")
        pool = _pool(p)
        assert datetime.fromtimestamp(pool["due_at"]).strftime("%H:%M") == "23:59"
        assert pool["due_at"] > time.time(), "发完一轮后顺延到下一次该时刻"

    async def test_daily_flush_retries_soon_when_send_fails(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx(fail_first=10)
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                          interval_minutes=0, daily_at="23:59")
        key = next(iter(p._digest_pool_store))
        p._digest_pool_store[key]["due_at"] = time.time() - 1
        assert await p._digest_flush(key) is False

        pool = _pool(p)
        assert pool["items"], "失败的消息留在池里等下轮"
        # 失败先短间隔重试，而不是直接等到明天同一时刻（每日定点池否则一整天不补发）
        assert pool["due_at"] > time.time()
        assert pool["due_at"] <= time.time() + 3600, "应当在短间隔内重试，不是顺延到次日"
        assert pool["retry_count"] == 1

    async def test_retry_falls_back_to_period_after_max(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx(fail_first=1000)
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                          interval_minutes=30)
        key = next(iter(p._digest_pool_store))
        # 连续失败到超过上限后回到正常周期
        for _ in range(4):
            p._digest_pool_store[key]["due_at"] = time.time() - 1
            await p._digest_flush(key)
        pool = _pool(p)
        assert pool["retry_count"] == 0
        assert pool["due_at"] >= time.time() + 25 * 60, "重试耗尽后按正常周期排下一轮"

    async def test_daily_pool_survives_restore(self, tmp_path):
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                          interval_minutes=0, daily_at="07:30")
        restored = make_plugin({})
        restored.digest_file = p.digest_file
        restored._digest_restore()
        pool = next(iter(restored._digest_pool_store.values()))
        assert pool["daily_at"] == "07:30"

    async def test_below_threshold_without_coexist_sends_record_not_single(self):
        # 没开共存：凑不够门槛也合并成一条记录（汇总提示 + 这一条内容），不单发
        p = make_plugin({"queue": {"digest_merge_min_count": 3}})
        p.context = FakeCtx()
        p._digest_enqueue(TARGET, [Plain(text="唯一一条")], "来源头\n\n", rule_key="rk",
                          source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 1
        _, result = p.context.sent[0]
        nodes = _nodes_of(result)
        assert nodes, "发出去的仍是记录，不是单条消息"
        texts = [c.text for node in nodes for c in node.content if isinstance(c, Plain)]
        assert any("定时汇总" in (t or "") for t in texts), "记录顶部仍带汇总提示"
        assert "唯一一条" in texts, "这一条内容也装进记录里"
        assert p._digest_total_count() == 0

    async def test_below_threshold_sends_individually_when_coexist(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 3}})
        p.context = FakeCtx()
        p._digest_enqueue(TARGET, [Plain(text="唯一一条")], "来源头\n\n", rule_key="rk",
                          source_umo=SOURCE, interval_minutes=60, also_send=True)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True

        assert len(p.context.sent) == 1
        _, result = p.context.sent[0]
        assert _chain_texts(result) == ["来源头\n\n", "唯一一条"]
        assert _nodes_of(result) == [], "不够门槛时不能打成一个聊天记录"

    async def test_cross_platform_target_sends_individually(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        target = "tg-main:GroupMessage:444"
        for text in ("a", "b"):
            p._digest_enqueue(target, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60, also_send=True)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        assert len(p.context.sent) == 2, "目标平台不支持合并转发时逐条发"
        for _, result in p.context.sent:
            assert _nodes_of(result) == []

    async def test_failure_keeps_items_for_next_round(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx(fail_first=10)
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is False
        assert p._digest_total_count() == 2, "发送失败的消息必须留在池里，不能静默丢掉"
        assert p._digest_pool_store[key]["due_at"] > time.time()

    async def test_partial_merge_failure_without_coexist_keeps_batch(self, monkeypatch):
        """没开共存：合并失败只留在池里等下轮，绝不拆成单条（单图回退拦截）。"""
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)

        async def fail_merged(*_args, **_kwargs) -> set:
            return set()

        monkeypatch.setattr(digest_mod, "_digest_send_merged", fail_merged)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is False
        assert p.context.sent == [], "一条都不单发"
        assert p._digest_total_count() == 2, "整批留在池里下一轮重试"

    async def test_partial_merge_failure_falls_back_to_single_sends_when_coexist(self, monkeypatch):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60, also_send=True)

        async def fail_merged(*_args, **_kwargs) -> set:
            return set()

        monkeypatch.setattr(digest_mod, "_digest_send_merged", fail_merged)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        assert len(p.context.sent) == 2, "共存模式下才退回逐条单独发"
        assert p._digest_total_count() == 0

    async def test_default_summary_has_no_rule_name(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk", rule_label="#1",
                              rule_name="吃瓜", source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        summary = _summary_of(p.context.sent[0][1])
        assert "定时汇总" in summary and "2 条消息" in summary
        assert "吃瓜" not in summary and "规则" not in summary, "默认汇总头不带规则名"

    async def test_summary_hides_sources_when_header_hidden(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            # hide_header 的规则入池时 show_source=False → 汇总头不列来源
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60, show_source=False)
        key = next(iter(p._digest_pool_store))
        await p._digest_flush(key)
        summary = "\n".join(_chain_texts(p.context.sent[0][1]))
        assert "来源" not in summary

    async def test_many_items_split_into_multiple_records(self, monkeypatch):
        # 汇总提示内部化时占一个节点位，上限 3 → 每条记录装 2 条消息
        monkeypatch.setattr(digest_mod, "_DIGEST_MAX_NODES", 3)
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        for text in ("a", "b", "c"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        assert len(p.context.sent) == 2, "3 条超过每条记录 2 条消息 → 拆成 2 条记录"
        records = [_nodes_of(result) for _, result in p.context.sent if _nodes_of(result)]
        assert len(records) == 2
        for nodes in records:
            assert len(nodes) <= 3, "含汇总提示节点在内不超过 _DIGEST_MAX_NODES"
            assert nodes[0].name == "定时汇总"


class TestWorkerAndLifecycle:
    async def test_worker_flushes_due_pool(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 2}})
        p.context = FakeCtx()
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk",
                              source_umo=SOURCE, interval_minutes=60)
        # 手动把到点时刻拨到过去，模拟周期已到
        for pool in p._digest_pool_store.values():
            pool["due_at"] = time.time() - 1

        task = asyncio.create_task(p._digest_worker())
        try:
            for _ in range(2000):
                if p.context.sent:
                    break
                await asyncio.sleep(0.001)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert len(p.context.sent) == 1, "提示在记录内部，只发一条消息"
        assert _nodes_of(p.context.sent[-1][1]), "发出去的必须是合并记录"

    async def test_flush_all_skips_pool_already_sending(self):
        p = make_plugin({"queue": {"digest_merge_min_count": 1}})
        p.context = FakeCtx()
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk",
                          source_umo=SOURCE, interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        p._digest_inflight.add(key)
        done, skipped = await digest_mod._digest_flush_all(p)
        assert (done, skipped) == (0, 1)
        assert p._digest_total_count() == 1

    async def test_clear_discards_pool(self):
        p = make_plugin({})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", interval_minutes=60)
        assert p._digest_clear() == 1
        assert p._digest_total_count() == 0

    def test_pool_lines_show_rule_and_count(self):
        p = make_plugin({})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", rule_label="#1",
                          source_umo=SOURCE, interval_minutes=60)
        line = p._digest_pool_lines()[0]
        assert "#1" in line and TARGET in line and "攒 1 条" in line


class TestForwardMessageWiring:
    async def test_message_goes_into_pool_not_sent(self):
        p = make_plugin({
            "rules": [make_rule(digest_interval_minutes=60)],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="攒着")]))
        assert p.context.sent == [], "定时汇总模式下消息不应立即发出"
        assert p._digest_total_count() == 1
        item = next(iter(p._digest_pool_store.values()))["items"][0]
        assert item["sender_name"] == "tester"
        assert item["source_umo"] == SOURCE

    async def test_digest_takes_precedence_over_queue_interval(self):
        p = make_plugin({
            "rules": [make_rule(digest_interval_minutes=60, queue_interval_seconds=5)],
            "queue": {"queue_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="攒着")]))
        assert p._digest_total_count() == 1
        assert p._queue_total_size() == 0, "定时汇总优先，队列不应再收这条消息"

    async def test_daily_at_beats_interval_period(self):
        p = make_plugin({
            "rules": [make_rule(digest_interval_minutes=30, digest_daily_at="23:00")],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="攒着")]))
        pool = next(iter(p._digest_pool_store.values()))
        assert pool["daily_at"] == "23:00"
        assert p.context.sent == [], "每日定点汇总期间不立即发送"

    async def test_also_send_forwards_and_pools(self):
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00", digest_also_send=True)],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="照常发")]))
        assert len(p.context.sent) == 1, "开启共存后消息照常立即转发"
        assert p._digest_total_count() == 1, "同时仍攒一份进汇总池"

    async def test_also_send_coexists_with_queue(self):
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00", digest_also_send=True,
                                queue_interval_seconds=5)],
            "queue": {"digest_enabled": True, "queue_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="排队也汇总")]))
        assert p._queue_total_size() == 1, "普通流程仍按队列间隔入队"
        assert p._digest_total_count() == 1, "同时攒一份进汇总池"

    async def test_digest_types_nothing_selected_sends_directly(self):
        # 只让文字进池：纯图片消息没有要进池的内容，直接发出去、不建池
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00",
                                digest_content_types=["plain"])],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Image(file="http://e/a.png")]))
        assert p._digest_total_count() == 0, "没有进池类型的内容时不建池"
        assert len(p.context.sent) == 1, "不进池的消息直接发出去"

    def test_digest_types_excludes_chat_records(self):
        # 聊天记录展开后归入「其他」：没勾进池就不会被攒进汇总
        from astrbot_plugin_msg_forward_cc.core.content import (
            _digest_chain_for_types,
            _digest_types_for,
        )
        from astrbot_plugin_msg_forward_cc.domain.constants import CONTENT_TYPES

        allowed = set(CONTENT_TYPES) - {"command"}
        rule = make_rule(digest_content_types=["plain", "image"])
        types = _digest_types_for(rule, allowed)
        assert types == {"plain", "image"}

        record = _ForwardNodes(
            [Node(content=[Plain(text="记录")], name="阿甲", uin="1")],
            card_preview_mode="source",
        )
        chain = [Plain(text="文字"), record, Image(file="http://e/a.png")]
        kept = _digest_chain_for_types(chain, types)
        assert [type(c).__name__ for c in kept] == ["Plain", "Image"], "聊天记录不进池"

        assert _digest_chain_for_types([record], types) == [], "只剩记录时没有可进池内容"
        assert _digest_types_for(make_rule(), allowed) == allowed, "未配置时全部进池"

    async def test_digest_types_keeps_selected_components_only(self):
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00",
                                digest_content_types=["plain"])],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="文字"), Image(file="http://e/a.png")]))
        item = next(iter(p._digest_pool_store.values()))["items"][0]
        assert [c.text for c in item["chain"] if isinstance(c, Plain)] == ["文字"]
        assert not any(isinstance(c, Image) for c in item["chain"]), "图片未勾选，不进池"
        assert len(p.context.sent) == 1, "整条消息不是全部进池，普通流程仍要发"

    async def test_digest_types_default_pools_whole_message(self):
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00")],
            "queue": {"digest_enabled": True},
        })
        await p.forward_message(FakeEvent([Plain(text="全部进池")]))
        assert p._digest_total_count() == 1
        assert p.context.sent == [], "未配置进池类型时保持旧行为：整条进池、不再单独发"

    async def test_digest_types_forward_type_keeps_records_in_pool(self):
        # 勾了「聊天记录」：记录留在池子里参与合并，而不是直接发
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00",
                                digest_content_types=["forward"])],
            "queue": {"digest_enabled": True},
        })
        record = _ForwardNodes(
            [Node(content=[Plain(text="记录")], name="阿甲", uin="1")],
            card_preview_mode="source",
        )
        await p.forward_message(FakeEvent([record]))
        assert p._digest_total_count() == 1, "聊天记录属于进池类型，应攒进池"
        assert p.context.sent == [], "整条消息都进池，普通流程不再发"

    async def test_digest_types_forward_excluded_sends_record_directly(self):
        p = make_plugin({
            "rules": [make_rule(digest_daily_at="23:00",
                                digest_content_types=["plain", "image"])],
            "queue": {"digest_enabled": True},
        })
        record = _ForwardNodes(
            [Node(content=[Plain(text="记录")], name="阿甲", uin="1")],
            card_preview_mode="source",
        )
        await p.forward_message(FakeEvent([record]))
        assert p._digest_total_count() == 0, "没勾聊天记录时不该进池"
        assert len(p.context.sent) == 1, "聊天记录直接发出去"

    async def test_master_switch_off_sends_immediately(self):
        p = make_plugin({
            "rules": [make_rule(digest_interval_minutes=60)],
            "queue": {"digest_enabled": False},
        })
        await p.forward_message(FakeEvent([Plain(text="立即")]))
        assert len(p.context.sent) == 1
        assert p._digest_total_count() == 0


class TestContentTypeMigration:
    def test_legacy_other_gets_forward(self):
        p = make_plugin({
            "rules": [make_rule(content_types=["plain", "other"])],
            "basic": {"default_content_types": ["plain", "other"]},
        })
        p._migrate_forward_content_type()
        assert "forward" in p.config["rules"][0]["content_types"]
        assert "forward" in p.config["basic"]["default_content_types"]

    def test_forward_already_present_untouched(self):
        p = make_plugin({
            "rules": [make_rule(content_types=["plain", "forward", "other"])],
            "basic": {"default_content_types": ["forward"]},
        })
        p._migrate_forward_content_type()
        assert p.config["rules"][0]["content_types"].count("forward") == 1
        assert p.config["basic"]["default_content_types"] == ["forward"]

    def test_plain_only_untouched(self):
        p = make_plugin({"rules": [make_rule(content_types=["plain"])]})
        p._migrate_forward_content_type()
        assert p.config["rules"][0]["content_types"] == ["plain"]


class TestRuleListMarkers:
    def test_list_shows_digest_marker_and_cooldown_invalid(self):
        p = make_plugin({"rules": [make_rule(digest_interval_minutes=60, cooldown_seconds=30)]})
        line = p._format_rules([(1, p.config["rules"][0])])[0]
        assert "⏱60分钟" in line
        assert "❄失效(定时汇总中)" in line

    def test_list_without_digest_keeps_queue_marker(self):
        p = make_plugin({"rules": [make_rule(queue_interval_seconds=5, cooldown_seconds=30)]})
        line = p._format_rules([(1, p.config["rules"][0])])[0]
        assert "⏱" not in line
        assert "❄失效(队列中)" in line


class TestPersistenceThrottle:
    def test_second_enqueue_is_throttled_then_forced_save_writes(self, tmp_path):
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key="rk", interval_minutes=60)
        first = p.digest_file.read_text(encoding="utf-8")
        # 2 秒内的第二次入池不重写整池，只置脏标记（避免每条消息 O(n) 重写）
        p._digest_enqueue(TARGET, [Plain(text="b")], "", rule_key="rk", interval_minutes=60)
        assert p.digest_file.read_text(encoding="utf-8") == first
        assert p._digest_dirty is True
        # 强制落盘（worker 每轮开头 / flush / 清空走这条路）把两次都写进去
        digest_mod._digest_save(p, force=True)
        assert p._digest_dirty is False
        restored = make_plugin({})
        restored.digest_file = p.digest_file
        restored._digest_restore()
        assert restored._digest_total_count() == 2


class TestRuleTargetChange:
    """规则改目标后（规则标识随之变化）：旧池子应按新目标并入，不再发给已删目标。"""

    OLD_KEY = "qq-main:GroupMessage:111=>qq-main:GroupMessage:222"

    async def test_pending_pool_follows_new_targets(self, tmp_path):
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        for text in ("a", "b"):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key=self.OLD_KEY,
                              interval_minutes=60)
        digest_mod._digest_save(p, force=True)  # 入池落盘按 2s 节流，这里强制写全
        # 重载后规则变成两个目标（222 + 333）
        restored = make_plugin({
            "rules": [make_rule(target_umo=f"{TARGET}\nqq-main:GroupMessage:333")],
        })
        restored.digest_file = p.digest_file
        restored._digest_restore()

        new_key = "qq-main:GroupMessage:111=>qq-main:GroupMessage:222|qq-main:GroupMessage:333"
        assert set(restored._digest_pool_store) == {
            f"{new_key}=>{TARGET}",
            f"{new_key}=>qq-main:GroupMessage:333",
        }, "旧池子应并成新规则两个目标的池子"
        assert restored._digest_total_count() == 4, "两条消息分别进两个目标池，一条都不能丢"
        for key, pool in restored._digest_pool_store.items():
            assert len(pool["items"]) == 2, f"{key} 只应收到自己目标的那两条"
            assert pool["rule_label"] == "#1"

    async def test_removed_target_gets_nothing(self, tmp_path):
        old_key = ("qq-main:GroupMessage:111=>qq-main:GroupMessage:222"
                   "|qq-main:GroupMessage:333")
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key=old_key, interval_minutes=60)
        p._digest_enqueue("qq-main:GroupMessage:333", [Plain(text="b")], "",
                          rule_key=old_key, interval_minutes=60)
        digest_mod._digest_save(p, force=True)
        # 重载后规则只剩 222：333 的记录不该再发给 333
        restored = make_plugin({"rules": [make_rule()]})
        restored.digest_file = p.digest_file
        restored._digest_restore()

        new_key = "qq-main:GroupMessage:111=>qq-main:GroupMessage:222"
        assert set(restored._digest_pool_store) == {f"{new_key}=>{TARGET}"}
        texts = []
        for pool in restored._digest_pool_store.values():
            for it in pool["items"]:
                texts.extend(c.text for c in it["chain"] if isinstance(c, Plain))
        assert sorted(texts) == ["a", "b"], "内容不丢，但只进现存的目标池"

    async def test_same_message_not_duplicated_across_pools(self, tmp_path):
        """同一条源消息在多目标规则下进了多个池（uid 各不相同），改目标后不能重复。"""
        old_key = ("qq-main:GroupMessage:111=>qq-main:GroupMessage:222"
                   "|qq-main:GroupMessage:333")
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        now = time.time()
        # 模拟「同一条消息按目标循环入池」：同一 ts / 发送者，两个目标各一条
        p._digest_pool_store = {
            f"{old_key}=>{TARGET}": {
                "rule_key": old_key, "rule_label": "#1", "target": TARGET,
                "items": [{"uid": "u1", "ts": now, "msg_id": "same-msg",
                           "source_umo": SOURCE, "sender_id": "10000",
                           "chain": [Plain(text="同一条")]}],
                "due_at": 0.0, "interval_minutes": 60, "daily_at": "",
            },
            f"{old_key}=>qq-main:GroupMessage:333": {
                "rule_key": old_key, "rule_label": "#1", "target": "qq-main:GroupMessage:333",
                "items": [{"uid": "u2", "ts": now, "msg_id": "same-msg",
                           "source_umo": SOURCE, "sender_id": "10000",
                           "chain": [Plain(text="同一条")]}],
                "due_at": 0.0, "interval_minutes": 60, "daily_at": "",
            },
        }
        # 规则目标改成只剩 333：222 的内容并入 333，但不能与 333 自己的副本重复
        restored = make_plugin({
            "rules": [make_rule(target_umo="qq-main:GroupMessage:333")],
        })
        restored._digest_pool_store = p._digest_pool_store
        restored._digest_save = lambda **k: None
        restored._digest_reconcile_pools()
        pools = restored._digest_pool_store
        assert len(pools) == 1
        assert restored._digest_total_count() == 1, "同一条消息不能在目标池里出现两份"

    def test_orphan_pool_dropped_when_rule_deleted(self):
        p = make_plugin({"rules": []})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key=self.OLD_KEY,
                          interval_minutes=60)
        merged, dropped = p._digest_reconcile_pools()
        assert (merged, dropped) == (0, 1)
        assert p._digest_total_count() == 0, "规则被删后其待汇总消息丢弃，不再发给旧目标"

    def test_valid_pool_is_left_alone(self):
        key = "qq-main:GroupMessage:111=>qq-main:GroupMessage:222"
        p = make_plugin({"rules": [make_rule()]})
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key=key, interval_minutes=60)
        merged, dropped = p._digest_reconcile_pools()
        assert (merged, dropped) == (0, 0)
        assert p._digest_total_count() == 1

    async def test_merged_items_are_independent_copies(self, tmp_path):
        """同一批消息并进多个目标池时，链必须各存一份（发送前会就地改媒体组件）。"""
        p = make_plugin({})
        p.digest_file = tmp_path / "digest.json"
        p._digest_enqueue(TARGET, [Plain(text="a")], "", rule_key=self.OLD_KEY,
                          interval_minutes=60)
        digest_mod._digest_save(p, force=True)
        restored = make_plugin({
            "rules": [make_rule(target_umo=f"{TARGET}\nqq-main:GroupMessage:333")],
        })
        restored.digest_file = p.digest_file
        restored._digest_restore()
        chains = [pool["items"][0]["chain"] for pool in restored._digest_pool_store.values()]
        assert len(chains) == 2
        assert chains[0] is not chains[1], "两个目标池不能共用同一个链对象"
        assert chains[0][0] is not chains[1][0]


class TestRecordAppearance:
    """合并记录的外观：卡片标题(source)、外部文案(prompt)、记录内文案模板、统一昵称头像。"""

    def _record(self, p):
        for _, result in p.context.sent:
            for comp in _chain_of(result):
                if isinstance(comp, _ForwardNodes):
                    return comp
        raise AssertionError("没有发出合并记录")

    async def _flush_two(self, queue_conf: dict):
        p = make_plugin({"queue": {"digest_merge_min_count": 2, **queue_conf}})
        p.context = FakeCtx()
        for text, name, uid in (("第一条", "阿甲", "10001"), ("第二条", "阿乙", "10002")):
            p._digest_enqueue(TARGET, [Plain(text=text)], "", rule_key="rk", rule_label="#1",
                              source_umo=SOURCE, sender_name=name, sender_id=uid,
                              interval_minutes=60)
        key = next(iter(p._digest_pool_store))
        assert await p._digest_flush(key) is True
        return p

    async def test_header_template_is_used(self):
        p = await self._flush_two({"digest_header_template": "【{rule}】{window} · {count} 条"})
        record = self._record(p)
        header = [c for c in record.nodes[0].content if isinstance(c, Plain)][0].text
        assert header == "【#1】近 60 分钟 · 2 条"

    async def test_header_template_off_removes_line(self):
        p = await self._flush_two({"digest_header_template": "off"})
        record = self._record(p)
        assert len(record.nodes) == 2, "关掉汇总文案后只剩两条真实消息节点"
        assert record.nodes[0].name == "阿甲"

    async def test_header_default_kept_when_template_empty(self):
        p = await self._flush_two({})
        record = self._record(p)
        header = [c for c in record.nodes[0].content if isinstance(c, Plain)][0].text
        assert header.startswith("📦 定时汇总")

    async def test_source_and_prompt_passed_to_payload(self):
        p = await self._flush_two({
            "digest_forward_source": "吃瓜日报",
            "digest_forward_prompt": "点开看今天的瓜",
        })
        payload = await self._record(p).to_dict()
        assert payload["source"] == "吃瓜日报"
        assert payload["prompt"] == "点开看今天的瓜"

    async def test_source_and_prompt_omitted_when_empty(self):
        p = await self._flush_two({})
        payload = await self._record(p).to_dict()
        assert "source" not in payload and "prompt" not in payload

    async def test_unified_identity_applied_to_all_nodes(self):
        p = await self._flush_two({
            "digest_forward_nickname": "搬运工",
            "digest_forward_uin": "3214764502",
        })
        record = self._record(p)
        assert len(record.nodes) == 3, "汇总头 + 两条消息"
        for node in record.nodes:
            assert node.name == "搬运工"
            assert node.uin == "3214764502"

    async def test_nickname_only_keeps_original_uin(self):
        p = await self._flush_two({"digest_forward_nickname": "匿名"})
        record = self._record(p)
        assert record.nodes[0].name == "匿名"
        assert record.nodes[0].uin == "0", "汇总头没有原发送者，退化为 0"
        assert record.nodes[1].uin == "10001", "只改昵称时头像（QQ 号）沿用原发送者"

    async def test_default_avatar_token_zeroes_uin(self):
        """digest_forward_uin 填 default → 所有节点 uin=0（头像交给协议端默认处理）。"""
        p = await self._flush_two({
            "digest_forward_nickname": "搬运工",
            "digest_forward_uin": "default",
        })
        record = self._record(p)
        assert len(record.nodes) == 3
        for node in record.nodes:
            assert node.uin == "0"
            assert node.name == "搬运工"

    async def test_appearance_config_read_from_nested_subgroup(self):
        """折叠子组：WebUI 里这 5 项落在 queue → 合并记录外观 → … 的嵌套结构。"""
        p = await self._flush_two({"digest_settings": {"digest_appearance": {
            "digest_header_template": "T{count}",
            "digest_forward_source": "折叠组标题",
        }}})
        record = self._record(p)
        payload = await record.to_dict()
        assert payload["source"] == "折叠组标题"
        header = [c for c in record.nodes[0].content if isinstance(c, Plain)][0].text
        assert header == "T2"


class _SaveableConf(dict):
    """带 save_config 的配置字典，模拟 AstrBotConfig 的持久化接口。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saves = 0

    def save_config(self):
        self.saves += 1


class TestDigestSubgroupMigration:
    """定时汇总设置从 queue 平铺收进 queue.digest_settings 子组，旧值要跟着搬。"""

    def test_old_flat_values_move_into_subgroup(self):
        p = make_plugin(_SaveableConf({"queue": {
            "digest_preserve_forward": True,
            "digest_merge_min_count": 3,
        }}))
        p._migrate_digest_subgroup()
        section = p.config["queue"]["digest_settings"]
        assert section["digest_preserve_forward"] is True
        assert section["digest_merge_min_count"] == 3
        assert p._digest_preserve_forward() is True, "迁移后读取走新子组"
        assert p._digest_merge_min_count() == 3

    def test_default_old_values_are_not_copied(self):
        p = make_plugin(_SaveableConf({"queue": {"digest_preserve_forward": False}}))
        p._migrate_digest_subgroup()
        assert "digest_settings" not in p.config["queue"], "旧位置仍是默认值时不建子组"

    def test_new_subgroup_value_wins(self):
        p = make_plugin(_SaveableConf({"queue": {
            "digest_settings": {"digest_merge_min_count": 5},
            "digest_merge_min_count": 3,
        }}))
        p._migrate_digest_subgroup()
        assert p.config["queue"]["digest_settings"]["digest_merge_min_count"] == 5
