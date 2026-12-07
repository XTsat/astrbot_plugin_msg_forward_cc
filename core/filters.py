import re

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger

from ..domain.constants import _SENDER_FILTER_MODES, _SENDER_FILTER_MODE_TEXT
from .commands import _command_info_of_chain, _global_wake_prefixes


def _sender_filter_mode(value, default: str = "off") -> str:
    """把配置值归一化为名单模式键（off / blacklist / whitelist），未知值回退默认。"""
    mode = str(value or "").strip().lower()
    return mode if mode in _SENDER_FILTER_MODES else default


def _unwrap_sender_entries(value) -> list[str]:
    """把用户名单配置统一为去重后的条目列表（兼容 text 每行一条与 list 两种格式）。"""
    if not value:
        return []
    if isinstance(value, str):
        raw = value.splitlines()
    elif isinstance(value, (list, tuple)):
        raw = []
        for item in value:
            if isinstance(item, dict):
                item = item.get("rule") or item.get("value") or ""
            raw.append(str(item))
    else:
        return []
    entries: list[str] = []
    seen: set[str] = set()
    for item in raw:
        entry = str(item).strip()
        if not entry:
            continue
        key = entry.casefold()
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def _sender_entry_hits(
    entry: str,
    sender_id: str,
    platform_name: str = "",
    platform_id: str = "",
) -> bool:
    """判断单个名单条目是否命中该发送者（只认 UID，不做昵称 / 数字猜测）。

    条目就是 AstrBot `/sid` 输出里的 UID（即 `event.get_sender_id()`），精确比较：
    不同平台、不同适配器的 UID 各自唯一，同一个人换昵称 / 名片也照样命中。
    需要区分同一平台开了多个适配器实例时，写成 `BotID:UID` 或 `平台名:UID`
    （Bot ID 同样在 `/sid` 输出里，是适配器实例的唯一标识）。"""
    text = str(entry or "").strip()
    sender = str(sender_id or "").strip()
    if not text or not sender:
        return False
    if ":" in text:
        scope, _, uid = text.partition(":")
        uid = uid.strip()
        if uid != sender:
            return False
        scope = scope.strip().casefold()
        return bool(scope) and scope in (
            str(platform_id or "").strip().casefold(),
            str(platform_name or "").strip().casefold(),
        )
    return text == sender


def _sender_filter_allows(
    mode: str,
    entries: list[str],
    sender_id: str,
    platform_name: str = "",
    platform_id: str = "",
) -> bool:
    """按模式判定该发送者的消息是否放行。

    名单为空视为不过滤（与关键词过滤一致），避免误开白名单后一条都转发不出去。"""
    if mode not in ("blacklist", "whitelist") or not entries:
        return True
    hit = any(
        _sender_entry_hits(entry, sender_id, platform_name, platform_id) for entry in entries
    )
    return hit if mode == "whitelist" else not hit


def _global_sender_config(config) -> tuple[str, object]:
    """取全局用户黑白名单的 (模式, 名单) 原始值。

    **必须按分组结构取**：WebUI 与 `_conf_set` 写入的是 `filter.sender_filter_mode`
    / `filter.sender_filter_list`，直接 `config.get("sender_filter_mode")` 只读顶层
    扁平键，分组配置下一律为空——表现为「界面显示已启用、实际全部放行」。
    兼容旧版扁平配置：分组里没有值时回退读顶层。"""
    section = config.get("filter") if hasattr(config, "get") else None
    mode = None
    entries = None
    if isinstance(section, dict):
        mode = section.get("sender_filter_mode")
        entries = section.get("sender_filter_list")
    if mode is None:
        mode = config.get("sender_filter_mode", "off")
    if entries is None:
        entries = config.get("sender_filter_list")
    return mode, entries


def _sender_filter_for(rule, config) -> tuple[str, list[str]]:
    """解析某条规则生效的用户名单过滤 (模式, 条目)。

    规则级 sender_filter_mode 为 inherit（或缺失）时继承全局模式；规则级名单非空时
    覆盖全局名单，留空继承全局名单。全局值经 `_global_sender_config` 读取（分组感知）。"""
    g_mode, g_entries = _global_sender_config(config)
    if isinstance(rule, dict):
        rule_mode = str(rule.get("sender_filter_mode") or "inherit").strip().lower()
        mode = (
            rule_mode
            if rule_mode in _SENDER_FILTER_MODES
            else _sender_filter_mode(g_mode)
        )
        entries = _unwrap_sender_entries(rule.get("sender_filter_list")) or _unwrap_sender_entries(
            g_entries
        )
        return mode, entries
    return (
        _sender_filter_mode(g_mode),
        _unwrap_sender_entries(g_entries),
    )


def _command_name(self, event: AstrMessageEvent) -> str | None:
    """识别当前消息是否为指令消息，返回指令名（不含唤醒词）；不是指令返回 None。

    唤醒词只取 AstrBot 全局配置（`wake_prefix`），插件不提供额外前缀设置。"""
    info = _command_info_of_chain(event.get_messages(), _global_wake_prefixes())
    return info[1] if info else None


def _should_forward(self, event: AstrMessageEvent, rule: dict = None) -> bool:
    """判断当前消息是否应转发给该规则（关键词 / 正则过滤，指令另由内容类型控制）。"""
    # 确定生效的过滤模式和规则列表
    if rule:
        fm = rule.get("filter_mode", "inherit")
        if fm == "inherit":
            fm = self._conf_get("filter_mode", "off")
        rfp = rule.get("filter_patterns")
        if rfp and len(rfp) > 0:
            fp = rfp
        else:
            fp = self._unwrap_patterns(self._conf_get("filter_patterns"))
    else:
        fm = self._conf_get("filter_mode", "off")
        fp = self._unwrap_patterns(self._conf_get("filter_patterns"))

    if fm == "off":
        return True

    fp = [x.strip() for x in fp if x.strip()]
    if not fp:
        return True

    msg_text = event.message_str
    msg_lower = msg_text.lower()

    for item in fp:
        item_type, item_val = self._parse_filter_item(item)
        if not item_val:
            continue
        if item_type == "keyword":
            if item_val.lower() in msg_lower:
                return fm == "whitelist"
        else:
            if re.search(item_val, msg_text):
                return fm == "whitelist"

    return fm == "blacklist"


def _should_forward_by_sender(self, event: AstrMessageEvent, rule: dict) -> bool:
    """按用户黑白名单判断该消息的发送者是否允许转发（全局与规则级两级）。

    身份只认 UID（`/sid` 输出的 UID 即 `event.get_sender_id()`），精确匹配；
    昵称、QQ 号形态等猜测一律不参与判定，避免认错人。"""
    mode, entries = _sender_filter_for(rule, self.config)
    if mode not in ("blacklist", "whitelist") or not entries:
        return True
    sender_id = str(event.get_sender_id() or "")
    platform_name = str(event.get_platform_name() or "")
    platform_id = str(event.get_platform_id() or "")
    if _sender_filter_allows(mode, entries, sender_id, platform_name, platform_id):
        return True
    logger.debug(
        f"[astrbot_plugin_msg_forward_cc] 发送者 UID {sender_id or '空'}（{platform_id or platform_name}）"
        f" 未通过用户{_SENDER_FILTER_MODE_TEXT[mode]}名单，不转发"
    )
    return False
