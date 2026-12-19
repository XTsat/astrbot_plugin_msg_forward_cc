import secrets
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..domain.constants import CONTENT_TYPES, _SENDER_FILTER_MODES, _SENDER_FILTER_MODE_TEXT
from .filters import _sender_filter_mode, _unwrap_sender_entries

# /mf list 的标记图例：标记多且不自解释，末尾补一行
_RULE_MARKER_LEGEND = (
    "\n标记：⛔停用 🔒隐藏来源 ❄冷却 ⏱汇总周期 ⏳队列间隔 "
    "📮队列上限 🔔@反查 📦内容类型 👤用户名单"
)


def _format_origin_header(self, event: AstrMessageEvent, umo: str) -> str:
    try:
        _, msg_type, conversation_id = umo.split(":", 2)
    except ValueError:
        msg_type = "Unknown"
        conversation_id = "Unknown"

    source_platform = event.get_platform_name()
    sender_name = event.get_sender_name()
    sender_id = event.get_sender_id()

    # 平台友好名称（全部从配置 platform_names 列表读取）
    # 迁移：旧版 platform_name_map（object 格式）优先转换为 list
    old_map = self.config.get("platform_name_map", {})
    if isinstance(old_map, dict) and old_map:
        platform_names_raw = [f"{k}={v}" for k, v in old_map.items()]
    else:
        platform_names_raw = self._conf_get("platform_names", []) or []

    # 解析为 dict
    platform_map = {}
    for item in platform_names_raw:
        if isinstance(item, str) and "=" in item:
            key, _, value = item.partition("=")
            platform_map[key.strip()] = value.strip()

    source_platform_human = platform_map.get(source_platform, source_platform)

    # 消息类型友好名称
    if msg_type == "GroupMessage":
        msg_type_human = "群组"
    elif msg_type == "FriendMessage":
        msg_type_human = "私聊"
    else:
        msg_type_human = "未知类型"

    # 使用配置中的模板
    template = self._conf_get("header_template", "").strip()
    header = ""
    if template:
        try:
            header = template.format(
                sender_name=sender_name,
                sender_id=sender_id,
                platform=source_platform_human,
                msg_type=msg_type_human,
                conversation_id=conversation_id,
                time=time.strftime("%H:%M"),
            )
        except (KeyError, IndexError, ValueError) as e:
            # 模板里出现未支持的占位符 / 孤立花括号时 `str.format` 会抛异常。
            # 不能让一条坏模板把整条事件的转发全部中断（异常会冒到最外层），
            # 这里降级为默认文案并只告警一次。
            warned = getattr(self, "_header_template_warned", None)
            if not isinstance(warned, set):
                warned = self._header_template_warned = set()
            if template not in warned:
                warned.add(template)
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 来源信息头模板里的占位符无法解析（{e}），"
                    f"本条及后续消息改用默认文案；可用变量："
                    f"{{sender_name}} {{sender_id}} {{platform}} {{msg_type}} "
                    f"{{conversation_id}} {{time}}"
                )
            header = ""
    if not header:
        header = (
            f"[转发] {sender_name} ({sender_id})\n"
            f"来自 {source_platform_human} 的 {msg_type_human}（ID: {conversation_id}）消息"
        )

    return header


def _add_rule(self, source_umo: str, target_umo: str, hide_header: bool) -> int:
    """新增一条转发规则并持久化，返回新规则的编号（1-based）。

    统一 bind / bindraw 的建规则逻辑：构造带 __template_key 的规则 dict、
    自动生成 remark 编号、追加到 rules 并保存。"""
    rules = list(self.config.get("rules", []))
    rules.append({
        "__template_key": "rule",
        "rule_id": secrets.token_hex(4),
        "remark": f"规则 #{len(rules) + 1}",
        "source_umo": source_umo,
        "target_umo": target_umo,
        "hide_header": hide_header,
        "enabled": True,
    })
    self.config["rules"] = rules
    self.config.save_config()
    return len(rules)


def _get_rule(self, rid: str):
    """按编号解析规则，返回 (rules, idx, rule)。

    编号非法或越界时返回 (None, None, None)，由调用方统一提示「规则不存在」。
    rules 是可变副本，调用方修改后需自行 self.config["rules"] = rules 并保存。"""
    try:
        idx = int(rid) - 1
    except (TypeError, ValueError):
        return None, None, None
    rules = list(self.config.get("rules", []))
    if idx < 0 or idx >= len(rules):
        return None, None, None
    return rules, idx, rules[idx]


def _toggle_rule_field(self, rid: str, field: str, on_text: str, off_text: str) -> str | None:
    """切换规则某个布尔字段并持久化，返回成功提示文案；失败返回 None。

    供 /mf hide（hide_header）与 /mf toggle（enabled）复用。"""
    rules, idx, rule = self._get_rule(rid)
    if rule is None:
        return None
    current = bool(rule.get(field, False))
    rule[field] = not current
    self.config["rules"] = rules
    self.config.save_config()
    status = on_text if not current else off_text
    return f"✅ 规则 #{rid}（{self._rule_name(rule)}）{status}"


def _format_rules(self, items) -> list:
    """把 (规则编号, 规则) 对列表格式化为展示行（启用/隐藏/冷却/定时汇总周期/队列间隔/队列长度/@反查/内容类型/用户名单状态）。

    供 /mf list 与 /mf listall 复用，避免两处重复；编号由调用方决定
    （list 传原始编号，listall 传 1..n 递增编号）。"""
    lines = []
    for idx, r in items:
        # 默认状态（启用、未隐藏）不打印，只有异常态才显示，避免每行都是 🟢🔓 噪音
        en_status = "" if r.get("enabled", True) else "⛔ 已停用"
        hide_status = "🔒" if r.get("hide_header", False) else ""
        cd = self._cooldown_for(r)
        qi = self._queue_interval_for(r)
        qi_str = f"⏳{qi}s" if qi > 0 else ""
        # 定时汇总周期：> 0 时消息进汇总池，按周期合并成一条聊天记录发出
        di = self._digest_interval_for(r)
        di_str = f"⏱{di}分钟" if di > 0 else ""
        # 汇总 / 队列模式下冷却检查被跳过（两个分支都先于冷却检查 continue），标记失效避免误判。
        # 定时汇总开启「同时照常转发」时消息仍走普通流程、冷却照常生效，不能标失效。
        digest_only = di > 0 and not self._digest_also_send(r)
        if cd <= 0:
            cd_str = ""
        elif digest_only:
            cd_str = "❄失效(定时汇总中)"
        else:
            cd_str = "❄失效(队列中)" if self._cooldown_ignored(r) else f"❄{cd}s"
        qmax = self._rule_queue_max_size(r)
        qmax_str = f"📮≤{qmax}条" if qmax > 0 else ""
        at_str = "🔔@反查" if self._should_at_lookup(r) else ""
        # 内容类型覆盖标记：仅当规则显式配置 content_types 时显示
        # （只选 1 类时显示类型名如 📦仅表情，多类显示类数如 📦3类）
        ct_keys = self._rule_content_types_raw(r)
        if ct_keys:
            first = next(k for k in CONTENT_TYPES if k in ct_keys)
            ct_str = f"📦仅{CONTENT_TYPES[first]}" if len(ct_keys) == 1 else f"📦{len(ct_keys)}类"
        else:
            ct_str = ""
        # 用户黑白名单标记：规则显式设了模式时显示模式，只配了名单（模式继承）时显示「名单」
        sender_mode = str(r.get("sender_filter_mode") or "inherit").strip().lower()
        sender_entries = _unwrap_sender_entries(r.get("sender_filter_list"))
        if sender_mode in _SENDER_FILTER_MODES:
            sf_str = f"👤{_SENDER_FILTER_MODE_TEXT[sender_mode]}" + (f"({len(sender_entries)}人)" if sender_entries else "")
        elif sender_entries:
            sf_str = f"👤名单{len(sender_entries)}人"
        else:
            sf_str = ""
        parts = [en_status, f"#{idx}", self._rule_name(r), hide_status, cd_str, di_str, qi_str, qmax_str, at_str, ct_str, sf_str]
        lines.append(" ".join(p for p in parts if p))
        # 第二行只放「源 → 目标」：备注名会盖掉两端信息，窄屏上又放不进同一行
        srcs = self._umo_list(r, "source_umo")
        dsts = self._umo_list(r, "target_umo")
        if srcs or dsts:
            src_txt = "、".join(srcs) if srcs else "?"
            dst_txt = "、".join(dsts) if dsts else "?"
            lines.append(f"    {src_txt} → {dst_txt}")
    return lines


def _sender_view_text(self) -> str:
    """生成用户黑白名单配置的展示文本（全局 + 规则级覆盖）。"""
    g_mode = _sender_filter_mode(self._conf_get("sender_filter_mode", "off"))
    g_entries = _unwrap_sender_entries(self._conf_get("sender_filter_list"))
    head = f"👤 用户黑白名单（按消息发送者过滤）：全局 {_SENDER_FILTER_MODE_TEXT[g_mode]}"
    lines = [head + (f"｜{len(g_entries)} 人" if g_entries else "")]
    if g_entries:
        lines.append("      " + "、".join(g_entries))
    elif g_mode != "off":
        lines.append("      （名单为空，暂不生效）")

    per_rule = False
    for idx, rule in enumerate(self.config.get("rules", []), start=1):
        rule_mode = str(rule.get("sender_filter_mode") or "inherit").strip().lower()
        rule_entries = _unwrap_sender_entries(rule.get("sender_filter_list"))
        if rule_mode not in _SENDER_FILTER_MODES and not rule_entries:
            continue
        if not per_rule:
            lines.append("\n规则级覆盖：")
            per_rule = True
        mode_text = (
            _SENDER_FILTER_MODE_TEXT[rule_mode] if rule_mode in _SENDER_FILTER_MODES else "继承全局"
        )
        list_text = "、".join(rule_entries) if rule_entries else "继承全局名单"
        lines.append(f"  #{idx} | {self._rule_name(rule)} | {mode_text} | {list_text}")
    if not per_rule:
        lines.append("（所有规则使用全局设置）")

    lines.append(
        "\n名单写法：UID（AstrBot /sid 输出里的 UID，精确匹配、跨适配器唯一），"
        "多适配器同号需区分时写 BotID:UID 或 平台名:UID（Bot ID 同样见 /sid）\n"
        "不做昵称 / QQ 号形态的模糊匹配：昵称同名、换名片都不影响，填错就是填错\n"
        "黑名单=名单里的人不转发；白名单=只转发名单里的人；名单为空时不生效"
    )
    lines.append("\n" + self._sender_usage_text())
    return "\n".join(lines)


def _rules_view_text(self, current_umo: str, show_all: bool = False) -> str:
    """生成转发规则列表文本，供 /mf list、/mf listall 与 LLM 工具复用。

    show_all=True 列出全部规则（同 listall）；否则只列 source_umo 匹配 current_umo 的规则。"""
    rules = self.config.get("rules", [])
    if show_all:
        if not rules:
            return "📭 暂无规则"
        lines = ["📜 所有转发规则："]
        lines.extend(self._format_rules(list(enumerate(rules, start=1))))
        lines.append(_RULE_MARKER_LEGEND)
        return "\n".join(lines)
    matched = [
        (idx, r)
        for idx, r in enumerate(rules, start=1)
        if current_umo in self._umo_list(r, "source_umo")
    ]
    if not matched:
        return f"📭 当前会话 {current_umo} 没有规则"
    lines = [f"📜 当前会话({current_umo}) 的规则："]
    lines.extend(self._format_rules(matched))
    lines.append(_RULE_MARKER_LEGEND)
    return "\n".join(lines)
