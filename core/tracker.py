"""转发记录追踪：内存里的最近转发事件，供 WebUI 转发面板展示与筛选。

只记「本次运行」发生的事（刷新页面不丢、重载插件清空）：队列与汇总池本身有
持久化状态，面板直接读它们；这里补的是「哪条消息在什么时候被转去了哪里、
走的是直接转发 / 原生转发 / 发送队列 / 定时汇总、成功了没有」。环形缓冲，
超出上限丢弃最旧记录，不落盘、不加锁（全部在事件循环单线程内读写）。
"""
from __future__ import annotations

import time

from astrbot.core.message.components import (
    At,
    Face,
    File,
    Forward,
    Image,
    Node,
    Nodes,
    Plain,
    Record,
    Video,
)

from ..domain.constants import _TRACK_MAX_RECORDS, _TRACK_SUMMARY_LIMIT
from .content import _comp_type_name

# 组件 → 摘要占位文本（顺序敏感：先判具体子类，最后才落到类型名兜底）
_COMP_SUMMARY_LABELS = (
    (Image, "[图片]"),
    (Record, "[语音]"),
    (Video, "[视频]"),
    (Face, "[表情]"),
    (File, "[文件]"),
    (At, "[@提及]"),
    (Forward, "[聊天记录]"),
    (Nodes, "[聊天记录]"),
    (Node, "[聊天记录]"),
)

# 事件状态（前端按这套值上色 / 筛选）
_TRACK_STATUSES = ("queued", "pooled", "sent", "failed")

# 记录里的来源方式（前端显示为「直接转发 / 原生转发 / 发送队列 / 定时汇总」）
_TRACK_VIAS = ("direct", "native", "queue", "digest")


def _component_summary(comp) -> str:
    """单个消息组件的简短摘要（文字取前几十字，媒体用占位标签）。"""
    if isinstance(comp, Plain):
        text = " ".join(str(getattr(comp, "text", "") or "").split())
        if len(text) > 30:
            return text[:30] + "…"
        return text
    if isinstance(comp, File):
        name = str(getattr(comp, "name", "") or "").strip()
        return f"[文件:{name}]" if name else "[文件]"
    for cls, label in _COMP_SUMMARY_LABELS:
        if isinstance(comp, cls):
            return label
    return f"[{_comp_type_name(comp)}]"


def _chain_summary(chain, limit: int = _TRACK_SUMMARY_LIMIT) -> str:
    """把一条消息链压成一行摘要，供转发记录列表展示（超长截断加省略号）。"""
    parts = []
    for comp in chain or ():
        piece = _component_summary(comp)
        if piece:
            parts.append(piece)
    text = " ".join(parts)
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _track_state(self) -> dict:
    """取转发记录容器（懒创建，供未跑 __init__ 的测试实例使用）。"""
    state = getattr(self, "_forward_track", None)
    if not isinstance(state, dict):
        state = {"records": [], "index": {}, "seq": 0, "sent": 0, "failed": 0}
        self._forward_track = state
    if not isinstance(state.get("index"), dict):
        state["index"] = {}
    return state


def _track_forward(self, *, status: str, via: str = "", summary: str = "",
                   source: str = "", target: str = "", rule_label: str = "",
                   rule_name: str = "", detail: str = "", key: str = "") -> dict:
    """记一条转发事件并返回记录；带 key 时同一条消息的状态原地更新。

    状态取 queued（已入队）/ pooled（已入汇总池）/ sent（已发送）/ failed（失败）；
    via 取 direct / native / queue / digest。带 key（队列条目 uid / 汇总池条目 uid）
    时复用到已有记录上：入队时是「已入队」，worker 发出后原地改成「已发送」，
    面板的「待发送」筛选因此只显示还没发出去的消息。空 key 则只追加不改旧记录。"""
    state = _track_state(self)
    if status not in _TRACK_STATUSES:
        status = "sent"
    if via not in _TRACK_VIAS:
        via = ""
    now = time.time()
    record = state["index"].get(key) if key else None
    if record is not None:
        record["ts"] = now
        record["status"] = status
        if via:
            record["via"] = via
        if summary:
            record["summary"] = summary
        if source:
            record["source"] = source
        if target:
            record["target"] = target
        if rule_label:
            record["rule_label"] = rule_label
        if rule_name:
            record["rule_name"] = rule_name
        record["detail"] = str(detail or "")
        if status == "sent":
            state["sent"] = int(state.get("sent") or 0) + 1
        elif status == "failed":
            state["failed"] = int(state.get("failed") or 0) + 1
        return record
    state["seq"] += 1
    record = {
        "id": state["seq"],
        "ts": now,
        "status": status,
        "via": via,
        "summary": str(summary or ""),
        "source": str(source or ""),
        "target": str(target or ""),
        "rule_label": str(rule_label or ""),
        "rule_name": str(rule_name or ""),
        "detail": str(detail or ""),
        "key": key,
    }
    records = state["records"]
    records.append(record)
    if key:
        state["index"][key] = record
    while len(records) > _TRACK_MAX_RECORDS:
        old = records.pop(0)
        old_key = old.get("key") if isinstance(old, dict) else None
        if old_key and state["index"].get(old_key) is old:
            state["index"].pop(old_key, None)
    if status == "sent":
        state["sent"] = int(state.get("sent") or 0) + 1
    elif status == "failed":
        state["failed"] = int(state.get("failed") or 0) + 1
    return record


def _track_mark(self, key: str, *, status: str, detail: str = "") -> bool:
    """只更新已存在的记录（清空队列 / 汇总池时把还在等待的记录标成丢弃），不存在返回 False。"""
    if not key:
        return False
    state = _track_state(self)
    record = state["index"].get(key)
    if record is None:
        return False
    if status not in _TRACK_STATUSES:
        return False
    record["status"] = status
    record["ts"] = time.time()
    record["detail"] = str(detail or "")
    if status == "failed":
        state["failed"] = int(state.get("failed") or 0) + 1
    elif status == "sent":
        state["sent"] = int(state.get("sent") or 0) + 1
    return True


def _track_records(self, limit: int = 100, status: str = "", keyword: str = "") -> list[dict]:
    """按条件筛选转发记录（新的在前）：status 支持 pending / sent / failed 等；
    keyword 在摘要、来源、目标、规则与详情里做不区分大小写的子串匹配。"""
    records = list(reversed(_track_state(self)["records"]))
    if status:
        if status == "pending":
            records = [r for r in records if r.get("status") in ("queued", "pooled")]
        else:
            records = [r for r in records if r.get("status") == status]
    keyword = str(keyword or "").strip().lower()
    if keyword:
        fields = ("summary", "source", "target", "rule_label", "rule_name", "detail")
        records = [
            r for r in records
            if keyword in " ".join(str(r.get(k) or "") for k in fields).lower()
        ]
    limit = max(1, int(limit or 0))
    return records[:limit]


def _track_stats(self) -> dict:
    """本次运行的转发统计：累计成功 / 失败次数与当前未完结记录数。"""
    state = _track_state(self)
    records = state["records"]
    pending = sum(1 for r in records if r.get("status") in ("queued", "pooled"))
    return {
        "sent": int(state.get("sent") or 0),
        "failed": int(state.get("failed") or 0),
        "pending": pending,
        "buffered": len(records),
    }


def _track_clear(self) -> int:
    """清空转发记录与本次运行统计，返回丢弃的记录条数。"""
    state = _track_state(self)
    removed = len(state["records"])
    self._forward_track = {
        "records": [], "index": {}, "seq": state["seq"], "sent": 0, "failed": 0,
    }
    return removed


def _rule_label_for_key(self, rule_key: str) -> tuple[str, str]:
    """按规则标识查现行规则的 (展示编号, 备注名)；找不到返回 ("", "")。"""
    if not rule_key:
        return "", ""
    for idx, rule in enumerate(self.config.get("rules", []), start=1):
        if isinstance(rule, dict) and self._rule_key(rule) == rule_key:
            return f"#{idx}", str(rule.get("remark") or "").strip()
    return "", ""
