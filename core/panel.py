"""WebUI 转发面板的后端：状态汇总、转发记录查询与操作分发。

由 `MsgForward.__init__` 调 `_register_view_apis` 注册为插件 Web API（路由统一带
`/astrbot_plugin_msg_forward_cc` 前缀）；旧版 AstrBot 没有 `register_web_api` 时
直接跳过，不影响插件其余功能。视图传来的参数一律不可信，这里按编号范围、动作
白名单与类型逐一校验。只读接口不缓存，前端轮询即可拿到最新状态。
"""
from __future__ import annotations

import copy
import time

from astrbot.api import logger

from ..domain.constants import (
    _CONTENT_TYPE_ALIASES,
    _DIGEST_MAX_MINUTES,
    _DIGEST_MIN_MINUTES,
    _PANEL_PENDING_PREVIEW,
    _PANEL_RECORDS_MAX,
    _PANEL_UMO_ALIAS_TTL,
    CONTENT_TYPES,
)
from .config import _normalize_daily_at
from .content import _content_types_for, _digest_types_for
from .digest import (
    _digest_clear,
    _digest_flush,
    _digest_flush_all,
    _digest_pool_item_delete,
    _digest_pool_item_reorder,
    _digest_pools,
    _digest_save,
    _digest_total_count,
)
from .filters import _unwrap_sender_entries
from .queue import (
    _clear_queue_now,
    _queue_item_delete,
    _queue_reorder_bucket,
    _start_queue_flush,
)
from .tracker import (
    _chain_summary,
    _rule_label_for_key,
    _track_clear,
    _track_mark,
    _track_records,
    _track_stats,
)

_PLUGIN_NAME = "astrbot_plugin_msg_forward_cc"

# AstrBot 的 UMO 消息类型只有这两种（群聊 / 私聊），面板建规则时按它校验
_UMO_MESSAGE_TYPES = ("GroupMessage", "FriendMessage")

# 面板把 UMO 解析成块时用的消息类型标签（兼容大小写 / 短形态）
_UMO_TYPE_LABELS = {
    "GroupMessage": "群聊",
    "FriendMessage": "私聊",
    "group": "群聊",
    "private": "私聊",
    "friend": "私聊",
}


class PanelActionError(ValueError):
    """面板操作的用户可见错误（参数不合法 / 规则不存在），按 400 返回给前端。"""


# ----- 只读状态 -----

def _rule_rows(self) -> list[dict]:
    """把配置里的规则整理成面板展示用的结构（编号与 /mf list 一致，1-based）。"""
    rows: list[dict] = []
    config = self.config
    for idx, rule in enumerate(config.get("rules", []), start=1):
        if not isinstance(rule, dict):
            continue
        allowed = _content_types_for(rule, config)
        queue_interval = self._queue_interval_for(rule)
        digest_minutes = self._digest_interval_for(rule)
        digest_daily = self._digest_daily_at_for(rule)
        digest_active = digest_minutes > 0 or bool(digest_daily)
        digest_types = _digest_types_for(rule, allowed) if digest_active else set()
        rows.append({
            "id": idx,
            "remark": str(rule.get("remark") or "").strip(),
            "name": self._rule_name(rule),
            "sources": self._umo_list(rule, "source_umo"),
            "targets": self._umo_list(rule, "target_umo"),
            "enabled": bool(rule.get("enabled", True)),
            "hide_header": bool(rule.get("hide_header", False)),
            "cooldown": self._cooldown_for(rule),
            "forward_mode": "digest" if digest_active else ("queue" if queue_interval > 0 else "direct"),
            "queue_interval": queue_interval,
            "queue_max": self._rule_queue_max_size(rule),
            "queue_backlog": self._queued_count_for_rule(self._rule_key(rule)),
            "digest_minutes": digest_minutes,
            "digest_daily_at": digest_daily,
            "digest_also_send": self._digest_also_send(rule),
            "digest_preserve_forward": self._rule_digest_preserve_forward(rule),
            "digest_has_types": bool(rule.get("digest_content_types")),
            "digest_content_types": [
                CONTENT_TYPES[k] for k in CONTENT_TYPES if k in digest_types
            ],
            "content_types": [
                CONTENT_TYPES[k] for k in CONTENT_TYPES if k in allowed
            ],
            "content_types_keys": [
                k for k in CONTENT_TYPES if k in allowed
            ],
            "content_types_custom": bool(self._rule_content_types_raw(rule)),
            "at_lookup": bool(self._should_at_lookup(rule)),
            "sender_filter_mode": str(rule.get("sender_filter_mode") or "inherit"),
            "sender_filter_list": _unwrap_sender_entries(rule.get("sender_filter_list")),
            "use_proxy": bool(rule.get("use_proxy", False)),
        })
    return rows


def _queue_entries(self, limit: int = _PANEL_PENDING_PREVIEW) -> list[dict]:
    """发送队列里尚未发出的条目（只读窥视桶内队列，不取走条目）。

    带 uid / rule_key 供面板删除与拖动排序；rule_label / rule_name 优先取现行规则
    的编号与备注（改过备注 / 重排规则后不只显示旧快照）。"""
    out: list[dict] = []
    buckets = getattr(self, "_rule_queues", None)
    if not isinstance(buckets, dict):
        return out
    now = time.monotonic()
    for rule_key, q in list(buckets.items()):
        key = str(rule_key or "")
        cur_label, cur_name = _rule_label_for_key(self, key)
        for item in list(getattr(q, "_queue", []) or []):
            if not isinstance(item, dict):
                continue
            result = item.get("result")
            chain = getattr(result, "chain", None) or item.get("sanitized_chain") or []
            if self._queue_pacing_mode() == "per_message":
                due = float(item.get("due_at") or 0.0)
            else:
                due = float(self._rule_next_send.get(key, 0.0) or 0.0)
            out.append({
                "uid": str(item.get("uid") or ""),
                "rule_key": key,
                "rule_label": cur_label or str(item.get("rule_label") or ""),
                "rule_name": cur_name or str(item.get("rule_name") or ""),
                "target": str(item.get("target") or ""),
                "summary": _chain_summary(chain),
                "interval": int(item.get("interval") or 0),
                "native": bool(item.get("native_forward")),
                "due_in": max(0, int(round(due - now))) if due > 0 else 0,
            })
            if len(out) >= limit:
                return out
    return out


def _queue_state(self) -> dict:
    retention = int(self._conf_get("queue_media_retention_hours", 0) or 0)
    if retention <= 0:
        retention = 24
    return {
        "enabled": bool(self._conf_get("queue_enabled", True)),
        "paused": bool(getattr(self, "_queue_paused", False)),
        "default_interval": int(self._conf_get("default_queue_interval_seconds", 0) or 0),
        "max_size": int(self._conf_get("queue_max_size", 0) or 0),
        "retention_hours": retention,
        "localize_mode": self._queue_localize_mode(),
        "localize_label": self._queue_localize_label(),
        "pacing_mode": self._queue_pacing_mode(),
        "pacing_label": self._queue_pacing_label(),
        "batch_targets": self._queue_batch_targets(),
        "batch_label": self._queue_batch_label(),
        "pending": self._queue_total_size(),
        "entries": _queue_entries(self),
    }


def _digest_pool_rows(self) -> list[dict]:
    """定时汇总池列表（按下次发送时刻排序），附池内每条待发消息（供面板删除 / 拖动排序）。"""
    rows: list[dict] = []
    for key, pool in _digest_pools(self).items():
        if not isinstance(pool, dict):
            continue
        items = [it for it in (pool.get("items") or ()) if isinstance(it, dict)]
        rule_key = str(pool.get("rule_key") or "")
        cur_label, cur_name = _rule_label_for_key(self, rule_key)
        rows.append({
            "key": str(key),
            "rule_label": cur_label or str(pool.get("rule_label") or ""),
            "rule_name": cur_name or str(pool.get("rule_name") or ""),
            "target": str(pool.get("target") or ""),
            "count": len(items),
            "due_at": float(pool.get("due_at") or 0.0),
            "interval_minutes": int(pool.get("interval_minutes") or 0),
            "daily_at": str(pool.get("daily_at") or ""),
            "preserve_forward": bool(pool.get("preserve_forward")),
            "also_send": bool(pool.get("also_send")),
            "sources": sorted({
                str(it.get("source_umo") or "") for it in items if it.get("source_umo")
            }),
            "items": [
                {
                    "uid": str(it.get("uid") or ""),
                    "ts": float(it.get("ts") or 0.0),
                    "source_umo": str(it.get("source_umo") or ""),
                    "sender_name": str(it.get("sender_name") or ""),
                    "summary": _chain_summary(it.get("chain") or []),
                    "has_media": bool(it.get("has_media")),
                }
                for it in items
            ],
        })
    rows.sort(key=lambda row: row["due_at"] or 0.0)
    return rows


def _digest_state(self) -> dict:
    return {
        "enabled": bool(self._conf_get("digest_enabled", True)),
        "default_minutes": int(self._conf_get("default_digest_interval_minutes", 0) or 0),
        "min_count": self._digest_merge_min_count(),
        "summary_mode": self._digest_summary_mode(),
        "summary_label": self._digest_summary_mode_label(),
        "pending": _digest_total_count(self),
        "pools": _digest_pool_rows(self),
    }


def _panel_stats(self) -> dict:
    rules = [r for r in self.config.get("rules", []) if isinstance(r, dict)]
    track = _track_stats(self)
    return {
        "rules_total": len(rules),
        "rules_enabled": sum(1 for r in rules if r.get("enabled", True)),
        "queue_pending": self._queue_total_size(),
        "queue_paused": bool(getattr(self, "_queue_paused", False)),
        "digest_pending": _digest_total_count(self),
        "sent": track["sent"],
        "failed": track["failed"],
        "track_pending": track["pending"],
    }


def _panel_state(self) -> dict:
    """面板一次轮询所需的全部状态：统计 + 规则 + 发送队列 + 定时汇总池。"""
    return {
        "generated_at": time.time(),
        "stats": _panel_stats(self),
        "rules": _rule_rows(self),
        "queue": _queue_state(self),
        "digest": _digest_state(self),
        "content_types": [{"key": key, "label": label} for key, label in CONTENT_TYPES.items()],
        "default_content_types_keys": [
            key for key in CONTENT_TYPES if key in _content_types_for({}, self.config)
        ],
    }


# ----- UMO 解析与群名称（与 AstrBot /data/trace 同源） -----

def _parse_umo(umo: str) -> dict:
    """把 `平台:消息类型:会话ID` 拆成展示字段；不合法时尽量兜底保留原串。"""
    raw = str(umo or "")
    parts = raw.split(":", 2)
    platform = parts[0] if len(parts) >= 1 and parts[0] else "unknown"
    message_type = parts[1] if len(parts) >= 2 and parts[1] else "unknown"
    session_id = parts[2] if len(parts) >= 3 else raw
    return {
        "umo": raw,
        "platform": platform,
        "message_type": message_type,
        "message_type_label": _UMO_TYPE_LABELS.get(message_type, message_type or "未知"),
        "session_id": session_id,
    }


def _platform_label_map(self) -> dict[str, str]:
    """读配置 platform_names（原始平台名=显示名），与来源信息头同一套口径。"""
    raw = self._conf_get("platform_names", []) or []
    if not raw and isinstance(self.config.get("platform_name_map"), dict):
        raw = [f"{k}={v}" for k, v in self.config["platform_name_map"].items()]
    labels: dict[str, str] = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and "=" in item:
                key, _, value = item.partition("=")
                if key.strip():
                    labels[key.strip()] = value.strip()
    return labels


async def _umo_info_map(self, umos) -> dict:
    """UMO → 展示信息（解析后的平台 / 类型 / 会话 ID + AstrBot 会话别名群名称）。

    别名取自 AstrBot 自己的数据库表（`context.get_db().get_umo_aliases`，与
    /data/trace 会话别名同源）：auto_name 是入站消息带回的群名 / 对方昵称，
    user_alias 是用户在 AstrBot 里设的自定义别名。查库失败或旧版没有该能力时
    降级为只剩解析结果（面板显示会话 ID），不影响页面其余内容。
    带 TTL 缓存，避免 4 秒轮询每次都查库。"""
    wanted = sorted({str(u) for u in umos if u})
    if not wanted:
        return {}
    now = time.monotonic()
    cache = getattr(self, "_panel_umo_cache", None)
    stamp = float(getattr(self, "_panel_umo_cache_at", 0.0) or 0.0)
    fresh = isinstance(cache, dict) and (now - stamp) <= _PANEL_UMO_ALIAS_TTL
    if not fresh or not set(wanted) <= set(cache):
        aliases = []
        try:
            getter = getattr(self.context, "get_db", None)
            db = getter() if callable(getter) else None
            fetch = getattr(db, "get_umo_aliases", None) if db is not None else None
            if callable(fetch):
                aliases = await fetch(wanted) or []
        except Exception as e:
            if not getattr(self, "_panel_umo_warned", False):
                self._panel_umo_warned = True
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 读取会话名称失败（面板将以会话 ID 显示）：{e}"
                )
            aliases = []
        alias_by_umo = {}
        for alias in aliases:
            umo = str(getattr(alias, "umo", "") or "")
            if umo:
                alias_by_umo[umo] = alias
        labels = _platform_label_map(self)
        cache = {}
        for umo in wanted:
            info = _parse_umo(umo)
            info["platform_label"] = labels.get(info["platform"], info["platform"])
            alias = alias_by_umo.get(umo)
            auto_name = str(getattr(alias, "auto_name", "") or "").strip() if alias else ""
            user_alias = str(getattr(alias, "user_alias", "") or "").strip() if alias else ""
            info["auto_name"] = auto_name
            info["user_alias"] = user_alias
            info["display_name"] = user_alias or auto_name
            cache[umo] = info
        self._panel_umo_cache = cache
        self._panel_umo_cache_at = now
    return {umo: cache[umo] for umo in wanted if isinstance(cache, dict) and umo in cache}


def _state_umos(state: dict) -> list[str]:
    """面板状态里出现过的全部 UMO（规则来源 / 目标、待发条目、汇总池目标与来源）。"""
    umos: set[str] = set()
    for rule in state.get("rules") or []:
        if isinstance(rule, dict):
            umos.update(str(u) for u in (rule.get("sources") or []) if u)
            umos.update(str(u) for u in (rule.get("targets") or []) if u)
    queue = state.get("queue") or {}
    for entry in queue.get("entries") or []:
        if isinstance(entry, dict) and entry.get("target"):
            umos.add(str(entry["target"]))
    digest = state.get("digest") or {}
    for pool in digest.get("pools") or []:
        if not isinstance(pool, dict):
            continue
        if pool.get("target"):
            umos.add(str(pool["target"]))
        umos.update(str(u) for u in (pool.get("sources") or []) if u)
    return sorted(umos)


def _records_umos(records: list[dict]) -> list[str]:
    """转发记录里出现过的来源 / 目标 UMO。"""
    umos: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        for field in ("source", "target"):
            value = str(record.get(field) or "").strip()
            if value:
                umos.add(value)
    return sorted(umos)


# ----- 操作分发 -----

def _parse_int(raw, default: int, lo: int, hi: int) -> int:
    """把视图传来的数值参数钳制到 [lo, hi]；非法值回落默认值。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _save_config(self) -> None:
    """保存插件配置（AstrBotConfig 提供 save_config；测试夹具的普通 dict 没有）。"""
    save = getattr(self.config, "save_config", None)
    if callable(save):
        save()


def _require_rule(self, raw) -> tuple[list, int, dict]:
    """按编号取规则（1-based，与 /mf list 一致），返回 (规则副本列表, 下标, 规则 dict)。"""
    try:
        rid = int(raw)
    except (TypeError, ValueError):
        raise PanelActionError("规则编号不合法")
    rules = list(self.config.get("rules", []))
    if rid < 1 or rid > len(rules) or not isinstance(rules[rid - 1], dict):
        raise PanelActionError(f"规则 #{raw} 不存在")
    return rules, rid - 1, rules[rid - 1]


def _split_umos(raw) -> list[str]:
    """把面板传来的会话列表（多行文本或列表）拆成去重后的 UMO 列表。"""
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw]
    else:
        items = [line.strip() for line in str(raw or "").splitlines()]
    seen: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return seen


def _validate_umo(text: str) -> None:
    """校验 UMO 形态：平台名:消息类型:会话ID（消息类型只认群聊 / 私聊）。"""
    parts = text.split(":", 2)
    if len(parts) != 3 or not all(part.strip() for part in parts):
        raise PanelActionError(f"UMO 格式应为「平台名:消息类型:会话ID」，收到：{text}")
    if parts[1].strip() not in _UMO_MESSAGE_TYPES:
        raise PanelActionError(
            f"消息类型需为 GroupMessage 或 FriendMessage，收到：{text}"
        )


def _act_rule_add(self, body: dict) -> str:
    sources = _split_umos(body.get("sources"))
    targets = _split_umos(body.get("targets"))
    if not sources:
        raise PanelActionError("请至少填写一个来源会话（每行一条 UMO）")
    if not targets:
        raise PanelActionError("请至少填写一个目标会话（每行一条 UMO）")
    for umo in [*sources, *targets]:
        _validate_umo(umo)
    remark = str(body.get("remark") or "").strip()
    if len(remark) > 60:
        raise PanelActionError("备注最长 60 个字符")
    idx = self._add_rule(
        "\n".join(sources), "\n".join(targets), bool(body.get("hide_header"))
    )
    if remark:
        rules = list(self.config.get("rules", []))
        if 0 < idx <= len(rules) and isinstance(rules[idx - 1], dict):
            rules[idx - 1]["remark"] = remark
            self.config["rules"] = rules
            _save_config(self)
    return f"✅ 已新建规则 #{idx}（{remark or f'{len(sources)} 个来源 → {len(targets)} 个目标'}）"


def _act_rule_toggle(self, body: dict) -> str:
    rules, idx, rule = _require_rule(self, body.get("id"))
    rule["enabled"] = bool(body.get("enabled")) if "enabled" in body else not bool(rule.get("enabled", True))
    self.config["rules"] = rules
    _save_config(self)
    state_text = "启用" if rule["enabled"] else "停用"
    return f"✅ 规则 #{idx + 1}（{self._rule_name(rule)}）已{state_text}"


def _act_rule_hide_header(self, body: dict) -> str:
    rules, idx, rule = _require_rule(self, body.get("id"))
    if "hide_header" in body:
        rule["hide_header"] = bool(body.get("hide_header"))
    else:
        rule["hide_header"] = not bool(rule.get("hide_header", False))
    self.config["rules"] = rules
    _save_config(self)
    state_text = "隐藏" if rule["hide_header"] else "显示"
    return f"✅ 规则 #{idx + 1}（{self._rule_name(rule)}）来源信息头已{state_text}"


def _act_rule_remark(self, body: dict) -> str:
    rules, idx, rule = _require_rule(self, body.get("id"))
    remark = str(body.get("remark") or "").strip()
    if len(remark) > 60:
        raise PanelActionError("备注最长 60 个字符")
    if remark:
        rule["remark"] = remark
    else:
        rule.pop("remark", None)
    self.config["rules"] = rules
    _save_config(self)
    if remark:
        return f"✅ 规则 #{idx + 1} 备注已设为：{remark}"
    return f"✅ 规则 #{idx + 1} 备注已清除（恢复为默认显示）"


def _act_rule_delete(self, body: dict) -> str:
    rules, idx, _rule = _require_rule(self, body.get("id"))
    removed = rules.pop(idx)
    self.config["rules"] = rules
    _save_config(self)
    # 规则没了，它攒下的待汇总消息不该继续发给已删除的目标：按现行规则校对一次
    merged, dropped = self._digest_reconcile_pools()
    tail = ""
    if dropped:
        tail = f"；其待汇总的 {dropped} 条消息已一并丢弃"
    elif merged:
        tail = "；其待汇总消息已并入同来源规则的汇总池"
    return f"🗑️ 已删除规则 #{idx + 1}（{self._rule_name(removed)}）{tail}"


def _act_rule_reorder(self, body: dict) -> str:
    """按拖动后的顺序重排规则列表（`order` 是 1-based 规则编号的完整排列）。"""
    rules = list(self.config.get("rules", []))
    raw_order = body.get("order")
    if not isinstance(raw_order, list):
        raise PanelActionError("缺少规则顺序")
    try:
        order = [int(x) for x in raw_order]
    except (TypeError, ValueError):
        raise PanelActionError("规则顺序不合法")
    if sorted(order) != list(range(1, len(rules) + 1)):
        raise PanelActionError("规则顺序与当前规则不匹配，请刷新后重试")
    if order == list(range(1, len(rules) + 1)):
        return "规则顺序未变化"
    self.config["rules"] = [rules[i - 1] for i in order]
    _save_config(self)
    # 汇总池里存的规则编号快照跟着新顺序走（规则标识由来源/目标派生，顺序不影响它）
    changed = False
    for pool in _digest_pools(self).values():
        if not isinstance(pool, dict):
            continue
        label, name = _rule_label_for_key(self, str(pool.get("rule_key") or ""))
        if label and pool.get("rule_label") != label:
            pool["rule_label"] = label
            changed = True
        if name and pool.get("rule_name") != name:
            pool["rule_name"] = name
            changed = True
    if changed:
        _digest_save(self, force=True)
    return f"✅ 规则顺序已更新（共 {len(rules)} 条）"


def _act_rule_duplicate(self, body: dict) -> str:
    """复制一条规则为新规则（追加到列表末尾，配置原样带过去）。"""
    rules, idx, rule = _require_rule(self, body.get("id"))
    new_rule = copy.deepcopy(rule)
    base_remark = str(rule.get("remark") or "").strip()
    new_remark = f"{base_remark} 副本" if base_remark else f"规则 #{len(rules) + 1} 副本"
    new_rule["remark"] = new_remark[:60]
    rules.append(new_rule)
    self.config["rules"] = rules
    _save_config(self)
    new_id = len(rules)
    return f"✅ 已复制规则 #{idx + 1} 为 #{new_id}（{new_rule['remark']}）"


def _act_rule_set_source(self, body: dict) -> str:
    """把规则改挂到另一组来源会话（节点图里把出口节点拖到另一个来源节点）。"""
    rules, idx, rule = _require_rule(self, body.get("id"))
    sources = _split_umos(body.get("sources"))
    if not sources:
        raise PanelActionError("来源会话不能为空")
    for umo in sources:
        _validate_umo(umo)
    rule["source_umo"] = "\n".join(sources)
    self.config["rules"] = rules
    _save_config(self)
    # 规则的稳定标识由来源/目标派生，改来源后旧汇总池要按现行规则校对一次
    merged, dropped = self._digest_reconcile_pools()
    tail = ""
    if dropped:
        tail = f"；其待汇总的 {dropped} 条消息已丢弃"
    elif merged:
        tail = "；其待汇总消息已并回对应汇总池"
    return f"✅ 规则 #{idx + 1}（{self._rule_name(rule)}）来源已更新{tail}"


def _act_rule_quick_update(self, body: dict) -> str:
    """节点图编辑器的快捷修改：启停 / 隐藏来源头 / 目标会话 / 内容类型 / 转发方式与池子。"""
    rules, idx, rule = _require_rule(self, body.get("id"))
    if "enabled" in body:
        rule["enabled"] = bool(body.get("enabled"))
    if "hide_header" in body:
        rule["hide_header"] = bool(body.get("hide_header"))
    changed_key = False
    if "targets" in body:
        targets = _split_umos(body.get("targets"))
        if not targets:
            raise PanelActionError("目标会话不能为空")
        for umo in targets:
            _validate_umo(umo)
        if targets != self._umo_list(rule, "target_umo"):
            rule["target_umo"] = "\n".join(targets)
            changed_key = True
    remark = body.get("remark")
    if remark is not None:
        remark = str(remark).strip()
        if len(remark) > 60:
            raise PanelActionError("备注最长 60 个字符")
        if remark:
            rule["remark"] = remark
        else:
            rule.pop("remark", None)
    if "content_types" in body:
        raw_ct = body.get("content_types")
        if raw_ct in (None, "", "inherit", "default", []):
            rule.pop("content_types", None)
        else:
            if isinstance(raw_ct, str):
                raw_ct = [x for x in raw_ct.split(",") if x.strip()]
            if not isinstance(raw_ct, list):
                raise PanelActionError("内容类型格式不合法")
            keys = set()
            for item in raw_ct:
                key = _CONTENT_TYPE_ALIASES.get(str(item).strip().lower())
                if key is None:
                    raise PanelActionError(f"未知的内容类型：{item}")
                keys.add(key)
            if not keys:
                rule.pop("content_types", None)
            else:
                rule["content_types"] = [k for k in CONTENT_TYPES if k in keys]

    mode = str(body.get("mode") or "").strip().lower()
    if mode:
        if mode not in ("direct", "queue", "digest"):
            raise PanelActionError("转发方式只能是 立即转发 / 发送队列 / 定时汇总")
        if mode == "direct":
            rule["queue_interval_seconds"] = 0
            rule["digest_interval_minutes"] = 0
            rule.pop("digest_daily_at", None)
            rule.pop("digest_also_send", None)
        elif mode == "queue":
            try:
                interval = int(body.get("queue_interval_seconds") or 0)
            except (TypeError, ValueError):
                raise PanelActionError("发送队列间隔必须是整数（秒）")
            if interval <= 0:
                raise PanelActionError("发送队列间隔需大于 0 秒")
            rule["queue_interval_seconds"] = max(1, min(interval, 86400))
            rule["digest_interval_minutes"] = 0
            rule.pop("digest_daily_at", None)
            rule.pop("digest_also_send", None)
        else:
            try:
                minutes = int(body.get("digest_interval_minutes") or 0)
            except (TypeError, ValueError):
                raise PanelActionError("汇总周期必须是整数（分钟）")
            raw_daily = str(body.get("digest_daily_at") or "").strip()
            daily = _normalize_daily_at(raw_daily)
            if raw_daily and not daily:
                raise PanelActionError("每日定点时间格式应为 HH:MM（例如 23:00）")
            if minutes <= 0 and not daily:
                raise PanelActionError("汇总周期需大于 0 分钟，或填写每日定点时间")
            if minutes > 0:
                minutes = max(min(minutes, _DIGEST_MAX_MINUTES), _DIGEST_MIN_MINUTES)
            rule["queue_interval_seconds"] = 0
            rule["digest_interval_minutes"] = minutes if minutes > 0 else 0
            if daily:
                rule["digest_daily_at"] = daily
            else:
                rule.pop("digest_daily_at", None)
            if "digest_also_send" in body:
                rule["digest_also_send"] = bool(body.get("digest_also_send"))
            else:
                rule.pop("digest_also_send", None)

    self.config["rules"] = rules
    _save_config(self)
    tail = ""
    if changed_key:
        merged, dropped = self._digest_reconcile_pools()
        if dropped:
            tail = f"；旧汇总池的 {dropped} 条消息已丢弃"
        elif merged:
            tail = "；旧汇总池消息已并回对应汇总池"
    return f"✅ 规则 #{idx + 1}（{self._rule_name(rule)}）已更新{tail}"


def _act_queue_item_delete(self, body: dict) -> str:
    uid = str(body.get("uid") or "")
    if not uid:
        raise PanelActionError("缺少消息标识")
    if not _queue_item_delete(self, uid):
        raise PanelActionError("该消息已不在发送队列中（可能已发出或已清空）")
    _track_mark(self, f"q:{uid}", status="failed", detail="从面板删除，未发送")
    return "🗑️ 已从发送队列移除该消息"


def _act_queue_item_reorder(self, body: dict) -> str:
    rule_key = str(body.get("rule_key") or "")
    raw_order = body.get("order")
    if not rule_key or not isinstance(raw_order, list):
        raise PanelActionError("缺少队列排序参数")
    try:
        changed = _queue_reorder_bucket(self, rule_key, [str(u) for u in raw_order])
    except ValueError as e:
        raise PanelActionError(str(e))
    if not changed:
        raise PanelActionError("该队列已不存在或已清空，请刷新后重试")
    return "✅ 队列顺序已更新"


def _act_digest_item_delete(self, body: dict) -> str:
    pool_key = str(body.get("pool") or "")
    uid = str(body.get("uid") or "")
    if not pool_key or not uid:
        raise PanelActionError("缺少汇总池或消息标识")
    try:
        removed = _digest_pool_item_delete(self, pool_key, uid)
    except ValueError as e:
        raise PanelActionError(str(e))
    if not removed:
        raise PanelActionError("该消息已不在汇总池中（可能已发送或已清空）")
    return "🗑️ 已从汇总池移除该消息"


def _act_digest_item_reorder(self, body: dict) -> str:
    pool_key = str(body.get("pool") or "")
    raw_order = body.get("order")
    if not pool_key or not isinstance(raw_order, list):
        raise PanelActionError("缺少汇总池排序参数")
    try:
        changed = _digest_pool_item_reorder(self, pool_key, [str(u) for u in raw_order])
    except ValueError as e:
        raise PanelActionError(str(e))
    if not changed:
        raise PanelActionError("该汇总池已不存在或已清空，请刷新后重试")
    return "✅ 汇总池顺序已更新"


def _act_queue_toggle(self, body: dict) -> str:
    """切换发送队列总开关（queue_enabled）：关闭后所有规则立即转发。"""
    enabled = (
        bool(body.get("enabled")) if "enabled" in body
        else not bool(self._conf_get("queue_enabled", True))
    )
    self._conf_set("queue_enabled", enabled)
    _save_config(self)
    return f"✅ 发送队列总开关已{'启用' if enabled else '停用'}"


def _act_digest_toggle(self, body: dict) -> str:
    """切换定时汇总总开关（digest_enabled）：关闭后所有规则按普通流程转发。"""
    enabled = (
        bool(body.get("enabled")) if "enabled" in body
        else not bool(self._conf_get("digest_enabled", True))
    )
    self._conf_set("digest_enabled", enabled)
    _save_config(self)
    return f"✅ 定时汇总总开关已{'启用' if enabled else '停用'}"


def _act_queue_pause(self) -> str:
    if getattr(self, "_queue_paused", False):
        return "⏸️ 发送队列已处于暂停状态"
    self._queue_paused = True
    return f"⏸️ 发送队列已暂停（当前积压 {self._queue_total_size()} 条暂不发送）"


def _act_queue_resume(self) -> str:
    if not getattr(self, "_queue_paused", False):
        return "▶️ 发送队列未处于暂停状态"
    self._queue_paused = False
    # 唤醒 worker：它可能正睡在等待条目的唤醒事件上
    self._queue_wake.set()
    return f"▶️ 发送队列已恢复（继续发送积压的 {self._queue_total_size()} 条消息）"


def _act_queue_clear(self) -> str:
    n, cache_deleted = _clear_queue_now(self)
    msg = f"🗑️ 已清空发送队列（丢弃 {n} 条积压消息）"
    if cache_deleted is not None:
        msg += f"\n🧹 已清理 {cache_deleted} 个队列媒体缓存文件"
    return msg


def _act_queue_flush(self) -> str:
    n = _start_queue_flush(self)
    if n <= 0:
        return "📭 发送队列当前没有积压，无需发送"
    return f"📤 已触发立即排空：共 {n} 条积压消息将绕过间隔节流逐条发出"


async def _act_digest_flush(self) -> str:
    total = _digest_total_count(self)
    if total <= 0:
        return "📭 当前没有攒下的消息，无需发送"
    done, skipped = await _digest_flush_all(self)
    rest = _digest_total_count(self)
    lines = [f"📤 已立即发送 {done} 个汇总池（共 {total} 条消息入队发送）"]
    if skipped:
        lines.append(f"  ⏳ {skipped} 个池子正在发送中，已跳过（稍后自动完成）")
    if rest:
        lines.append(f"  ⚠️ 仍有 {rest} 条未发出（发送失败，保留到下一轮重试）")
    return "\n".join(lines)


async def _act_digest_flush_pool(self, body: dict) -> str:
    key = str(body.get("key") or "")
    pools = _digest_pools(self)
    if key not in pools:
        raise PanelActionError("该汇总池已不存在（可能已发送或已清空）")
    inflight = getattr(self, "_digest_inflight", None)
    if isinstance(inflight, set):
        if key in inflight:
            return "⏳ 该汇总池正在发送中，请稍候"
        inflight.add(key)
    try:
        ok = await _digest_flush(self, key)
    finally:
        if isinstance(inflight, set):
            inflight.discard(key)
    if ok:
        return "📤 该汇总池已立即发送"
    return "⚠️ 该汇总池有消息未发出，已保留在池中等待重试"


def _act_digest_clear(self) -> str:
    n = _digest_clear(self)
    return f"🗑️ 已清空定时汇总池（丢弃 {n} 条待发消息）"


def _act_records_clear(self) -> str:
    n = _track_clear(self)
    return f"🗑️ 已清空转发记录（{n} 条）"


async def _dispatch_action(self, action: str, body: dict) -> str:
    """按动作名分派面板操作（写操作只接受这一份白名单，其余一律拒绝）。"""
    if action == "rule_add":
        return _act_rule_add(self, body)
    if action == "rule_toggle":
        return _act_rule_toggle(self, body)
    if action == "rule_hide_header":
        return _act_rule_hide_header(self, body)
    if action == "rule_remark":
        return _act_rule_remark(self, body)
    if action == "rule_delete":
        return _act_rule_delete(self, body)
    if action == "rule_reorder":
        return _act_rule_reorder(self, body)
    if action == "rule_duplicate":
        return _act_rule_duplicate(self, body)
    if action == "rule_set_source":
        return _act_rule_set_source(self, body)
    if action == "rule_quick_update":
        return _act_rule_quick_update(self, body)
    if action == "queue_toggle":
        return _act_queue_toggle(self, body)
    if action == "queue_item_delete":
        return _act_queue_item_delete(self, body)
    if action == "queue_item_reorder":
        return _act_queue_item_reorder(self, body)
    if action == "digest_toggle":
        return _act_digest_toggle(self, body)
    if action == "digest_item_delete":
        return _act_digest_item_delete(self, body)
    if action == "digest_item_reorder":
        return _act_digest_item_reorder(self, body)
    if action == "queue_pause":
        return _act_queue_pause(self)
    if action == "queue_resume":
        return _act_queue_resume(self)
    if action == "queue_clear":
        return _act_queue_clear(self)
    if action == "queue_flush":
        return _act_queue_flush(self)
    if action == "digest_flush":
        return await _act_digest_flush(self)
    if action == "digest_flush_pool":
        return await _act_digest_flush_pool(self, body)
    if action == "digest_clear":
        return _act_digest_clear(self)
    if action == "records_clear":
        return _act_records_clear(self)
    raise PanelActionError(f"未知操作：{action}")


# ----- Web API 处理器与注册 -----

async def _api_state(self) -> object:
    """GET 面板状态：统计 / 规则 / 发送队列 / 定时汇总池 + UMO 解析与群名称。"""
    from astrbot.api.web import error_response, json_response

    try:
        state = _panel_state(self)
        state["umo_info"] = await _umo_info_map(self, _state_umos(state))
        return json_response(state)
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取转发面板状态失败: {e}")
        return error_response("读取面板状态失败，请查看插件日志", status_code=500)


async def _api_records(self) -> object:
    """GET 转发记录：limit / status / keyword 查询参数全部可选。"""
    from astrbot.api.web import error_response, json_response, request

    try:
        limit = _parse_int(request.query.get("limit"), 100, 1, _PANEL_RECORDS_MAX)
        status = str(request.query.get("status") or "").strip().lower()
        keyword = str(request.query.get("keyword") or "").strip()
        if status not in ("", "pending", "queued", "pooled", "sent", "failed"):
            return error_response("status 参数不合法", status_code=400)
        records = _track_records(self, limit=limit, status=status, keyword=keyword)
        return json_response({
            "records": records,
            "stats": _track_stats(self),
            "umo_info": await _umo_info_map(self, _records_umos(records)),
            "server_time": time.time(),
        })
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取转发记录失败: {e}")
        return error_response("读取转发记录失败，请查看插件日志", status_code=500)


async def _api_action(self) -> object:
    """POST 面板操作：body = {"action": "...", ...}，返回 {"ok": true, "message": "..."}。"""
    from astrbot.api.web import error_response, json_response, request

    try:
        body = await request.json(default={})
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 解析面板操作请求失败: {e}")
        return error_response("请求内容解析失败", status_code=400)
    if not isinstance(body, dict):
        return error_response("请求内容格式错误", status_code=400)
    action = str(body.get("action") or "").strip()
    try:
        message = await _dispatch_action(self, action, body)
    except PanelActionError as e:
        return error_response(str(e), status_code=400)
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 面板操作 {action} 失败: {e}")
        return error_response("操作失败，请查看插件日志", status_code=500)
    return json_response({"ok": True, "message": message})


def _register_view_apis(self) -> None:
    """注册转发面板用的 Web API（路由带插件名前缀）；旧版 AstrBot 跳过并记日志。"""
    register = getattr(self.context, "register_web_api", None)
    if not callable(register):
        logger.warning(
            "[astrbot_plugin_msg_forward_cc] ⚠️ 当前 AstrBot 不支持插件 Web API，转发面板页面不可用"
        )
        return
    base = f"/{_PLUGIN_NAME}"
    register(f"{base}/panel/state", self.api_panel_state, ["GET"], "转发面板：规则 / 队列 / 汇总池状态")
    register(f"{base}/panel/records", self.api_panel_records, ["GET"], "转发面板：最近转发记录")
    register(f"{base}/panel/action", self.api_panel_action, ["POST"], "转发面板：规则与队列操作")
