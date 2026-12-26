"""转发记录追踪：最近转发事件，供 WebUI 转发面板展示与筛选。

记录一条消息「什么时候被转去了哪里、走的是直接转发 / 原生转发 / 发送队列 /
定时汇总、成功了没有」，以及这条消息里的图片 / 视频等媒体线索（供面板内联预览）。
记录保留最近 500 条，并节流落盘到插件数据目录（records.json），重启 / 重载后仍能
看到；同时保留队列 / 汇总池条目 uid 的绑定键，重启恢复的待发条目发出时能原地
更新记录状态。环形缓冲，不加锁（全部在事件循环单线程内读写）。
"""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from astrbot.api import logger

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

from ..domain.constants import (
    _TRACK_MAX_RECORDS,
    _TRACK_SAVE_MIN_INTERVAL,
    _TRACK_SUMMARY_LIMIT,
)
from ..utils.jsonio import load_json, save_json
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


_RECORD_TYPE_ORDER = ("plain", "command", "image", "face", "record", "video", "file", "at", "forward", "other")
_RECORD_TAG_TYPES = {
    "图片": "image",
    "语音": "record",
    "视频": "video",
    "表情": "face",
    "@提及": "at",
    "聊天记录": "forward",
    "文件": "file",
}
_RECORD_MEDIA_TYPES = {"image": "image", "video": "video", "record": "record", "file": "file"}


def _record_content_types(summary: str, media=None) -> list[str]:
    """从摘要占位符 / 媒体线索推断一条记录命中的内容类型（供面板标签展示）。

    不是重新解析消息链，而是沿用 `_chain_summary` 已经生成的 `[图片]` / `[聊天记录]`
    等占位符；旧记录落盘没有内容类型字段时也能补出展示用的类型。"""
    text = str(summary or "")
    found: set[str] = set()
    tags = re.findall(r"\[([^\]]+)\]", text)
    for tag in tags:
        name = str(tag).split(":", 1)[0].strip()
        found.add(_RECORD_TAG_TYPES.get(name, "other"))
    stripped = re.sub(r"\[[^\]]*\]", " ", text).strip()
    if stripped and stripped not in ("（无摘要）", "—", "-"):
        found.add("plain")
    for item in media or ():
        if isinstance(item, dict):
            key = _RECORD_MEDIA_TYPES.get(str(item.get("kind") or ""))
            if key:
                found.add(key)
    return [key for key in _RECORD_TYPE_ORDER if key in found]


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


# 组件类型 → 媒体类别（面板预览用）
_MEDIA_KINDS = ((Image, "image"), (Video, "video"), (Record, "record"), (File, "file"))


def _local_path_from_ref(raw: str) -> str:
    """把 file:// 之类引用转成本地路径；http/base64/data 返回空串。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("file://"):
        try:
            return unquote(urlparse(text).path)
        except ValueError:
            return ""
    if text.startswith(("http://", "https://", "base64://", "data:")):
        return ""
    return text


def _media_descriptor(comp) -> dict | None:
    """从媒体组件里提取可预览线索（本地路径 / 远程 URL），拿不到返回 None。"""
    kind = ""
    for cls, name in _MEDIA_KINDS:
        if isinstance(comp, cls):
            kind = name
            break
    if not kind:
        return None
    path = ""
    url = ""
    try:
        raw_path = str(getattr(comp, "path", "") or "").strip()
    except Exception:
        raw_path = ""
    if raw_path and not raw_path.startswith(("http://", "https://", "base64://", "data:")):
        path = raw_path
    try:
        raw_file = str(
            getattr(comp, "file_" if kind == "file" else "file", "") or ""
        ).strip()
    except Exception:
        raw_file = ""
    if raw_file:
        if raw_file.startswith(("http://", "https://")):
            url = url or raw_file
        elif not raw_file.startswith(("base64://", "data:")):
            path = path or _local_path_from_ref(raw_file)
    try:
        raw_url = str(getattr(comp, "url", "") or "").strip()
    except Exception:
        raw_url = ""
    if raw_url.startswith(("http://", "https://")):
        url = url or raw_url
    if not path and not url:
        return None
    desc: dict[str, str] = {"kind": kind, "path": path, "url": url}
    if kind == "file":
        try:
            name = str(getattr(comp, "name", "") or "").strip()
        except Exception:
            name = ""
        if name:
            desc["name"] = name
    return desc


def _chain_media(chain, out: list[dict] | None = None, limit: int = 8) -> list[dict]:
    """取消息链里的媒体预览线索（递归节点 / 嵌套记录，最多 limit 条）。"""
    if out is None:
        out = []
    for comp in chain or ():
        if len(out) >= limit:
            break
        desc = _media_descriptor(comp)
        if desc:
            out.append(desc)
            if len(out) >= limit:
                break
        for attr in ("nodes", "content"):
            try:
                children = getattr(comp, attr, None)
            except Exception:
                children = None
            if isinstance(children, list):
                _chain_media(children, out, limit)
                if len(out) >= limit:
                    break
    return out


_TRACK_FORWARD_PREVIEW_NODES = 30
_TRACK_FORWARD_PREVIEW_TEXT = 500


def _preview_node_text(components) -> str:
    """把一条聊天记录节点里的组件压成一行可读文本（文字 + 媒体占位）。"""
    parts: list[str] = []
    for comp in components or ():
        if isinstance(comp, Plain):
            text = " ".join(str(getattr(comp, "text", "") or "").split())
            if text:
                parts.append(text)
        elif isinstance(comp, File):
            name = str(getattr(comp, "name", "") or "").strip()
            parts.append(f"[文件:{name}]" if name else "[文件]")
        else:
            parts.append(_component_summary(comp))
    text = " ".join(parts)
    if len(text) > _TRACK_FORWARD_PREVIEW_TEXT:
        text = text[:_TRACK_FORWARD_PREVIEW_TEXT] + "…"
    return text


def _chain_forward_preview(chain) -> dict | None:
    """提取聊天记录内部节点（发送者 + 文本摘要 + 媒体下标），供转发记录详情展开查看。

    每个节点里的 `media` 指向同一条转发记录 `media` 列表的下标；下标顺序与
    `_chain_media(chain)` 的遍历顺序一致，前端据此把媒体挂回各自消息下面。"""
    nodes: list[dict] = []
    truncated = False
    media_index = 0
    media_limit = 8

    def consume_media(comp) -> dict | None:
        nonlocal media_index
        if media_index >= media_limit:
            return None
        desc = _media_descriptor(comp)
        if not desc:
            return None
        entry = {"index": media_index, "kind": str(desc.get("kind") or "file")}
        media_index += 1
        return entry

    def add_node(node: Node) -> dict | None:
        nonlocal truncated
        if len(nodes) >= _TRACK_FORWARD_PREVIEW_NODES:
            truncated = True
            return None
        name = str(getattr(node, "name", "") or "").strip()
        if not name:
            name = str(getattr(node, "uin", "") or "").strip() or "未知发送者"
        entry = {
            "name": name[:60],
            "text": _preview_node_text(getattr(node, "content", None)),
            "media": [],
        }
        nodes.append(entry)
        return entry

    def walk(components, owner: dict | None) -> None:
        nonlocal truncated
        for comp in components or ():
            if isinstance(comp, Nodes):
                children = getattr(comp, "nodes", None)
                if isinstance(children, list):
                    walk(children, owner)
                content = getattr(comp, "content", None)
                if isinstance(content, list):
                    walk(content, owner)
                continue
            if isinstance(comp, Node):
                entry = add_node(comp)
                content = getattr(comp, "content", None)
                if isinstance(content, list):
                    walk(content, entry if entry is not None else owner)
                continue
            media = consume_media(comp)
            if media is not None and owner is not None:
                owner["media"].append(media)
            for attr in ("nodes", "content"):
                children = getattr(comp, attr, None)
                if isinstance(children, list):
                    walk(children, owner)

    walk(chain, None)
    if not nodes:
        return None
    return {"nodes": nodes, "truncated": truncated}


def _forward_record_preview(self, chain) -> dict | None:
    """按全局设置决定是否提取聊天记录内部预览（record_chat_preview，默认开启）。"""
    if not self._conf_bool("record_chat_preview", True):
        return None
    return _chain_forward_preview(chain)


def _normalize_media(media) -> list[dict]:
    """把媒体线索归一化成可 JSON 序列化的字典列表（去掉空项 / 未知字段）。"""
    out: list[dict] = []
    for item in media or ():
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        url = str(item.get("url") or "").strip()
        if not path and not url:
            continue
        desc = {
            "kind": str(item.get("kind") or "file"),
            "path": path,
            "url": url if url.startswith(("http://", "https://")) else "",
        }
        name = str(item.get("name") or "").strip()
        if name:
            desc["name"] = name
        out.append(desc)
        if len(out) >= 8:
            break
    return out


def _normalize_forward_preview(value) -> dict | None:
    """把落盘的聊天记录预览规整回可展示结构（防止旧 / 损坏数据）。"""
    if not isinstance(value, dict):
        return None
    raw_nodes = value.get("nodes")
    if not isinstance(raw_nodes, list):
        return None
    nodes: list[dict] = []
    for item in raw_nodes:
        if len(nodes) >= _TRACK_FORWARD_PREVIEW_NODES:
            break
        if not isinstance(item, dict):
            continue
        media: list[dict] = []
        raw_media = item.get("media")
        if isinstance(raw_media, list):
            for entry in raw_media:
                if not isinstance(entry, dict):
                    continue
                try:
                    index = int(entry.get("index"))
                except (TypeError, ValueError):
                    continue
                if index < 0:
                    continue
                media.append({"index": index, "kind": str(entry.get("kind") or "file")})
        nodes.append({
            "name": str(item.get("name") or "")[:60],
            "text": str(item.get("text") or "")[:_TRACK_FORWARD_PREVIEW_TEXT + 1],
            "media": media,
        })
    if not nodes:
        return None
    return {"nodes": nodes, "truncated": bool(value.get("truncated"))}


def _track_state(self) -> dict:
    """取转发记录容器（懒创建，供未跑 __init__ 的测试实例使用）。"""
    state = getattr(self, "_forward_track", None)
    if not isinstance(state, dict):
        state = {"records": [], "index": {}, "seq": 0, "sent": 0, "failed": 0}
        self._forward_track = state
    if not isinstance(state.get("index"), dict):
        state["index"] = {}
    return state


def _track_apply_status_count(state: dict, previous: str, status: str) -> None:
    """状态迁移时调整累计成功 / 失败计数（同一状态重复更新不重复计数）。"""
    if previous == status:
        return
    if previous == "sent":
        state["sent"] = max(0, int(state.get("sent") or 0) - 1)
    elif previous == "failed":
        state["failed"] = max(0, int(state.get("failed") or 0) - 1)
    if status == "sent":
        state["sent"] = int(state.get("sent") or 0) + 1
    elif status == "failed":
        state["failed"] = int(state.get("failed") or 0) + 1


def _track_forward(self, *, status: str, via: str = "", summary: str = "",
                   source: str = "", target: str = "", trace_id: str = "",
                   rule_key: str = "", rule_label: str = "", rule_name: str = "",
                   detail: str = "", key: str = "", digest_batch: str = "",
                   media=None, chat_preview: dict | None = None) -> dict:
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
    media_items = _normalize_media(media)
    record = state["index"].get(key) if key else None
    if record is not None:
        previous_status = str(record.get("status") or "")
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
        if trace_id:
            record["trace_id"] = trace_id
        if rule_key:
            record["rule_key"] = rule_key
        if rule_label:
            record["rule_label"] = rule_label
        if rule_name:
            record["rule_name"] = rule_name
        if digest_batch:
            record["digest_batch"] = digest_batch
        if chat_preview:
            record["forward_preview"] = chat_preview
        record["detail"] = str(detail or "")
        if media_items:
            record["media"] = media_items
        _track_apply_status_count(state, previous_status, status)
        _track_save(self)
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
        "trace_id": str(trace_id or ""),
        "rule_key": str(rule_key or ""),
        "rule_label": str(rule_label or ""),
        "rule_name": str(rule_name or ""),
        "detail": str(detail or ""),
        "key": key,
        "digest_batch": digest_batch,
        "media": media_items,
    }
    if chat_preview:
        record["forward_preview"] = chat_preview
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
    _track_save(self)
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
    previous_status = str(record.get("status") or "")
    record["status"] = status
    record["ts"] = time.time()
    record["detail"] = str(detail or "")
    _track_apply_status_count(state, previous_status, status)
    _track_save(self)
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


def _track_clear(self, status: str = "") -> int:
    """清空转发记录，返回丢弃的记录条数。

    status 为空 / all 时清空全部并复位本次运行统计；传 pending / sent / failed 时
    只清对应筛选（pending = queued / pooled）的记录，并按清掉的条数扣减累计成功 / 失败。
    """
    state = _track_state(self)
    if not status or status == "all":
        removed = len(state["records"])
        self._forward_track = {
            "records": [], "index": {}, "seq": state["seq"], "sent": 0, "failed": 0,
        }
        _track_save(self, force=True)
        return removed

    def matched(record: dict) -> bool:
        if status == "pending":
            return record.get("status") in ("queued", "pooled")
        return record.get("status") == status

    kept: list = []
    removed = 0
    removed_sent = 0
    removed_failed = 0
    for record in state["records"]:
        if isinstance(record, dict) and matched(record):
            removed += 1
            if record.get("status") == "sent":
                removed_sent += 1
            elif record.get("status") == "failed":
                removed_failed += 1
            key = record.get("key")
            if key and state["index"].get(key) is record:
                state["index"].pop(key, None)
        else:
            kept.append(record)
    state["records"] = kept
    if removed_sent:
        state["sent"] = max(0, int(state.get("sent") or 0) - removed_sent)
    if removed_failed:
        state["failed"] = max(0, int(state.get("failed") or 0) - removed_failed)
    _track_save(self, force=True)
    return removed


def _rule_label_for_key(self, rule_key: str) -> tuple[str, str]:
    """按规则标识查现行规则的 (展示编号, 备注名)；找不到返回 ("", "")。"""
    if not rule_key:
        return "", ""
    for idx, rule in enumerate(self.config.get("rules", []), start=1):
        if isinstance(rule, dict) and self._rule_key(rule) == rule_key:
            return f"#{idx}", str(rule.get("remark") or "").strip()
    return "", ""


# ----- 落盘与恢复（records.json） -----

def _track_save(self, *, force: bool = False) -> None:
    """把转发记录写盘（节流）；没到间隔就安排稍后强制补写，终止时调用方传 force。"""
    path = getattr(self, "records_file", None)
    if path is None:
        return
    now = time.monotonic()
    last = float(getattr(self, "_track_save_at", 0.0) or 0.0)
    if not force and now - last < _TRACK_SAVE_MIN_INTERVAL:
        _track_schedule_flush(self)
        return
    state = _track_state(self)
    try:
        file_path = Path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        save_json(file_path, {
            "records": state["records"],
            "seq": state["seq"],
            "sent": state["sent"],
            "failed": state["failed"],
        })
        self._track_save_at = now
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 写入转发记录失败：{e}")


def _track_schedule_flush(self) -> None:
    """节流跳过写盘后，安排一次延迟强制落盘（避免最后一条记录永远留在内存）。"""
    if getattr(self, "_track_flush_handle", None) is not None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    def _flush() -> None:
        self._track_flush_handle = None
        _track_save(self, force=True)

    try:
        self._track_flush_handle = loop.call_later(_TRACK_SAVE_MIN_INTERVAL, _flush)
    except Exception:
        self._track_flush_handle = None


def _track_load(self) -> int:
    """启动时从 records.json 恢复最近转发记录，返回恢复条数。"""
    path = getattr(self, "records_file", None)
    if path is None:
        return 0
    file_path = Path(path)
    try:
        if not file_path.exists():
            return 0
        data = load_json(file_path)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取转发记录失败（忽略旧记录）：{e}")
        return 0
    raw = data.get("records") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return 0
    records: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            rec_id = int(item.get("id") or 0)
            ts = float(item.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        status = str(item.get("status") or "")
        if status not in _TRACK_STATUSES:
            status = "sent"
        record = {
            "id": rec_id,
            "ts": ts,
            "status": status,
            "via": str(item.get("via") or ""),
            "summary": str(item.get("summary") or ""),
            "source": str(item.get("source") or ""),
            "target": str(item.get("target") or ""),
            "trace_id": str(item.get("trace_id") or ""),
            "rule_key": str(item.get("rule_key") or ""),
            "rule_label": str(item.get("rule_label") or ""),
            "rule_name": str(item.get("rule_name") or ""),
            "detail": str(item.get("detail") or ""),
            "key": str(item.get("key") or ""),
            "media": _normalize_media(item.get("media")),
        }
        digest_batch = str(item.get("digest_batch") or "")
        if digest_batch:
            record["digest_batch"] = digest_batch
        preview = _normalize_forward_preview(item.get("forward_preview"))
        if preview:
            record["forward_preview"] = preview
        records.append(record)
    records = records[-_TRACK_MAX_RECORDS:]
    index: dict = {}
    max_id = 0
    for record in records:
        if record["id"] > max_id:
            max_id = record["id"]
        if record["key"]:
            index[record["key"]] = record
    seq = max_id
    if isinstance(data, dict):
        try:
            seq = max(seq, int(data.get("seq") or 0))
        except (TypeError, ValueError):
            pass
    sent = max(0, int(data.get("sent") or 0)) if isinstance(data, dict) else 0
    failed = max(0, int(data.get("failed") or 0)) if isinstance(data, dict) else 0
    repaired = False
    max_possible = max(seq, len(records))
    if sent + failed > max_possible:
        # 旧版每次重试都会把 failed 再 +1，可能出现远超总记录数的累计值；
        # 能确定的只有当前保留记录里的失败条数，按它修复掉历史膨胀。
        failed_in_buffer = sum(1 for record in records if record["status"] == "failed")
        logger.warning(
            f"⚠️ [astrbot_plugin_msg_forward_cc] 转发记录累计失败数异常（{failed}，"
            f"总记录 {max_possible}），已修复为当前保留的失败记录数 {failed_in_buffer}"
        )
        failed = failed_in_buffer
        repaired = True
    if sent > max_possible:
        sent = sum(1 for record in records if record["status"] == "sent")
        repaired = True
    self._forward_track = {
        "records": records,
        "index": index,
        "seq": seq,
        "sent": sent,
        "failed": failed,
    }
    if repaired:
        _track_save(self, force=True)
    if records:
        logger.info(f"✅ [astrbot_plugin_msg_forward_cc] 已从磁盘恢复 {len(records)} 条转发记录")
    return len(records)
