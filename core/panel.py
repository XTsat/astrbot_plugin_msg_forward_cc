"""WebUI 转发面板的后端：状态汇总、转发记录查询与操作分发。

由 `MsgForward.__init__` 调 `_register_view_apis` 注册为插件 Web API（路由统一带
`/astrbot_plugin_msg_forward_cc` 前缀）；旧版 AstrBot 没有 `register_web_api` 时
直接跳过，不影响插件其余功能。视图传来的参数一律不可信，这里按编号范围、动作
白名单与类型逐一校验。只读接口不缓存，前端轮询即可拿到最新状态。
"""
from __future__ import annotations

import asyncio
import base64
import copy
import mimetypes
import secrets
import time
from pathlib import Path

from astrbot.api import logger

from ..domain.constants import (
    _CONTENT_TYPE_ALIASES,
    _DIGEST_MAX_MINUTES,
    _DIGEST_MIN_MINUTES,
    _PANEL_MEDIA_INLINE_MAX_BYTES,
    _PANEL_PENDING_PREVIEW,
    _PANEL_RECORDS_MAX,
    _PANEL_UMO_ALIAS_TTL,
    _PANEL_VIDEO_INLINE_MAX_BYTES,
    CONTENT_TYPES,
)
from ..utils.jsonio import load_json, save_json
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
    _digest_sync_rule_pools,
    _digest_total_count,
)
from .filters import _unwrap_sender_entries
from .queue import (
    _clear_queue_now,
    _queue_find_item,
    _queue_item_delete,
    _queue_reorder_bucket,
    _queue_send_head_now,
    _start_queue_flush,
)
from .tracker import (
    _chain_media,
    _chain_summary,
    _record_content_types,
    _rule_label_for_key,
    _track_clear,
    _track_mark,
    _track_records,
    _track_state,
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


def _clean_line_list(value) -> list[str]:
    """把表单里的多行文本 / 列表统一成去空行后的字符串列表。"""
    if not value:
        return []
    if isinstance(value, str):
        raw = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("rule") or item.get("value") or item.get("text") or ""
            raw.append(str(item))
    else:
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _content_keys_from_raw(raw) -> list[str]:
    """把规则里的内容类型列表（键或中文标签 / 别名）归一化为配置键列表。"""
    keys = set()
    for item in _clean_line_list(raw):
        key = _CONTENT_TYPE_ALIASES.get(item.lower())
        if key:
            keys.add(key)
    return [key for key in CONTENT_TYPES if key in keys]


def _tristate_value(value) -> str:
    """三态配置值：inherit / true / false（兼容布尔）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value or "inherit").strip().lower()
    return text if text in ("inherit", "true", "false") else "inherit"


def _rule_tristate_raw(rule: dict, key: str) -> str:
    """规则里三态配置的原始值（inherit / true / false），兼容旧版布尔存储。"""
    val = rule.get(key)
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in ("true", "false"):
        return val.strip().lower()
    return "inherit"


# ----- 全局设置页：可编辑的全局配置项 -----
# type: bool / int / select / text / content_types / lines
_DEFAULT_HEADER_TEMPLATE = (
    "[转发] {sender_name} ({sender_id})\n"
    "来自 {platform} 的 {msg_type}（ID: {conversation_id}）消息"
)
_DEFAULT_DIGEST_HEADER_TEMPLATE = (
    "📦 定时汇总 · {window} · {count} 条消息\n"
    "来源：{sources}"
)
_GLOBAL_SETTINGS_FIELDS: list[dict] = [
    {"key": "default_hide_header", "group": "基础设置", "type": "bool",
     "label": "新建规则默认隐藏来源信息头", "default": False,
     "hint": "只影响之后新建的规则；已有规则可在节点编辑面板单独设置。"},
    {"key": "header_template", "group": "基础设置", "type": "text", "wide": True,
     "label": "来源信息头模板", "default": "", "default_template": _DEFAULT_HEADER_TEMPLATE,
     "hint": "可用变量：{sender_name}（发送者昵称）、{sender_id}（发送者 ID）、{platform}（平台名称）、{msg_type}（消息类型：群组 / 私聊）、{conversation_id}（会话 ID）、{time}（发送时间，如 12:30）；默认填入内置格式，可直接修改，留空同样回退内置格式。"},
    {"key": "default_content_types", "group": "基础设置", "type": "content_types",
     "label": "默认转发的内容类型", "default": ["plain", "image", "face", "record", "video", "file", "at", "forward", "other"],
     "hint": "新建规则默认转发的内容类型；指令消息默认不转发，需要时勾「指令」。"},

    {"key": "forward_keep_time", "group": "聊天记录转发", "type": "bool",
     "label": "聊天记录保留原始发送时间", "default": True,
     "hint": "关闭后记录里显示转发时间。"},
    {"key": "forward_send_mode", "group": "聊天记录转发", "type": "select",
     "label": "合并记录发送方式", "default": "auto",
     "options": ["auto", "native", "rebuild"], "labels": ["自动（推荐）", "优先原生", "优先重建"],
     "hint": "自动：能原生转发就原生；优先重建：逐条重写并尽量还原卡片。"},
    {"key": "forward_node_avatar", "group": "聊天记录转发", "type": "bool",
     "label": "聊天记录里反查发送者头像", "default": True,
     "hint": "按昵称反查真实 QQ 号，让记录显示发送者头像。"},
    {"key": "forward_card_preview", "group": "聊天记录转发", "type": "select",
     "label": "聊天记录卡片预览", "default": "source",
     "options": ["source", "title", "off"], "labels": ["来源 + 标题（原样）", "仅标题", "不显示（[卡片消息]）"],
     "hint": "卡片在预览行的显示方式。"},
    {"key": "forward_total_layers", "group": "聊天记录转发", "type": "int", "min": 1, "max": 10,
     "label": "聊天记录最多保留几层", "default": 3,
     "hint": "含最外层记录在内的总层数，默认 3；填 1 只保留最外层。"},

    {"key": "filter_mode", "group": "过滤与名单", "type": "select",
     "label": "消息过滤模式", "default": "off",
     "options": ["off", "blacklist", "whitelist"], "labels": ["不过滤", "黑名单", "白名单"],
     "hint": "黑名单=命中不转发；白名单=命中才转发。"},
    {"key": "filter_patterns", "group": "过滤与名单", "type": "text", "wide": True,
     "label": "全局过滤规则列表", "default": "",
     "hint": "每行一条；regex: 前缀为正则，其余按关键词匹配（不区分大小写）。"},
    {"key": "sender_filter_mode", "group": "过滤与名单", "type": "select",
     "label": "全局用户黑白名单模式", "default": "off",
     "options": ["off", "blacklist", "whitelist"], "labels": ["不过滤", "黑名单", "白名单"],
     "hint": "按发送者 UID 过滤；名单为空时不生效。"},
    {"key": "sender_filter_list", "group": "过滤与名单", "type": "text", "wide": True,
     "label": "全局用户名单", "default": "",
     "hint": "每行一个 UID（见 /sid）；多适配器同号写 BotID:UID。"},

    {"key": "queue_enabled", "group": "发送队列", "type": "bool",
     "label": "发送队列总开关", "default": True,
     "hint": "关闭后所有规则立即转发（紧急刹车）。"},
    {"key": "default_queue_interval_seconds", "group": "发送队列", "type": "int", "min": 0, "max": 86400,
     "label": "默认发送队列间隔（秒）", "default": 0,
     "hint": "新建规则的默认间隔；0=立即转发。"},
    {"key": "default_cooldown_seconds", "group": "发送队列", "type": "int", "min": 0, "max": 86400,
     "label": "默认转发冷却（秒）", "default": 0,
     "hint": "新建规则的默认冷却；0=关闭。"},
    {"key": "queue_max_size", "group": "发送队列", "type": "int", "min": 0, "max": 1000000,
     "label": "队列总长度上限（条）", "default": 0,
     "hint": "全部规则合计；0=不限。"},
    {"key": "queue_localize_media", "group": "发送队列", "type": "select",
     "label": "队列媒体本地化", "default": "auto",
     "options": ["auto", "always", "off"], "labels": ["自动（推荐）", "全部本地化", "不本地化"],
     "hint": "队列延迟后源文件可能失效，自动=只拷贝可能失效的本地临时文件。"},
    {"key": "queue_pacing_mode", "group": "发送队列", "type": "select",
     "label": "队列发送节奏模式", "default": "start",
     "options": ["finish", "start", "per_message"],
     "labels": ["发完一批再等满间隔", "从开始发送算间隔", "累加等间隔"],
     "hint": "三种都是按顺序逐批发，区别只在间隔从哪算。"},
    {"key": "queue_batch_targets", "group": "发送队列", "type": "bool",
     "label": "多目标同批发送", "default": True,
     "hint": "开：同一条消息的多个目标一起发；关：每个目标各占一次间隔。"},
    {"key": "queue_media_retention_hours", "group": "发送队列", "type": "int", "min": 0, "max": 8760,
     "label": "队列媒体缓存保留（小时）", "default": 24,
     "hint": "0=按默认 24 小时；重启时会清理全部缓存。"},

    {"key": "digest_enabled", "group": "定时汇总", "type": "bool",
     "label": "定时汇总总开关", "default": True,
     "hint": "关闭后所有规则按普通流程（队列 / 立即）转发（紧急刹车）。"},
    {"key": "default_digest_interval_minutes", "group": "定时汇总", "type": "int", "min": 0, "max": 1440,
     "label": "默认汇总周期（分钟）", "default": 0,
     "hint": "新建规则的默认周期；0=关闭。"},
    {"key": "digest_merge_min_count", "group": "定时汇总", "type": "int", "min": 1, "max": 1000,
     "label": "合并门槛（条）", "default": 2,
     "hint": "少于该值改为逐条单独发；1=总是合并。"},
    {"key": "digest_summary_mode", "group": "定时汇总", "type": "select",
     "label": "汇总提示怎么显示", "default": "inside",
     "options": ["inside", "separate", "off"],
     "labels": ["放进聊天记录内部", "单独发一条消息", "不显示"],
     "hint": "「📦 定时汇总 · …」这行提示放在哪。"},
    {"key": "digest_preserve_forward", "group": "定时汇总", "type": "bool",
     "label": "汇总时保留原有聊天记录（全局默认）", "default": False,
     "hint": "开启后攒下的聊天记录单独原样发；每条规则可单独覆盖。"},
    {"key": "digest_header_template", "group": "合并记录外观", "type": "text", "wide": True,
     "label": "汇总提示自定义文案", "default": "", "default_template": _DEFAULT_DIGEST_HEADER_TEMPLATE,
     "hint": "可用变量：{window}（时间范围，如「近 30 分钟」）、{count}（条数）、{rule}（规则名，内置文案不带规则名，需要时才写）、{sources}（来源会话）、{part}（分批序号，如「第 1/2 部分」）；默认填入内置格式，可直接修改；留空用内置文案，填 off / - 则不加这一行。"},
    {"key": "digest_forward_source", "group": "合并记录外观", "type": "text",
     "label": "合并记录卡片顶部标题", "default": "",
     "hint": "留空=协议端默认（群聊的聊天记录）。"},
    {"key": "digest_forward_prompt", "group": "合并记录外观", "type": "text",
     "label": "合并记录外部文案", "default": "",
     "hint": "留空=协议端默认（[聊天记录]）。"},
    {"key": "digest_forward_nickname", "group": "合并记录外观", "type": "text",
     "label": "合并记录统一昵称", "default": "",
     "hint": "留空=保留原发送者昵称。"},
    {"key": "digest_forward_uin", "group": "合并记录外观", "type": "text",
     "label": "合并记录统一 QQ 号", "default": "",
     "hint": "决定头像；留空=保留原发送者；填 default/0 用默认头像。"},

    {"key": "record_chat_preview", "group": "媒体与增强", "type": "bool",
     "label": "转发记录展开聊天记录内容", "default": True,
     "hint": "开启后，转发记录会保存聊天记录内部的消息摘要（发送者 + 文字 / 媒体占位），右侧详情可直接展开查看；只多占一点 records.json 空间，不额外保存媒体文件。关闭后只显示 [聊天记录] 摘要。"},
    {"key": "download_media_before_send", "group": "媒体与增强", "type": "bool",
     "label": "发送媒体前先下载到本地", "default": False,
     "hint": "跨设备转发提示找不到文件时再启用。"},
    {"key": "at_nickname_lookup", "group": "媒体与增强", "type": "bool",
     "label": "高级 @：按昵称反查 @ 对象", "default": False,
     "hint": "把 @昵称 反查为真实成员后精确 @；仅 QQ 系有效。"},
    {"key": "at_nickname_lookup_cache_ttl", "group": "媒体与增强", "type": "int", "min": 0, "max": 86400,
     "label": "@ 反查群成员缓存（秒）", "default": 300,
     "hint": "0=每次重新拉取。"},
    {"key": "at_passthrough_extra_platforms", "group": "媒体与增强", "type": "lines", "wide": True,
     "label": "额外允许 @ 透传的目标平台", "default": [],
     "hint": "每行一个平台名；跨平台不要填。"},
    {"key": "platform_names", "group": "媒体与增强", "type": "lines", "wide": True,
     "label": "平台名称映射", "default": [],
     "hint": "每行「原始平台名=显示名」，如 aiocqhttp=QQ；未命中的保持原名。"},
]

_GLOBAL_SETTINGS_TYPES = ("bool", "int", "select", "text", "content_types", "lines")


def _setting_field_value(self, field: dict):
    """读一个全局设置项的当前值（归一化成前端好用的形态）。"""
    key = field["key"]
    typ = field["type"]
    default = field.get("default")
    if typ == "bool":
        return bool(self._conf_bool(key, bool(default)))
    if typ == "int":
        try:
            return int(self._conf_get(key, default))
        except (TypeError, ValueError):
            return int(default or 0)
    if typ == "content_types":
        raw = self._conf_get(key, None)
        keys = _content_keys_from_raw(raw)
        if not keys and not raw:
            keys = list(default or [])
        return keys
    if typ == "lines":
        return _clean_line_list(self._conf_get(key, default))
    value = self._conf_get(key, default)
    return "" if value is None else str(value)


def _settings_field_meta(self, field: dict) -> dict:
    """单个全局设置项的展示元数据（标签 / 提示 / 范围 / 选项 + 当前值）。

    全局设置页与队列 / 汇总页共用这一份，避免两处各写一套标签与取值范围。"""
    meta = {
        "key": field["key"],
        "type": field["type"],
        "label": field["label"],
        "hint": field.get("hint", ""),
        "wide": bool(field.get("wide")),
        "value": _setting_field_value(self, field),
    }
    if field["type"] == "int":
        meta["min"] = int(field.get("min", 0))
        meta["max"] = int(field.get("max", 1000000))
    if field["type"] == "select":
        meta["options"] = list(field.get("options") or [])
        meta["labels"] = list(field.get("labels") or field.get("options") or [])
    default_template = str(field.get("default_template") or "")
    if default_template:
        meta["default_template"] = default_template
    return meta


def _settings_group_fields(self, title: str) -> list[dict]:
    """某一类全局设置的字段元数据。

    队列页与汇总页拿它把「只显示当前值」的卡片换成可直接修改的控件，
    改动仍走 settings_update 白名单，与全局设置页完全同一条路径。"""
    return [
        _settings_field_meta(self, field)
        for field in _GLOBAL_SETTINGS_FIELDS
        if field["group"] == title
    ]


def _global_settings_payload(self) -> dict:
    """全局设置页的结构与当前值。"""
    groups: list[dict] = []
    by_title: dict[str, dict] = {}
    for field in _GLOBAL_SETTINGS_FIELDS:
        title = field["group"]
        group = by_title.get(title)
        if group is None:
            group = {"title": title, "fields": []}
            by_title[title] = group
            groups.append(group)
        group["fields"].append(_settings_field_meta(self, field))
    return {
        "groups": groups,
        "content_types": [{"key": key, "label": label} for key, label in CONTENT_TYPES.items()],
    }


def _act_settings_update(self, body: dict) -> str:
    """保存全局设置（只接受白名单字段，逐项校验后写回分组配置）。"""
    values = body.get("values")
    if not isinstance(values, dict):
        raise PanelActionError("缺少设置内容")
    fields = {field["key"]: field for field in _GLOBAL_SETTINGS_FIELDS}
    pending: list[tuple[str, object]] = []
    for key, raw in values.items():
        field = fields.get(str(key))
        if field is None:
            continue
        label = field["label"]
        typ = field["type"]
        if typ == "bool":
            value = bool(raw)
        elif typ == "int":
            try:
                value = int(raw)
            except (TypeError, ValueError):
                raise PanelActionError(f"「{label}」必须是整数")
            lo = int(field.get("min", 0))
            hi = int(field.get("max", 1000000))
            if value < lo or value > hi:
                raise PanelActionError(f"「{label}」需在 {lo}–{hi} 之间")
        elif typ == "select":
            value = str(raw or "").strip()
            if value not in (field.get("options") or []):
                raise PanelActionError(f"「{label}」取值不合法")
        elif typ == "content_types":
            keys = _content_keys_from_raw(raw)
            if not keys:
                raise PanelActionError(f"「{label}」至少选择一种内容类型")
            value = [k for k in CONTENT_TYPES if k in keys]
        elif typ == "lines":
            value = _clean_line_list(raw)
        else:
            value = "" if raw is None else str(raw)
            if len(value) > 20000:
                raise PanelActionError(f"「{label}」内容过长")
        pending.append((field["key"], value))
    if not pending:
        return "✅ 全局设置已保存（0 项）"
    # 全部校验通过后才写：中途某项不合法时不能留下前一串已生效的设置
    for key, value in pending:
        self._conf_set(key, value)
    _save_config(self)
    return f"✅ 全局设置已保存（{len(pending)} 项）"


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
        # 用规则自己配置的汇总周期 / 定点（不看总开关）：总开关关着时规则仍按普通
        # 流程转发，但编辑面板要显示它配置的汇总模式，否则打开编辑保存一次就会把
        # 周期 / 定点 / 同时照常转发等汇总设置清零
        digest_minutes = self._digest_interval_configured(rule)
        digest_daily = self._digest_daily_at_configured(rule)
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
            "cooldown_custom": rule.get("cooldown_seconds") is not None,
            "forward_mode": "digest" if digest_active else ("queue" if queue_interval > 0 else "direct"),
            "queue_interval": queue_interval,
            "queue_max": self._rule_queue_max_size(rule),
            "queue_backlog": self._queued_count_for_rule(self._rule_key(rule)),
            "digest_minutes": digest_minutes,
            "digest_daily_at": digest_daily,
            "digest_also_send": self._digest_also_send(rule),
            "digest_unpooled_interval": self._digest_unpooled_interval_for(rule),
            "digest_preserve_forward": self._rule_digest_preserve_forward(rule),
            "digest_preserve_forward_raw": _rule_tristate_raw(rule, "digest_preserve_forward"),
            "digest_has_types": bool(rule.get("digest_content_types")),
            "digest_content_types": [
                CONTENT_TYPES[k] for k in CONTENT_TYPES if k in digest_types
            ],
            "digest_content_types_keys": _content_keys_from_raw(rule.get("digest_content_types")),
            "content_types": [
                CONTENT_TYPES[k] for k in CONTENT_TYPES if k in allowed
            ],
            "content_types_keys": [
                k for k in CONTENT_TYPES if k in allowed
            ],
            "content_types_custom": bool(self._rule_content_types_raw(rule)),
            "at_lookup": bool(self._should_at_lookup(rule)),
            "at_lookup_raw": _rule_tristate_raw(rule, "at_nickname_lookup"),
            "download_media_raw": _rule_tristate_raw(rule, "download_media_before_send"),
            "filter_mode": str(rule.get("filter_mode") or "inherit"),
            "filter_patterns": _clean_line_list(rule.get("filter_patterns")),
            "sender_filter_mode": str(rule.get("sender_filter_mode") or "inherit"),
            "sender_filter_list": _unwrap_sender_entries(rule.get("sender_filter_list")),
            "use_proxy": bool(rule.get("use_proxy", False)),
            "proxy_url": str(rule.get("proxy_url") or ""),
        })
    return rows


def _public_media(chain) -> list[dict]:
    """消息链里的媒体 → 面板可用的最小索引（不暴露本地路径 / URL）。"""
    media = _chain_media(chain or [])
    return [
        {
            "index": idx,
            "kind": str(item.get("kind") or "file"),
            "name": str(item.get("name") or ""),
        }
        for idx, item in enumerate(media)
        if isinstance(item, dict)
    ]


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
                "media": _public_media(chain),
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
        # 队列页顶部直接把全局队列配置渲染成可编辑控件
        "settings": _settings_group_fields(self, "发送队列"),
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
                    "media": _public_media(it.get("chain") or []),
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
        "paused": bool(getattr(self, "_digest_paused", False)),
        "default_minutes": int(self._conf_get("default_digest_interval_minutes", 0) or 0),
        "min_count": self._digest_merge_min_count(),
        "summary_mode": self._digest_summary_mode(),
        "summary_label": self._digest_summary_mode_label(),
        "pending": _digest_total_count(self),
        "pools": _digest_pool_rows(self),
        # 汇总页顶部直接把全局汇总配置渲染成可编辑控件
        "settings": _settings_group_fields(self, "定时汇总"),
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
        "digest_paused": bool(getattr(self, "_digest_paused", False)),
        "sent": track["sent"],
        "failed": track["failed"],
        "track_pending": track["pending"],
    }


_RECORD_LAYOUTS = ("grid", "masonry", "list")
_RECORD_LAYOUT_ALIASES = {"compact": "grid", "masonry-compact": "masonry"}


def _panel_ui_load(self) -> dict:
    """读面板界面偏好（页面宽度 shell_width、转发记录排列方式、消息气泡靠左 / 靠右）。"""
    path = getattr(self, "panel_ui_file", None)
    if path is None:
        return {}
    file_path = Path(path)
    try:
        if not file_path.exists():
            return {}
        data = load_json(file_path)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取面板界面偏好失败：{e}")
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    try:
        width = int(data.get("shell_width") or 0)
    except (TypeError, ValueError):
        width = 0
    if 600 <= width <= 8000:
        out["shell_width"] = width
    layout = str(data.get("records_layout") or "").strip().lower()
    legacy_compact = layout in _RECORD_LAYOUT_ALIASES
    if legacy_compact:
        layout = _RECORD_LAYOUT_ALIASES[layout]
    if layout in _RECORD_LAYOUTS:
        out["records_layout"] = layout
    compact = data.get("records_compact")
    if isinstance(compact, bool):
        out["records_compact"] = compact
    elif legacy_compact:
        out["records_compact"] = True
    chat_side = str(data.get("chat_side") or "").strip().lower()
    if chat_side in ("left", "right"):
        out["chat_side"] = chat_side
    merge_pools = data.get("records_merge_pools")
    if isinstance(merge_pools, bool):
        out["records_merge_pools"] = merge_pools
    return out


def _panel_ui_save(self, prefs: dict) -> None:
    path = getattr(self, "panel_ui_file", None)
    if path is None:
        return
    try:
        file_path = Path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        save_json(file_path, prefs)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 保存面板界面偏好失败：{e}")


def _act_ui_prefs_update(self, body: dict) -> str:
    prefs = _panel_ui_load(self)
    if "shell_width" in body:
        raw = body.get("shell_width")
        try:
            width = int(raw)
        except (TypeError, ValueError):
            raise PanelActionError("页面宽度不合法")
        if width < 600 or width > 8000:
            raise PanelActionError("页面宽度需在 600–8000 之间")
        prefs["shell_width"] = width
    if "records_layout" in body:
        layout = str(body.get("records_layout") or "").strip().lower()
        if layout in _RECORD_LAYOUT_ALIASES:
            layout = _RECORD_LAYOUT_ALIASES[layout]
            prefs["records_compact"] = True
        if layout not in _RECORD_LAYOUTS:
            raise PanelActionError("记录排列方式不合法")
        prefs["records_layout"] = layout
    if "records_compact" in body:
        prefs["records_compact"] = bool(body.get("records_compact"))
    if "chat_side" in body:
        side = str(body.get("chat_side") or "").strip().lower()
        if side not in ("left", "right"):
            raise PanelActionError("消息气泡方向不合法")
        prefs["chat_side"] = side
    if "records_merge_pools" in body:
        prefs["records_merge_pools"] = bool(body.get("records_merge_pools"))
    if not prefs:
        raise PanelActionError("缺少面板偏好")
    _panel_ui_save(self, prefs)
    return "✅ 面板偏好已保存"


def _panel_state(self) -> dict:
    """面板一次轮询所需的全部状态：统计 + 规则 + 发送队列 + 定时汇总池。"""
    return {
        "generated_at": time.time(),
        "stats": _panel_stats(self),
        "rules": _rule_rows(self),
        "queue": _queue_state(self),
        "digest": _digest_state(self),
        "ui": _panel_ui_load(self),
        "default_cooldown": int(self._conf_get("default_cooldown_seconds", 0) or 0),
        "default_hide_header": bool(self._conf_get("default_hide_header", False)),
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


def _platform_umo_label(self, platform: str, labels: dict) -> str:
    """给 UMO 第一段（常是平台适配器 ID，如 default）解析友好的平台显示名。

    优先用适配器实例的适配器类型（如 aiocqhttp）去查配置 platform_names；
    查不到类型时退回按原始 ID 查；两者都只能得到「默认 / default」时不显示平台徽标。"""
    platform_id = str(platform or "").strip()
    if not platform_id:
        return ""
    label = str(labels.get(platform_id) or "")
    try:
        getter = getattr(self.context, "get_platform_inst", None)
        inst = getter(platform_id) if callable(getter) else None
    except Exception:
        inst = None
    if inst is not None:
        try:
            meta = inst.meta()
            adapter_name = str(getattr(meta, "name", "") or "").strip()
        except Exception:
            adapter_name = ""
        if adapter_name:
            label = str(labels.get(adapter_name) or adapter_name)
    if not label:
        label = platform_id
    if label in ("默认", "default"):
        return ""
    return label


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
            info["platform_label"] = _platform_umo_label(self, info["platform"], labels)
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
    raw_hide_header = body.get("hide_header")
    hide_header = (
        bool(self._conf_get("default_hide_header", False))
        if raw_hide_header is None
        else bool(raw_hide_header)
    )
    idx = self._add_rule("\n".join(sources), "\n".join(targets), hide_header)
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
    qmoved, qdropped = self._queue_reconcile_buckets()
    if qdropped:
        tail += f"；其发送队列里的 {qdropped} 条待发消息已丢弃"
    elif qmoved:
        tail += f"；其发送队列里的 {qmoved} 条待发消息已改投同来源规则的新目标"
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
    new_rule["rule_id"] = secrets.token_hex(4)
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
    qmoved, qdropped = self._queue_reconcile_buckets()
    if qdropped:
        tail += f"；其发送队列里的 {qdropped} 条待发消息已丢弃"
    elif qmoved:
        tail += f"；其发送队列里的 {qmoved} 条待发消息已改投新目标"
    return f"✅ 规则 #{idx + 1}（{self._rule_name(rule)}）来源已更新{tail}"


def _act_rule_quick_update(self, body: dict) -> str:
    """节点图编辑器的快捷修改：启停 / 隐藏来源头 / 目标会话 / 内容类型 / 转发方式与池子。"""
    rules, idx, rule = _require_rule(self, body.get("id"))
    # 在副本上改：后面任一字段校验失败抛 PanelActionError 时，前面已改的字段
    # 不能留在内存配置里（返回 400 却已生效，刷新页面看到半套改动）
    rule = copy.deepcopy(rule)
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
    if "cooldown_seconds" in body:
        raw_cd = body.get("cooldown_seconds")
        if raw_cd in (None, "", "inherit", "default"):
            rule.pop("cooldown_seconds", None)
        else:
            try:
                cd = int(raw_cd)
            except (TypeError, ValueError):
                raise PanelActionError("冷却时间必须是整数（秒）")
            if cd < 0 or cd > 86400:
                raise PanelActionError("冷却时间需在 0–86400 秒之间")
            rule["cooldown_seconds"] = cd
    if "sources" in body:
        sources = _split_umos(body.get("sources"))
        if not sources:
            raise PanelActionError("来源会话不能为空")
        for umo in sources:
            _validate_umo(umo)
        if sources != self._umo_list(rule, "source_umo"):
            rule["source_umo"] = "\n".join(sources)
            changed_key = True
    if "filter_mode" in body:
        fm = str(body.get("filter_mode") or "inherit").strip().lower()
        if fm not in ("inherit", "off", "blacklist", "whitelist"):
            raise PanelActionError("过滤模式只能是 继承全局 / 不过滤 / 黑名单 / 白名单")
        if fm == "inherit":
            rule.pop("filter_mode", None)
        else:
            rule["filter_mode"] = fm
    if "filter_patterns" in body:
        patterns = _clean_line_list(body.get("filter_patterns"))
        if patterns:
            rule["filter_patterns"] = patterns
        else:
            rule.pop("filter_patterns", None)
    if "sender_filter_mode" in body:
        sfm = str(body.get("sender_filter_mode") or "inherit").strip().lower()
        if sfm not in ("inherit", "off", "blacklist", "whitelist"):
            raise PanelActionError("用户名单模式只能是 继承全局 / 不过滤 / 黑名单 / 白名单")
        if sfm == "inherit":
            rule.pop("sender_filter_mode", None)
        else:
            rule["sender_filter_mode"] = sfm
    if "sender_filter_list" in body:
        entries = _clean_line_list(body.get("sender_filter_list"))
        if entries:
            rule["sender_filter_list"] = "\n".join(entries)
        else:
            rule.pop("sender_filter_list", None)
    if "queue_max_size" in body:
        try:
            qmax = int(body.get("queue_max_size") or 0)
        except (TypeError, ValueError):
            raise PanelActionError("队列长度上限必须是整数（条）")
        if qmax < 0 or qmax > 100000:
            raise PanelActionError("队列长度上限需在 0–100000 条之间")
        rule["queue_max_size"] = qmax
    if "download_media_before_send" in body:
        dmm = _tristate_value(body.get("download_media_before_send"))
        if dmm == "inherit":
            rule.pop("download_media_before_send", None)
        else:
            rule["download_media_before_send"] = dmm
    if "at_nickname_lookup" in body:
        anl = _tristate_value(body.get("at_nickname_lookup"))
        if anl == "inherit":
            rule.pop("at_nickname_lookup", None)
        else:
            rule["at_nickname_lookup"] = anl
    if "use_proxy" in body:
        rule["use_proxy"] = bool(body.get("use_proxy"))
    if "proxy_url" in body:
        proxy = str(body.get("proxy_url") or "").strip()
        if proxy:
            if len(proxy) > 500:
                raise PanelActionError("代理地址过长")
            rule["proxy_url"] = proxy
        else:
            rule.pop("proxy_url", None)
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
    if "digest_content_types" in body:
        raw_dct = body.get("digest_content_types")
        if raw_dct in (None, "", "inherit", "default", [], ["inherit"]):
            rule.pop("digest_content_types", None)
        else:
            digest_keys = _content_keys_from_raw(raw_dct)
            if not digest_keys:
                raise PanelActionError("未知的汇总内容类型")
            rule["digest_content_types"] = digest_keys
    if "digest_unpooled_interval_seconds" in body:
        raw_ui = body.get("digest_unpooled_interval_seconds")
        if raw_ui in (None, ""):
            rule.pop("digest_unpooled_interval_seconds", None)
        else:
            try:
                unpooled_interval = int(raw_ui)
            except (TypeError, ValueError):
                raise PanelActionError("未进池内容的发送间隔必须是整数（秒）")
            if unpooled_interval < 0 or unpooled_interval > 86400:
                raise PanelActionError("未进池内容的发送间隔需在 0–86400 秒之间")
            rule["digest_unpooled_interval_seconds"] = unpooled_interval
    if "digest_preserve_forward" in body:
        dpf = _tristate_value(body.get("digest_preserve_forward"))
        if dpf == "inherit":
            rule.pop("digest_preserve_forward", None)
        else:
            rule["digest_preserve_forward"] = dpf

    mode = str(body.get("mode") or "").strip().lower()
    if mode:
        if mode not in ("direct", "queue", "digest"):
            raise PanelActionError("转发方式只能是 立即转发 / 发送队列 / 定时汇总")
        if mode == "direct":
            rule["queue_interval_seconds"] = 0
            rule["digest_interval_minutes"] = 0
            rule.pop("digest_daily_at", None)
            rule.pop("digest_also_send", None)
            rule.pop("digest_unpooled_interval_seconds", None)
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
            rule.pop("digest_unpooled_interval_seconds", None)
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

    rules[idx] = rule
    self.config["rules"] = rules
    _save_config(self)
    tail = ""
    if changed_key:
        merged, dropped = self._digest_reconcile_pools()
        if dropped:
            tail = f"；旧汇总池的 {dropped} 条消息已丢弃"
        elif merged:
            tail = "；旧汇总池消息已并回对应汇总池"
        qmoved, qdropped = self._queue_reconcile_buckets()
        if qdropped:
            tail += f"；发送队列里 {qdropped} 条待发消息已丢弃"
        elif qmoved:
            tail += f"；发送队列里 {qmoved} 条待发消息已改投新目标"
    if _digest_sync_rule_pools(self, rule):
        tail += "；现有汇总池已按新周期 / 设置更新"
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


def _act_digest_pause(self) -> str:
    if getattr(self, "_digest_paused", False):
        return "⏸️ 定时汇总已处于暂停状态"
    self._digest_paused = True
    return f"⏸️ 定时汇总已暂停（当前待发 {_digest_total_count(self)} 条暂不发送，消息照常入池）"


def _act_digest_resume(self) -> str:
    if not getattr(self, "_digest_paused", False):
        return "▶️ 定时汇总未处于暂停状态"
    self._digest_paused = False
    wake = getattr(self, "_digest_wake", None)
    if wake is not None:
        wake.set()
    return f"▶️ 定时汇总已恢复（待发 {_digest_total_count(self)} 条）"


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


async def _act_queue_send_one(self, body: dict) -> str:
    """立即发送队列里的第一条消息（每次点击只发一条，与「全部发送」不同）。"""
    rule_key = str(body.get("rule_key") or "").strip()
    remaining = await _queue_send_head_now(self, rule_key)
    if remaining < 0:
        if rule_key:
            return "📭 当前对话已没有待发消息"
        return "📭 发送队列当前没有积压，无需发送"
    return f"📤 已立即发送队列第一条消息（队列还剩 {remaining} 条）"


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


def _act_records_clear(self, body: dict) -> str:
    """清空转发记录；body.status 指定只清某一筛选（all / 空 = 全部）。"""
    status = str(body.get("status") or "").strip().lower()
    if status == "all":
        status = ""
    if status not in ("", "pending", "sent", "failed"):
        raise PanelActionError("记录筛选范围不合法")
    n = _track_clear(self, status)
    labels = {"pending": "待发送", "sent": "已发送", "failed": "失败"}
    label = labels.get(status, "")
    if label:
        return f"🗑️ 已清空{label}记录（{n} 条）"
    return f"🗑️ 已清空转发记录（{n} 条）"


_TEMPLATE_PREVIEW_HEADER_SAMPLE: dict[str, str] = {
    "sender_name": "小明",
    "sender_id": "1000000001",
    "platform": "Telegram",
    "msg_type": "群组",
    "conversation_id": "1000000002",
    "time": "12:30",
}

_TEMPLATE_PREVIEW_DIGEST_SAMPLE: dict[str, str] = {
    "window": "近 30 分钟",
    "count": "3",
    "rule": "#1 QQ 群 → TG 群",
    "sources": "群 1000000002、私聊 1000000003",
    "part": "第 1/2 部分",
}


def _preview_header_template(template: str) -> str:
    """用示例数据试算来源信息头模板（与 _format_origin_header 的格式规则一致）。"""
    sample = _TEMPLATE_PREVIEW_HEADER_SAMPLE
    raw = template.strip()
    if raw:
        try:
            header = raw.format(**sample)
        except KeyError as exc:
            name = str(exc.args[0]) if exc.args else str(exc)
            raise PanelActionError(f"模板里有不支持的变量：{{{name}}}") from exc
        except (IndexError, ValueError) as exc:
            raise PanelActionError(f"模板格式有误：{exc}") from exc
    else:
        header = ""
    if not header:
        header = (
            f"[转发] {sample['sender_name']} ({sample['sender_id']})\n"
            f"来自 {sample['platform']} 的 {sample['msg_type']}（ID: {sample['conversation_id']}）消息"
        )
    return header


def _preview_digest_header_template(template: str) -> str:
    """用示例数据试算汇总提示模板（与 _digest_summary_text 的替换规则一致）。"""
    raw = template.strip()
    sample = _TEMPLATE_PREVIEW_DIGEST_SAMPLE
    if raw:
        if raw.lower() in ("off", "-", "none", "false"):
            return "（模板为 off / -，不会显示汇总提示）"
        text = raw.replace("\\n", "\n")
        for key, value in (
            ("{window}", sample["window"]),
            ("{count}", sample["count"]),
            ("{rule}", sample["rule"]),
            ("{sources}", sample["sources"]),
            ("{part}", sample["part"]),
        ):
            text = text.replace(key, value)
        return text
    head = f"📦 定时汇总 · {sample['window']} · {sample['count']} 条消息（{sample['part']}）"
    return "\n".join([head, "来源：" + sample["sources"]])


def _act_template_preview(self, body: dict) -> str:
    """按示例数据试算模板文本，返回可直接展示给用户的替换结果。"""
    key = str(body.get("key") or "").strip()
    template = str(body.get("template") or "")
    if len(template) > 20000:
        raise PanelActionError("模板内容过长")
    if key == "header_template":
        return _preview_header_template(template)
    if key == "digest_header_template":
        return _preview_digest_header_template(template)
    raise PanelActionError("该输入框不支持模板测试")


async def _dispatch_action(self, action: str, body: dict) -> str:
    """按动作名分派面板操作（写操作只接受这一份白名单，其余一律拒绝）。"""
    if action == "settings_update":
        return _act_settings_update(self, body)
    if action == "ui_prefs_update":
        return _act_ui_prefs_update(self, body)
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
    if action == "digest_pause":
        return _act_digest_pause(self)
    if action == "digest_resume":
        return _act_digest_resume(self)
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
    if action == "queue_send_one":
        return await _act_queue_send_one(self, body)
    if action == "digest_flush":
        return await _act_digest_flush(self)
    if action == "digest_flush_pool":
        return await _act_digest_flush_pool(self, body)
    if action == "digest_clear":
        return _act_digest_clear(self)
    if action == "records_clear":
        return _act_records_clear(self, body)
    if action == "template_preview":
        return _act_template_preview(self, body)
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


async def _api_settings(self) -> object:
    """GET 全局设置页：字段结构、选项与当前值。"""
    from astrbot.api.web import error_response, json_response

    try:
        return json_response(_global_settings_payload(self))
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取全局设置失败: {e}")
        return error_response("读取全局设置失败，请查看插件日志", status_code=500)


async def _api_umos(self) -> object:
    """GET 已知会话列表（来源 / 目标选择器）：AstrBot 记录过的会话别名 + 当前规则里出现的 UMO。"""
    from astrbot.api.web import error_response, json_response

    try:
        labels = _platform_label_map(self)
        entries: dict[str, dict] = {}

        def _add(umo: str, auto_name: str = "", user_alias: str = "") -> None:
            raw = str(umo or "").strip()
            if not raw or raw in entries:
                return
            info = _parse_umo(raw)
            info["platform_label"] = _platform_umo_label(self, info["platform"], labels)
            bot_label = info["platform_label"] or info["platform"]
            if info["platform"] and info["platform"] not in bot_label:
                bot_label = f"{bot_label}（{info['platform']}）"
            info["bot_label"] = bot_label
            info["auto_name"] = str(auto_name or "").strip()
            info["user_alias"] = str(user_alias or "").strip()
            info["display_name"] = info["user_alias"] or info["auto_name"]
            info["name"] = info["display_name"] or info["session_id"] or raw
            entries[raw] = info

        aliases = []
        try:
            getter = getattr(self.context, "get_db", None)
            db = getter() if callable(getter) else None
            fetch = getattr(db, "get_umo_aliases", None) if db is not None else None
            if callable(fetch):
                try:
                    aliases = await fetch() or []
                except TypeError:
                    aliases = await fetch(None) or []
        except Exception as e:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取会话列表失败：{e}")
            aliases = []
        for alias in aliases or ():
            _add(
                str(getattr(alias, "umo", "") or ""),
                str(getattr(alias, "auto_name", "") or ""),
                str(getattr(alias, "user_alias", "") or ""),
            )
        # 当前规则 / 队列 / 汇总池里出现过的 UMO 也补进来（即使数据库还没有别名）
        for umo in _state_umos(_panel_state(self)):
            _add(umo)
        rows = sorted(
            entries.values(),
            key=lambda row: (
                (row.get("display_name") or row.get("name") or "").casefold(),
                row.get("umo", ""),
            ),
        )
        return json_response({"umos": rows})
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取会话列表异常: {e}")
        return error_response("读取会话列表失败，请查看插件日志", status_code=500)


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
        safe_records = []
        label_cache: dict[str, tuple[str, str]] = {}
        rules = list(self.config.get("rules", []))
        for record in records:
            item = dict(record)
            rule_key = str(record.get("rule_key") or "")
            cur_label, cur_name = "", ""
            if rule_key:
                if rule_key not in label_cache:
                    label_cache[rule_key] = _rule_label_for_key(self, rule_key)
                cur_label, cur_name = label_cache[rule_key]
            if not cur_label:
                # 旧版记录没存 rule_key，或规则补了 rule_id 后旧键对不上：
                # 按原编号 + 目标反查现行规则，尽量归到同一个池
                label_raw = str(record.get("rule_label") or "")
                target = str(record.get("target") or "")
                idx = 0
                if label_raw.startswith("#"):
                    try:
                        idx = int(label_raw[1:])
                    except ValueError:
                        idx = 0
                if 0 < idx <= len(rules) and isinstance(rules[idx - 1], dict):
                    candidate = rules[idx - 1]
                    if target and target in self._umo_list(candidate, "target_umo"):
                        rule_key = self._rule_key(candidate)
                        item["rule_key"] = rule_key
                        if rule_key not in label_cache:
                            label_cache[rule_key] = _rule_label_for_key(self, rule_key)
                        cur_label, cur_name = label_cache[rule_key]
            if cur_label:
                item["rule_label"] = cur_label
            if cur_name:
                item["rule_name"] = cur_name
            # 与定时汇总池同一套分组口径：规则标识 + 目标会话
            item["pool_key"] = (
                f"{rule_key or item.get('rule_label') or ''}=>{item.get('target') or ''}"
            )
            media = record.get("media") or []
            item["content_types"] = _record_content_types(str(record.get("summary") or ""), media)
            # 本地路径 / 远程 URL 不出现在接口里，只给前端索引与类别，内容走 /panel/media
            item["media"] = [
                {
                    "index": idx,
                    "kind": str(m.get("kind") or "file"),
                    "name": str(m.get("name") or ""),
                }
                for idx, m in enumerate(media)
                if isinstance(m, dict)
            ]
            safe_records.append(item)
        return json_response({
            "records": safe_records,
            "stats": _track_stats(self),
            "umo_info": await _umo_info_map(self, _records_umos(safe_records)),
            "server_time": time.time(),
        })
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取转发记录失败: {e}")
        return error_response("读取转发记录失败，请查看插件日志", status_code=500)


async def _media_payload(desc: dict) -> dict:
    """把一条媒体线索变成预览响应（base64 data URL / 远程 URL / 占位标记）。"""
    kind = str(desc.get("kind") or "file")
    path = str(desc.get("path") or "").strip()
    if path:
        file_path = Path(path)
        try:
            if file_path.is_file():
                size = file_path.stat().st_size
                if size <= 0:
                    return {"ok": False, "kind": kind, "unavailable": True}
                limit = (
                    _PANEL_VIDEO_INLINE_MAX_BYTES
                    if kind == "video"
                    else _PANEL_MEDIA_INLINE_MAX_BYTES
                )
                if size > limit:
                    return {"ok": False, "kind": kind, "too_large": True, "size": size}
                data = await asyncio.to_thread(file_path.read_bytes)
                mime, _ = mimetypes.guess_type(str(file_path))
                if not mime:
                    mime = {
                        "image": "image/jpeg",
                        "video": "video/mp4",
                        "record": "audio/mpeg",
                    }.get(kind, "application/octet-stream")
                encoded = base64.b64encode(data).decode("ascii")
                return {
                    "ok": True,
                    "kind": kind,
                    "mime": mime,
                    "data_url": f"data:{mime};base64,{encoded}",
                }
        except OSError as e:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取面板媒体失败（{path}）：{e}")
    url = str(desc.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        return {"ok": True, "kind": kind, "url": url}
    return {"ok": False, "kind": kind, "unavailable": True}


async def _api_media(self) -> object:
    """GET 面板媒体预览：支持转发记录、汇总池条目、发送队列条目三种来源。

    - `record=<id>&index=<i>`：转发记录里的媒体；
    - `pool=<池 key>&uid=<条目 uid>&index=<i>`：汇总池里待发消息的媒体；
    - `queue=<规则 key>&uid=<条目 uid>&index=<i>`：发送队列里待发消息的媒体。
    路径 / URL 只取服务端自己保存的线索，不接受前端传路径。"""
    from astrbot.api.web import error_response, json_response, request

    try:
        query = request.query
        index = _parse_int(query.get("index"), -1, -1, 40)
        record_raw = query.get("record")
        pool_key = str(query.get("pool") or "")
        queue_key = str(query.get("queue") or "")
        uid = str(query.get("uid") or "")
        descriptor = None
        if record_raw not in (None, ""):
            record_id = _parse_int(record_raw, 0, 0, 2_000_000_000)
            record = None
            for item in _track_state(self)["records"]:
                if isinstance(item, dict) and int(item.get("id") or 0) == record_id:
                    record = item
                    break
            if record is None:
                return error_response("记录不存在", status_code=404)
            media = record.get("media") or []
            if 0 <= index < len(media) and isinstance(media[index], dict):
                descriptor = media[index]
        elif pool_key and uid:
            pool = _digest_pools(self).get(pool_key)
            if isinstance(pool, dict):
                for item in pool.get("items") or ():
                    if isinstance(item, dict) and str(item.get("uid") or "") == uid:
                        media = _chain_media(item.get("chain") or [])
                        if 0 <= index < len(media):
                            descriptor = media[index]
                        break
        elif queue_key and uid:
            found = _queue_find_item(self, uid)
            if found is not None:
                item = found[3]
                # 与 `_queue_entries` 生成列表时用的是同一条链（都优先 result.chain），
                # 否则本地化失败把媒体换成占位文本时两边的媒体下标会对不上
                chain = getattr(item.get("result"), "chain", None) or item.get("sanitized_chain") or []
                media = _chain_media(chain)
                if 0 <= index < len(media):
                    descriptor = media[index]
        else:
            return error_response("缺少媒体定位参数", status_code=400)
        if descriptor is None:
            return error_response("媒体不存在", status_code=404)
        return json_response(await _media_payload(descriptor))
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 读取面板媒体异常: {e}")
        return error_response("读取媒体失败，请查看插件日志", status_code=500)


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
    register(f"{base}/panel/settings", self.api_panel_settings, ["GET"], "转发面板：全局设置")
    register(f"{base}/panel/umos", self.api_panel_umos, ["GET"], "转发面板：已知会话列表")
    register(f"{base}/panel/records", self.api_panel_records, ["GET"], "转发面板：最近转发记录")
    register(f"{base}/panel/media", self.api_panel_media, ["GET"], "转发面板：记录里的媒体预览")
    register(f"{base}/panel/action", self.api_panel_action, ["POST"], "转发面板：规则与队列操作")
