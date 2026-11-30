import asyncio
import json
import os
import re
import secrets
import shutil
import ssl
import string
import tempfile
import time
import unicodedata
from collections.abc import Awaitable, Callable
from html import unescape
from pathlib import Path
from urllib.parse import urlparse

import astrbot.api.star as star
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context
from astrbot.api import logger
from astrbot.api import AstrBotConfig

from astrbot.core.message.components import (
    At, BaseMessageComponent, ComponentType, Plain, Image, Record, Video, File, Face, Forward,
    Json, Node, Nodes,
)
from astrbot.core.message.message_event_result import MessageEventResult


# ------------------------
# 工具与数据路径
# ------------------------


# 远程媒体 Content-Type → 落盘后缀映射（自定义下载器据此确定临时文件后缀）
_MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "audio/amr": ".amr",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/silk": ".silk",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/mpeg": ".mpg",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
}

# 兜底：按组件类型确定后缀
_DEFAULT_MEDIA_EXT = {
    Image: ".jpg",
    Record: ".amr",
    Video: ".mp4",
    File: ".bin",
}

_VALID_URL_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
    ".amr", ".mp3", ".wav", ".silk", ".ogg", ".flac", ".m4a",
    ".mp4", ".mov", ".mpg", ".mpeg", ".pdf", ".zip", ".bin",
}


def _comp_type_name(comp) -> str:
    """返回组件的可读类型名，用于日志与占位文本。"""
    return getattr(getattr(comp, "type", None), "value", None) or type(comp).__name__


# ------------------------
# 内容类型筛选（v0.5.0）
# ------------------------

# 全部可选内容类型（键 = 配置/命令中使用的标识，显示名用于日志与命令提示）
CONTENT_TYPES = {
    "plain": "文字",
    "command": "指令",
    "image": "图片",
    "face": "表情",
    "record": "语音",
    "video": "视频",
    "file": "文件",
    "at": "@提及",
    "other": "其他",
}

# 默认转发的内容类型：全部类型，但「指令」默认不转发（指令消息需显式勾选「指令」才转）
_DEFAULT_ALLOWED_TYPES = set(CONTENT_TYPES) - {"command"}

# 别名 → 标准键（/mf content 命令解析与配置值兼容用）。
# 中文别名与 WebUI labels 显示名一致：配置里直接填中文（如 ["文字","表情"]）也能正确解析
_CONTENT_TYPE_ALIASES = {
    "plain": "plain", "text": "plain", "文字": "plain",
    "command": "command", "cmd": "command", "指令": "command",
    "image": "image", "img": "image", "图片": "image",
    "face": "face", "sticker": "face", "emoji": "face", "表情": "face",
    "record": "record", "voice": "record", "语音": "record",
    "video": "video", "视频": "video",
    "file": "file", "文件": "file",
    "at": "at", "mention": "at", "@提及": "at", "艾特": "at",
    "other": "other", "其他": "other",
}


def _comp_content_type(comp) -> str:
    """返回单个消息组件对应的内容类型键（CONTENT_TYPES 之一）。

    用于内容类型筛选：判断该组件是否属于规则选中的转发类型。
    AtAll 继承自 At，一并归入 at。其余未显式分类的组件归入 other。
    注意：「表情」仅指 QQ 内置表情（Face 组件）；收藏的表情/表情包以图片形式
    到达，归入「图片」类型（不同协议端上报形态不一致，无法稳定区分，不重分类）。
    「指令」是消息级类型（以唤醒词开头的整条消息），由 `_filter_chain_by_types`
    统一改写判定，不在此按组件分类。"""
    if isinstance(comp, Plain):
        return "plain"
    if isinstance(comp, Image):
        return "image"
    if isinstance(comp, Face):
        return "face"
    if isinstance(comp, Record):
        return "record"
    if isinstance(comp, Video):
        return "video"
    if isinstance(comp, File):
        return "file"
    if isinstance(comp, At):
        return "at"
    return "other"


def _content_types_for(rule: dict, config) -> set:
    """解析某条规则生效的内容类型集合。

    规则级 content_types 非空时用它；为空/缺失时继承全局 default_content_types。
    两者都为空时退回「全部类型但排除指令」（与旧版行为一致，指令仍默认不转发）。
    返回 set（去重、忽略非法键）。"""
    allowed = rule.get("content_types")
    if not allowed:
        allowed = config.get("default_content_types")
    if not allowed:
        return set(_DEFAULT_ALLOWED_TYPES)
    if isinstance(allowed, str):
        allowed = [x.strip() for x in allowed.split(",") if x.strip()]
    result = set()
    for item in allowed:
        key = _CONTENT_TYPE_ALIASES.get(str(item).strip().lower())
        if key:
            result.add(key)
    return result or set(_DEFAULT_ALLOWED_TYPES)


def _filter_chain_by_types(chain, allowed: set, is_command: bool = False) -> list:
    """按内容类型集合过滤消息链，仅保留类型命中的组件。

    `is_command` 为 True 时整条消息按「指令」类型判定：勾选了「指令」才整体保留，
    否则整条过滤为空（默认不勾选→指令消息不转发）。
    返回新链；若全部组件都被过滤则返回空列表（调用方据此跳过转发）。"""
    if not chain:
        return chain
    if is_command:
        return list(chain) if "command" in allowed else []
    return [comp for comp in chain if _comp_content_type(comp) in allowed]


def _should_attach_header(rule: dict, allowed: set) -> bool:
    """判断是否前置文字形式的来源信息头。

    规则 hide_header 为 true 时不前置；否则仅当「文字」在选中类型中才前置——
    只转发图片/视频等纯媒体时，消息里不含任何文字，来源头也不附带。"""
    if rule.get("hide_header", False):
        return False
    return "plain" in allowed


# ------------------------
# 用户黑白名单（按发送者过滤）
# ------------------------

# 生效的名单模式（规则级另支持 inherit = 继承全局）
_SENDER_FILTER_MODES = ("off", "blacklist", "whitelist")
_SENDER_FILTER_MODE_TEXT = {"off": "不过滤", "blacklist": "黑名单", "whitelist": "白名单"}

# 命令里可直接输入的模式别名（中文与英文都认）
_SENDER_FILTER_MODE_ALIASES = {
    "off": "off", "none": "off", "关闭": "off", "不过滤": "off",
    "blacklist": "blacklist", "black": "blacklist", "黑名单": "blacklist", "黑": "blacklist",
    "whitelist": "whitelist", "white": "whitelist", "白名单": "whitelist", "白": "whitelist",
    "inherit": "inherit", "继承": "inherit", "继承全局": "inherit",
}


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


def _sender_filter_for(rule, config) -> tuple[str, list[str]]:
    """解析某条规则生效的用户名单过滤 (模式, 条目)。

    规则级 sender_filter_mode 为 inherit（或缺失）时继承全局模式；规则级名单非空时
    覆盖全局名单，留空继承全局名单。"""
    if isinstance(rule, dict):
        rule_mode = str(rule.get("sender_filter_mode") or "inherit").strip().lower()
        mode = (
            rule_mode
            if rule_mode in _SENDER_FILTER_MODES
            else _sender_filter_mode(config.get("sender_filter_mode", "off"))
        )
        entries = _unwrap_sender_entries(rule.get("sender_filter_list")) or _unwrap_sender_entries(
            config.get("sender_filter_list")
        )
        return mode, entries
    return (
        _sender_filter_mode(config.get("sender_filter_mode", "off")),
        _unwrap_sender_entries(config.get("sender_filter_list")),
    )


# ------------------------
# 指令识别（唤醒词 / 指令消息）
# ------------------------

# 默认唤醒词：插件未配置、AstrBot 全局也未配置时兜底
_DEFAULT_COMMAND_PREFIX = "/"

def _parse_wake_prefixes(raw) -> list[str]:
    """解析 AstrBot 全局唤醒词（text / list 均可），返回去重后按长度倒序的列表。

    长唤醒词排在前面，保证「/mf」这类长唤醒词优先于「/」匹配，指令名不会被拆错。"""
    if not raw:
        return []
    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = [str(raw)]
    out: list[str] = []
    for item in items:
        for piece in str(item).splitlines():
            prefix = piece.strip()
            if prefix and prefix not in out:
                out.append(prefix)
    return sorted(out, key=len, reverse=True)


def _global_wake_prefixes() -> list[str]:
    """读取 AstrBot 全局唤醒词（wake_prefix，通常为 ["/"]）。

    唤醒词只跟随框架配置，插件不提供额外前缀设置；每次判定现读，框架改了立即生效。"""
    try:
        from astrbot.core import astrbot_config
        prefixes = _parse_wake_prefixes(astrbot_config.get("wake_prefix"))
    except Exception as exc:  # 全局配置不可用时退回默认唤醒词，不影响转发
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取 AstrBot 唤醒词失败，改用默认唤醒词：{exc}")
        prefixes = []
    return prefixes or [_DEFAULT_COMMAND_PREFIX]


def _leading_plain_text(chain) -> str:
    """取消息链开头连续的文字内容（跳过在前的 @ / 引用回复等非文字组件）。

    识别指令必须在原始消息链上做：AstrBot 唤醒阶段会把唤醒词从 message_str 里摘掉，
    消息「/help」到达插件时 message_str 已变成「help」，只有链上还留着完整文本。"""
    parts: list[str] = []
    for comp in chain or []:
        if isinstance(comp, Plain):
            parts.append(comp.text or "")
            continue
        if parts:
            break
        # 群里「@机器人 /help」、私聊「引用某条消息后 /help」同样是指令
        if isinstance(comp, At) or _comp_type_name(comp) == "Reply":
            continue
        break
    return "".join(parts).strip()


def _match_wake_prefix(text: str, prefixes: list[str]) -> tuple[str, str] | None:
    """判断文本是否以唤醒词开头，返回 (唤醒词, 指令名)；不是指令返回 None。

    原文与 NFKC 归一化文本都比对一次，兼容中文输入法打出的全角「／」「！」；
    只有唤醒词、唤醒词后没有指令名的消息（如单独一个「/」）不算指令。"""
    if not text or not prefixes:
        return None
    candidates = [text]
    normalized = unicodedata.normalize("NFKC", text)
    if normalized != text:
        candidates.append(normalized)
    for cand in candidates:
        cand = cand.lstrip()
        for prefix in sorted(prefixes, key=len, reverse=True):
            for wake in {prefix, unicodedata.normalize("NFKC", prefix)}:
                if not wake or not cand.startswith(wake):
                    continue
                rest = cand[len(wake):].strip()
                if not rest:
                    continue
                return wake, rest.split()[0]
    return None


def _command_info_of_chain(chain, prefixes: list[str]) -> tuple[str, str] | None:
    """识别消息链是否为指令消息，返回 (唤醒词, 指令名)；不是指令返回 None。"""
    return _match_wake_prefix(_leading_plain_text(chain), prefixes)


# ------------------------
# 合并转发（聊天记录）展开
# ------------------------

# 无法展开 / 目标平台不支持合并转发时的文本占位
_FORWARD_PLACEHOLDER = "[聊天记录]"

# AstrBot 中可直接发送 Nodes（合并转发）的目标平台适配器类型
_NODES_TARGET_PLATFORMS = {"aiocqhttp", "satori"}

# 合并记录的发送方式（配置 forward_send_mode）：自动 / 一律优先原生 / 一律重建
_FORWARD_SEND_MODES = {"auto", "native", "rebuild"}

# 支持协议端原生转发（forward_group_single_msg / forward_friend_single_msg）的平台类型。
# 这两个 action 是 OneBot 11 扩展，satori 等其它适配器没有对应通路。
_NATIVE_FORWARD_PLATFORMS = {"aiocqhttp"}

# 合并转发嵌套层数的默认上限（含最外层记录，合计 3 层）。
#
# 下面只记录各协议端的实测行为，不对 QQ 服务端本身能接受几层下结论：
#
# - NapCat（packages/napcat-onebot/action/msg/SendMsg.ts，uploadForwardedNodesPacket）
#   `}, dp: number = 0)` 递归解析节点，循环开头 `if (dp >= 3) { logWarn('转发消息深度
#   超过3层，将停止解析！'); break; }` —— 超过 3 层时静默截断，第 4 层内容被丢弃，
#   消息本身仍会发出。
#   https://github.com/NapNeko/NapCatQQ/blob/main/packages/napcat-onebot/action/msg/SendMsg.ts
#
# - SnowLuma（runtime/index.mjs，parseForwardNodes / expandForwardTreeForTarget）
#   `var MAX_FORWARD_DEPTH = 3;` … `if (depth >= MAX_FORWARD_DEPTH) throw new
#   MessageElementValidationError('INVALID_FIELD', 'forward nesting depth exceeds 3')`
#   —— 发送前本地校验，超过 3 层直接报错，整条转发失败。
#
# - LLOneBot（src/onebot11/transform/message/outgoing.ts，transformOutgoingSegments）
#   递归处理 `node` 段内容，不做层数校验，上限交由 QQ 服务端处理。
#
# 插件默认按 3 处理，是为了在这些协议端上都能正常发出；需要更深嵌套时可调大配置，
# 实际能收到几层取决于目标协议端与 QQ 服务端。
_FORWARD_LAYER_LIMIT = 3

# 配置 forward_max_depth 的语义是「最多保留几层（含最外层记录）」，默认 3。
_FORWARD_TOTAL_DEPTH = 3

# 配置项允许的总层数范围（防御式钳制，避免异常值构造出超大嵌套）
_FORWARD_TOTAL_DEPTH_MIN = 1
_FORWARD_TOTAL_DEPTH_LIMIT = 10

# 内部展开函数用的「还能再展开几层」默认值 = 总层数 - 1（最外层已经用掉一层）。
# 旧版配置的语义正是这个值，故保留同名常量供函数签名使用。
_FORWARD_MAX_DEPTH = _FORWARD_TOTAL_DEPTH - 1

# 合并转发卡片最多展示的预览行数（QQ 卡片模板上限）与单行正文最大长度
_FORWARD_PREVIEW_MAX_LINES = 4
_FORWARD_PREVIEW_MAX_CHARS = 40

# 聊天记录节点昵称本身就是 QQ 号时可直接采用的形态（5~12 位、不以 0 开头）
_FORWARD_NUMERIC_UIN_RE = re.compile(r"[1-9]\d{4,11}")


class _ForwardNodes(Nodes):
    """合并转发组件：自定义 OneBot 序列化。

    AstrBot 内置 `Nodes.to_dict` 不携带节点时间、也不支持节点内嵌套聊天记录；
    aiocqhttp 适配器对 `Nodes` 直接调用 `to_dict()`，因此覆写该方法生成目标协议端
    可直接上传的 payload（保留原始发送时间，嵌套记录输出为嵌套 node 数组）。

    同时携带 `news` 预览行：协议端自动生成预览时，嵌套聊天记录节点会显示成
    「[消息]」、JSON 卡片会显示成「[JSON消息]」，显式给出预览文本才能与 QQ
    原生转发卡片一致。`news` 是 NapCat / SnowLuma 等 OneBot 实现支持的扩展参数，
    不支持的实现会忽略它。"""

    # 卡片预览模式（配置 forward_card_preview：title / source / off，默认 source）
    card_preview_mode: str = "source"

    async def to_dict(self) -> dict:
        payload = {
            "messages": [
                await _node_to_onebot_dict(node, self.card_preview_mode) for node in self.nodes
            ],
        }
        news = _forward_preview_news(self.nodes, self.card_preview_mode)
        if news:
            payload["news"] = news
        return payload


# 聊天记录里内嵌的「聊天记录」卡片（QQ 合并转发卡片 XML：serviceID=35 / action=viewMultiMsg）
_FORWARD_CARD_RESID_RE = re.compile(r'm_resid="([^"]*)"')
_FORWARD_CARD_FILE_RE = re.compile(r'm_fileName="([^"]*)"')
_FORWARD_CARD_COUNT_RE = re.compile(r'tSum="(\d+)"')
_FORWARD_CARD_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)
_FORWARD_CARD_TAG_RE = re.compile(r"<[^>]+>")

# 卡片里能带过去的内容只有 QQ 卡片本身显示的预览行（第一条 title 是记录名）
_FORWARD_CARD_PREVIEW_MAX_LINES = 4
_FORWARD_CARD_PREVIEW_MAX_CHARS = 80


class _RawXmlCard(BaseMessageComponent):
    """原样保留的「聊天记录」卡片（XML 段）。

    AstrBot 没有 Xml 组件，卡片外壳无法用 Json 表达；而重建内容又常常取不到（QQ 在二次
    转发时会把内层记录降级成只有 `m_fileName` 的卡片）。此时把原始 XML 原样发出去，至少
    能保住卡片外观、标题与条数——接收方点开能否看到内容取决于服务端是否还留有该记录。
    覆写 `toDict` 是因为 aiocqhttp 适配器对未知组件正是调它。"""

    type: ComponentType = ComponentType.Unknown
    raw: str

    def __init__(self, raw: str, **kwargs) -> None:
        super().__init__(raw=raw, **kwargs)

    def toDict(self) -> dict:
        return {"type": "xml", "data": {"data": self.raw}}


class _ForwardCardRef:
    """聊天记录里待解析的「聊天记录」卡片占位。

    节点内容是一张聊天记录卡片（XML `action=viewMultiMsg`）时，协议端只给卡片外壳：
    标题、条数、预览行与两个资源句柄，**不含完整消息内容**。`m_resid` 有值时可以直接当
    合并转发 resId 再拉一次；为空（记录被二次转发时很常见）时只能拿 `m_fileName` 试一次。
    两者都取不到说明协议端与机器人账号都读不到这份内容，此时把原始 XML 原样发出去，
    保住卡片外观、标题与条数（内容能否点开取决于服务端是否还留着这份记录）；只有连原始
    XML 都没有时才降级为标题 + 预览行的文字占位。"""

    __slots__ = ("title", "count", "previews", "file_name", "resid", "raw")

    def __init__(
        self,
        title: str,
        count: int,
        previews: list[str],
        file_name: str,
        resid: str,
        raw: str = "",
    ) -> None:
        self.title = title
        self.count = count
        self.previews = previews
        self.file_name = file_name
        self.resid = resid
        self.raw = raw


def _forward_card_resid(raw: str) -> str:
    """取「聊天记录」卡片 XML 里的 resId（非空时可直接当合并转发 id 用）。"""
    match = _FORWARD_CARD_RESID_RE.search(raw or "")
    return match.group(1).strip() if match else ""


def _forward_card_line(raw: str, limit: int = _FORWARD_CARD_PREVIEW_MAX_CHARS) -> str:
    """把卡片里的一段 `<title>` 归一化为单行文本（去标签、解实体、折叠空白、截断）。"""
    text = " ".join(unescape(_FORWARD_CARD_TAG_RE.sub("", raw or "")).split())
    return text[:limit] + "…" if len(text) > limit else text


def _forward_card_ref(raw: str) -> _ForwardCardRef:
    """解析「聊天记录」卡片 XML，返回带标题 / 条数 / 预览行 / 资源句柄的占位。

    卡片里第一个 `<title size="34">` 是记录名，其后的 `<title size="26">` 是 QQ 卡片上
    显示的预览行（真实消息片段），这两部分即这份记录对协议端可见的全部内容。"""
    lines = [line for line in (_forward_card_line(t) for t in _FORWARD_CARD_TITLE_RE.findall(raw or "")) if line]
    title = lines[0][:60] if lines else ""
    count_match = _FORWARD_CARD_COUNT_RE.search(raw or "")
    file_match = _FORWARD_CARD_FILE_RE.search(raw or "")
    return _ForwardCardRef(
        title=title,
        count=int(count_match.group(1)) if count_match else 0,
        previews=lines[1 : _FORWARD_CARD_PREVIEW_MAX_LINES + 1],
        file_name=file_match.group(1).strip() if file_match else "",
        resid=_forward_card_resid(raw),
        raw=raw or "",
    )


def _forward_card_text(card: _ForwardCardRef) -> str:
    """把拉不到内容的聊天记录卡片渲染为文字占位（标题 + 条数 + 卡片自带的预览行）。"""
    text = _FORWARD_PLACEHOLDER
    if card.title:
        text += f" {card.title}"
    if card.count > 0:
        text += f"（{card.count}条）"
    if card.previews:
        text += "\n" + "\n".join(f"· {line}" for line in card.previews)
    return text


def _sole_nested_forward(content: list[BaseMessageComponent]) -> Nodes | None:
    """节点内容只有一条合并转发时返回它。

    OneBot 协议端只支持「节点内容 = 纯嵌套 node 数组」这种嵌套形式；节点内混排文本
    与嵌套转发无法表达，调用方需降级为文本占位。"""
    if len(content) == 1 and isinstance(content[0], Nodes):
        return content[0]
    return None


async def _component_to_onebot_segment(comp: BaseMessageComponent) -> dict:
    """把节点内容里的一个组件序列化为 OneBot 消息段（与 AstrBot 内置逻辑保持一致）。"""
    if isinstance(comp, Image | Record):
        # 媒体段必须转 base64 内嵌：源端 URL 是短效的，目标端下载时往往已过期
        bs64 = await comp.convert_to_base64()
        return {"type": comp.type.lower(), "data": {"file": f"base64://{bs64}"}}
    if isinstance(comp, Plain):
        return await comp.to_dict()
    if isinstance(comp, File):
        return await comp.to_dict()
    if isinstance(comp, Nodes | Node):
        # 混排场景无法用嵌套 node 数组表达，降级为文本占位（避免生成打不开的卡片）
        return {"type": "text", "data": {"text": _FORWARD_PLACEHOLDER}}
    return comp.toDict()


# 卡片 prompt 的来源前缀（如「[QQ小程序]」「【分享】」），取纯标题时需要剥离
_CARD_PROMPT_BRACKETS = (("[", "]"), ("【", "】"))

# 卡片预览模式：title=仅标题 / source=来源 + 标题（原始 prompt 原样）/ off=不显示
_CARD_PREVIEW_TITLE = "title"
_CARD_PREVIEW_SOURCE = "source"
_CARD_PREVIEW_OFF = "off"


def _normalize_card_preview_mode(value) -> str:
    """归一化卡片预览模式；未知值（含旧版非字符串存储）回退为来源 + 标题（默认）。"""
    mode = str(value or "").strip().lower()
    if mode in (_CARD_PREVIEW_TITLE, _CARD_PREVIEW_OFF):
        return mode
    return _CARD_PREVIEW_SOURCE


def _collapse_preview_text(value) -> str:
    """把预览文本折叠为单行（合并连续空白并去掉首尾空格）。"""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _strip_card_prefix(text: str) -> str:
    """去掉卡片 prompt 的来源前缀（如「[QQ小程序]」「【分享】」），返回正文。"""
    value = (text or "").strip()
    for left, right in _CARD_PROMPT_BRACKETS:
        if value.startswith(left):
            end = value.find(right)
            return value[end + 1 :].strip() if end > 0 else ""
    return value


def _json_card_data(comp: Json) -> dict:
    """解析 JSON 卡片的 data 字段（字符串时按 JSON 解析），非法时返回空 dict。"""
    data = comp.data
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return {}
    return data if isinstance(data, dict) else {}


def _json_card_title(comp: Json) -> str:
    """从 JSON 卡片里取卡片标题（取不到返回空字符串）。

    只读取标题字段：分享卡的 `meta.news.title`、小程序卡的 `prompt` 正文（去掉
    来源前缀）、其它卡片的 `meta.<类型>.title`。简介、来源、上传者、跳转链接等
    字段一律不读取，避免把卡片里的其它信息带到目标会话。"""
    data = _json_card_data(comp)
    if not data:
        return ""
    meta = data.get("meta")
    if isinstance(meta, dict):
        news = meta.get("news")
        if isinstance(news, dict):
            title = _collapse_preview_text(news.get("title"))
            if title:
                return title
    title = _collapse_preview_text(
        _strip_card_prefix(_collapse_preview_text(data.get("prompt")))
    )
    if title:
        return title
    if isinstance(meta, dict):
        for item in meta.values():
            if isinstance(item, dict):
                title = _collapse_preview_text(item.get("title"))
                if title:
                    return title
    return ""


def _json_card_source_text(comp: Json) -> str:
    """取卡片原本传递的预览文本（`prompt` 原样，保留「[QQ小程序]」等来源前缀）。

    `prompt` 为空时回退为标题，避免整张卡片退化成「[卡片消息]」。"""
    prompt = _collapse_preview_text(_json_card_data(comp).get("prompt"))
    return prompt or _json_card_title(comp)


def _json_card_preview_text(comp: Json, mode: str) -> str:
    """按预览模式取卡片的预览文本（off 模式返回空字符串）。"""
    if mode == _CARD_PREVIEW_SOURCE:
        return _json_card_source_text(comp)
    if mode == _CARD_PREVIEW_TITLE:
        return _json_card_title(comp)
    return ""


def _component_preview_text(
    comp: BaseMessageComponent, card_preview_mode: str = _CARD_PREVIEW_SOURCE
) -> str:
    """返回单个组件在合并转发卡片预览里的文本（对齐 QQ / 协议端的展示习惯）。"""
    if isinstance(comp, Plain):
        return " ".join(str(comp.text or "").split())
    if isinstance(comp, Image):
        return "[图片]"
    if isinstance(comp, Record):
        return "[语音]"
    if isinstance(comp, Video):
        return "[视频]"
    if isinstance(comp, File):
        return f"[文件]{comp.name}" if comp.name else "[文件]"
    if isinstance(comp, Face):
        return "[表情]"
    if isinstance(comp, At):
        qq = str(getattr(comp, "qq", "") or "").strip()
        if qq == "all":
            return "@全体成员"
        return f"@{comp.name or qq}"
    if isinstance(comp, Json):
        text = _json_card_preview_text(comp, _normalize_card_preview_mode(card_preview_mode))
        return text or "[卡片消息]"
    if isinstance(comp, Nodes | Node | Forward):
        return _FORWARD_PLACEHOLDER
    if isinstance(comp, _RawXmlCard):
        return _FORWARD_PLACEHOLDER
    return "[消息]"


def _forward_preview_news(
    nodes: list[Node], card_preview_mode: str = _CARD_PREVIEW_SOURCE
) -> list[dict]:
    """生成合并转发卡片的预览行（OneBot send_*_forward_msg 的 news 扩展参数）。

    协议端默认按节点内容自动生成预览，但嵌套聊天记录节点没有可预览的消息段
    （显示成「[消息]」）、JSON 卡片显示成「[JSON消息]」。这里按 QQ 的展示习惯
    重新生成：嵌套记录固定为「[聊天记录]」；卡片按 card_preview_mode 显示原始
    文本或标题（off 模式统一「[卡片消息]」）；只保留前 4 行，超长正文截断。返回空列表
    表示无需携带预览参数。"""
    news = []
    for node in nodes[:_FORWARD_PREVIEW_MAX_LINES]:
        preview = " ".join(
            text
            for text in (
                _component_preview_text(comp, card_preview_mode) for comp in node.content or []
            )
            if text
        )
        if len(preview) > _FORWARD_PREVIEW_MAX_CHARS:
            preview = preview[:_FORWARD_PREVIEW_MAX_CHARS] + "…"
        nickname = str(node.name or node.uin or "").strip()
        if nickname and preview:
            text = f"{nickname}: {preview}"
        else:
            text = nickname or preview or "[消息]"
        news.append({"text": text})
    return news


async def _node_to_onebot_dict(
    node: Node, card_preview_mode: str = _CARD_PREVIEW_SOURCE
) -> dict:
    """把单个合并转发节点序列化为 OneBot node 段（含原始发送时间）。"""
    data = {"user_id": str(node.uin or "0"), "nickname": node.name or ""}
    if isinstance(node.time, int) and node.time > 0:
        data["time"] = node.time
    nested = _sole_nested_forward(node.content or [])
    if nested is not None:
        nested_mode = getattr(nested, "card_preview_mode", card_preview_mode)
        data["content"] = [
            await _node_to_onebot_dict(n, nested_mode) for n in nested.nodes
        ]
        # 内层聊天记录卡片的预览同样受 news 控制（协议端只能给出昵称或 [消息]）
        inner_news = _forward_preview_news(nested.nodes, nested_mode)
        if inner_news:
            data["news"] = inner_news
    else:
        data["content"] = [await _component_to_onebot_segment(c) for c in node.content or []]
    return {"type": "node", "data": data}


def _nodes_without_nested(nodes: Nodes, *, card_preview_mode: str = _CARD_PREVIEW_SOURCE) -> _ForwardNodes:
    """把节点内未展开的嵌套聊天记录降级为文本占位（透传源 resId 只会生成坏卡片）。

    `Forward` 与 `Nodes` / `Node` 都要降级：层数上限耗尽时节点里残留的正是
    `Forward(源会话 resId)`，原样序列化会给目标端一个打不开的卡片。"""
    rebuilt = []
    for node in nodes.nodes:
        content = [
            Plain(text=_FORWARD_PLACEHOLDER) if isinstance(c, Nodes | Node | Forward) else c
            for c in node.content or []
        ]
        rebuilt.append(Node(content=content, uin=node.uin, name=node.name, time=node.time))
    return _ForwardNodes(rebuilt, card_preview_mode=card_preview_mode)


def _forward_card_resolver(
    event,
    *,
    keep_time: bool,
    depth: int,
    card_preview_mode: str,
    avatar_resolver: Callable[[str], Awaitable[dict]] | None,
) -> Callable[[_ForwardCardRef], Awaitable[Nodes | None]]:
    """构造「聊天记录卡片 → 真正的嵌套记录」解析器（先 resId，再资源文件名）。

    两种句柄都拉不到时返回 None，由调用方保留卡片的标题与条数降级为文字占位。"""

    async def _resolve(card: _ForwardCardRef) -> Nodes | None:
        if depth < 0:
            # 与 forward 段的层数上限保持一致：再展开一层就超出协议端的嵌套层数
            return None
        for handle in (card.resid, card.file_name):
            if not handle:
                continue
            nested = await _fetch_forward_nodes(
                event,
                handle,
                keep_time=keep_time,
                depth=depth,
                card_preview_mode=card_preview_mode,
                avatar_resolver=avatar_resolver,
                log_failure=False,
            )
            if nested is not None:
                return nested
        logger.debug(
            f"[astrbot_plugin_msg_forward_cc] 聊天记录卡片内容取不到，保留标题占位："
            f"{card.title or '(无标题)'}（{card.count}条，"
            f"resid={card.resid[:12] or '空'}，file={card.file_name or '空'}）"
        )
        return None

    return _resolve


async def _expand_nested_forwards(
    event,
    nodes: Nodes,
    *,
    keep_time: bool,
    depth: int,
    card_preview_mode: str = _CARD_PREVIEW_SOURCE,
    avatar_resolver: Callable[[str], Awaitable[dict]] | None = None,
    rebuild_card: bool = False,
) -> _ForwardNodes:
    """递归展开节点内嵌套的聊天记录；层数超限或拉取失败时降级为文本占位。"""
    if depth <= 0:
        return _nodes_without_nested(nodes, card_preview_mode=card_preview_mode)
    rebuilt = []
    for node in nodes.nodes:
        content: list[BaseMessageComponent] = []
        for comp in node.content or []:
            if not isinstance(comp, Forward):
                content.append(comp)
                continue
            nested_id = str(getattr(comp, "id", "") or "")
            nested = (
                await _fetch_forward_nodes(
                    event,
                    nested_id,
                    keep_time=keep_time,
                    depth=depth - 1,
                    card_preview_mode=card_preview_mode,
                    avatar_resolver=avatar_resolver,
                    rebuild_card=rebuild_card,
                )
                if nested_id
                else None
            )
            content.append(nested if nested is not None else Plain(text=_FORWARD_PLACEHOLDER))
        rebuilt.append(Node(content=content, uin=node.uin, name=node.name, time=node.time))
    return _ForwardNodes(rebuilt, card_preview_mode=card_preview_mode)


def _onebot_bot_of(event) -> object | None:
    """取事件所属的 OneBot 协议端实例（Forward 组件只会由 OneBot 平台产生）。"""
    bot = getattr(event, "bot", None)
    if bot is not None and hasattr(bot, "call_action"):
        return bot
    return None


def _unwrap_onebot_data(ret) -> dict:
    """把 OneBot action 返回值归一化为 data 字典（部分实现直接返回 data）。"""
    if not isinstance(ret, dict):
        return {}
    data = ret.get("data")
    if isinstance(data, dict):
        return data
    return ret


def _forward_messages_of(payload) -> list:
    """从 get_forward_msg 返回值中取出节点消息列表。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("messages", "message", "content"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _normalize_member_name(name: str) -> str:
    """把群名片 / 昵称归一化为比对键：全角转半角、大小写统一、去掉空格与 Emoji 标点。

    名字一个来自聊天记录归档、一个来自群成员列表，同一个人的字符串常因全半角、
    Emoji、零宽字符或首尾空白而不相等，严格比对会大面积漏配，故只保留字母与数字
    参与比对（汉字属字母类不受影响）。"""
    text = unicodedata.normalize("NFKC", str(name or "")).casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in ("L", "N"))


def _member_uin_index(name_map: dict) -> dict[str, str]:
    """把「显示名 → QQ 号」名册转成归一化索引（归一化后撞名且 QQ 号不同则丢弃）。"""
    owners: dict[str, set[str]] = {}
    for name, uin in (name_map or {}).items():
        key = _normalize_member_name(name)
        value = str(uin or "").strip()
        if key and value:
            owners.setdefault(key, set()).add(value)
    return {key: next(iter(values)) for key, values in owners.items() if len(values) == 1}


def _forward_node_sender_name(msg: dict) -> str:
    """取聊天记录节点的发送者显示名（群名片优先、昵称兜底，兼容 node 包裹格式）。"""
    for holder in (msg.get("data"), msg):
        if not isinstance(holder, dict):
            continue
        sender = holder.get("sender") if isinstance(holder.get("sender"), dict) else {}
        for key in ("card", "nickname"):
            value = str(sender.get(key) or "").strip()
            if value:
                return value
        for key in ("nickname", "name"):
            value = str(holder.get(key) or "").strip()
            if value:
                return value
    return ""


def _forward_node_sender_group(msg: dict) -> str:
    """取聊天记录节点消息的来源群号（非群消息返回空串）。"""
    for holder in (msg, msg.get("data")):
        if not isinstance(holder, dict):
            continue
        group_id = holder.get("group_id")
        if group_id:
            return str(group_id)
    return ""


def _set_forward_node_sender_uin(msg: dict, uin: str) -> None:
    """回写节点消息发送者的 QQ 号（同时覆盖顶层与 node 包裹格式的字段）。"""
    for holder in (msg, msg.get("data")):
        if not isinstance(holder, dict):
            continue
        holder["user_id"] = uin
        sender = holder.get("sender")
        if isinstance(sender, dict):
            sender["user_id"] = uin


def _forward_record_uins(messages: list) -> list[str]:
    """取每条节点当前携带的发送者 QQ 号（缺失记空串）。"""
    uins: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        uin = ""
        for holder in (msg, msg.get("data")):
            if isinstance(holder, dict) and holder.get("user_id"):
                uin = str(holder["user_id"]).strip()
                break
        uins.append(uin)
    return uins


def _forward_record_identity_lost(uins: list[str]) -> bool:
    """整条记录的发送者身份是否已被协议端抹平（只有抹平才需要按昵称反查补救）。

    协议端读不出真实身份时，所有节点会共用同一个占位 QQ 号；各节点自带不同 QQ 号则
    说明身份还在——这时按昵称改写只会把正确值改错（改过名后旧昵称被他人占用、昵称
    恰好是别人的 QQ 号等），故整条记录放弃反查。"""
    known = [uin for uin in uins if uin]
    return not known or len(set(known)) == 1


async def _resolve_forward_sender_uins(
    messages: list,
    name_map_lookup: Callable[[str], Awaitable[dict]] | None,
) -> int:
    """把聊天记录节点发送者 QQ 号修正为真实值（尽力而为），返回修正条数。

    部分协议端（如 SnowLuma）读取合并转发时会把所有节点的发送者 user_id 写成同一个
    占位值，QQ 端取不到头像；这里按发送者显示名反查真实 QQ 号，只采用唯一匹配。
    反查顺序：记录来源群名册（精确 → 归一化）→ 全群名册（由 name_map_lookup 在来源群
    查不到时回退）→ 昵称本身是 QQ 号时直接采用。机器人不在来源群、昵称重名或取不到
    成员列表时保持原值，由调用方按协议端返回的信息发送；记录自带真实 QQ 号时整条跳过。"""
    if not messages or name_map_lookup is None:
        return 0
    if not _forward_record_identity_lost(_forward_record_uins(messages)):
        logger.info(
            "ℹ️ [astrbot_plugin_msg_forward_cc] 聊天记录自带真实发送者 QQ 号，跳过头像反查"
        )
        return 0
    group_maps: dict[str, tuple[dict, dict]] = {}

    async def _maps_of(group_id: str) -> tuple[dict, dict]:
        """取某来源群的（原始名册, 归一化索引）；空群号表示只查全群名册。"""
        if group_id not in group_maps:
            try:
                raw = await name_map_lookup(group_id) or {}
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 取群 {group_id or '全群'} 成员名册失败，头像反查跳过该群：{e}")
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            group_maps[group_id] = (raw, _member_uin_index(raw))
        return group_maps[group_id]

    fixed = 0
    total = 0
    missed: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        name = _forward_node_sender_name(msg)
        if not name:
            continue
        total += 1
        raw_map, index = await _maps_of(_forward_node_sender_group(msg))
        key = _normalize_member_name(name)
        uin = str(raw_map.get(name) or "").strip()
        if not uin and key:
            uin = index.get(key, "")
        if not uin and _FORWARD_NUMERIC_UIN_RE.fullmatch(key):
            # 部分记录的昵称本身就是 QQ 号，没有名册可查时直接采用
            uin = key
        if uin:
            _set_forward_node_sender_uin(msg, uin)
            fixed += 1
        elif len(missed) < 3:
            missed.append(name)
    if total:
        sample = f"，未命中示例：{'、'.join(missed)}" if missed else ""
        logger.info(
            f"ℹ️ [astrbot_plugin_msg_forward_cc] 聊天记录头像反查：{total} 个发送者，补回 {fixed} 个{sample}"
        )
    return fixed


def _media_url_in_segment(data: dict) -> str:
    """取 OneBot 媒体段 data 中可下载的 http(s) URL（url 优先，file 为 URL 时兜底）。"""
    for key in ("url", "file"):
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return ""


class _ForwardInlineRef:
    """聊天记录里内联下发的嵌套记录（协议端已把内层节点递归展开在消息段里）。

    NapCat 的 get_forward_msg 有两种下发形式：`forward` 段的 `data.content`，以及更深层
    记录的 `node` 段。两种都带着真正的内层节点，但段上的 `id` 只是转发内的消息短 ID，
    拿它再调 get_forward_msg 必然失败——只保留 id 会把这层内容整段丢掉。这里先占位保存
    原始节点列表，由 `_build_forward_nodes` 在异步层重建为嵌套 Nodes。"""

    __slots__ = ("content",)

    def __init__(self, content: list) -> None:
        self.content = content


class _ForwardFileRef:
    """聊天记录里待解析下载直链的群文件段。

    群文件消息段一般只带 file_id、没有直链，重建聊天记录时无法直接变成 File 组件；
    这里先占位保存，由 `_build_forward_nodes` 在异步层用 get_group_file_url 换 URL，
    换不到（机器人不在文件所属群等）再降级为文字占位。"""

    __slots__ = ("name", "file_id", "busid")

    def __init__(self, name: str, file_id: str, busid: object = None) -> None:
        self.name = name
        self.file_id = file_id
        self.busid = busid


async def _resolve_group_file_url(
    bot: object | None, group_id: str, file_id: str, busid: object = None
) -> str | None:
    """调 get_group_file_url 把群文件 file_id 换成可下载直链，失败返回 None。

    机器人不在文件所属群时协议端会直接拒绝（如 SnowLuma 返回「非群成员」），
    调用方据此换其它群 / busid 兜底，仍失败则降级为文字占位。"""
    if bot is None or not file_id:
        return None
    params: dict = {"file_id": file_id}
    try:
        if not group_id:
            return None
        params["group_id"] = int(group_id)
    except (TypeError, ValueError):
        return None
    try:
        busid_value = int(busid) if busid not in (None, "") else 0
    except (TypeError, ValueError):
        busid_value = 0
    if busid_value > 0:
        params["busid"] = busid_value
    try:
        data = _unwrap_onebot_data(await bot.call_action("get_group_file_url", **params))
    except Exception as e:
        logger.debug(
            f"[astrbot_plugin_msg_forward_cc] 群文件直链获取失败（群 {group_id}，文件 {file_id}）：{e}"
        )
        return None
    url = str(data.get("url") or "").strip()
    return url if url.startswith(("http://", "https://")) else None


def _forward_segment_to_components(seg, *, rebuild_card: bool = False) -> list:
    """把合并转发节点里的一个 OneBot 消息段转换为 AstrBot 组件。

    只重建目标端可安全发送的类型：At 转文本（历史内容里的 @ 不应触发目标群成员
    解析）；内嵌的「聊天记录」卡片默认按原样保留为 xml 段（`rebuild_card=False`），
    开启后保留为待解析占位、由异步层再拉一次内容（AstrBot 无 Xml 组件）；其它卡片
    转文本占位。"""
    if not isinstance(seg, dict):
        return []
    seg_type = str(seg.get("type") or "")
    data = seg.get("data")
    if not isinstance(data, dict):
        data = {}

    if seg_type == "node":
        # NapCat 把更深层的嵌套记录放成 node 段（正文在 data.message / data.content）。
        # 段本身没有可发送的正文，直接丢弃会让这一层记录整段消失；这里的列表是该节点的
        # 正文而非节点列表，故按单节点包一层以保留发送者信息。
        nested_segments = data.get("message")
        if not isinstance(nested_segments, list):
            nested_segments = data.get("content")
        if isinstance(nested_segments, list) and nested_segments:
            return [
                _ForwardInlineRef(
                    [
                        {
                            "sender": {
                                "user_id": data.get("user_id") or data.get("uin") or "",
                                "nickname": data.get("nickname") or data.get("name") or "",
                            },
                            "time": data.get("time"),
                            "message": nested_segments,
                        }
                    ]
                )
            ]
        return [Plain(text=_FORWARD_PLACEHOLDER)]
    if seg_type in ("text", "plain"):
        text = data.get("text")
        return [Plain(text=str(text))] if text else []
    if seg_type == "image":
        url = _media_url_in_segment(data)
        return [Image(file=url, url=url)] if url else [Plain(text="[图片]")]
    if seg_type == "record":
        url = _media_url_in_segment(data)
        return [Record(file=url, url=url)] if url else [Plain(text="[语音]")]
    if seg_type == "video":
        url = _media_url_in_segment(data)
        return [Video(file=url, url=url)] if url else [Plain(text="[视频]")]
    if seg_type == "file":
        name = str(data.get("name") or data.get("file_name") or data.get("file") or "文件")
        url = _media_url_in_segment(data)
        if url:
            return [File(name=name, url=url)]
        file_id = str(data.get("file_id") or data.get("id") or "").strip()
        if file_id:
            # 群文件段只有 file_id：留给异步层换直链，换到才重建 File（聊天记录里的文件才能原样转发）
            return [_ForwardFileRef(name, file_id, data.get("busid"))]
        return [Plain(text=f"[文件:{name}]")]
    if seg_type == "at":
        qq = str(data.get("qq") or "").strip()
        if qq == "all":
            return [Plain(text="@全体成员")]
        label = str(data.get("name") or "").strip() or qq
        return [Plain(text=f"@{label}")] if label else []
    if seg_type == "face":
        try:
            return [Face(id=int(data.get("id")))]
        except (TypeError, ValueError):
            return []
    if seg_type == "json":
        raw = data.get("data")
        if isinstance(raw, (dict, str)) and raw:
            try:
                return [Json(data=raw)]
            except Exception:
                return [Plain(text="[卡片消息]")]
        return [Plain(text="[卡片消息]")]
    if seg_type == "xml":
        raw = str(data.get("data") or "")
        if "聊天记录" in raw or "viewMultiMsg" in raw:
            # 默认原样保留卡片外壳：内容往往已被服务端丢弃，重建只能得到文字占位，
            # 而原样转发至少保住卡片外观、标题与条数
            if not rebuild_card:
                return [_RawXmlCard(raw)]
            # 开启重建：卡片只有标题与资源句柄，resid / m_fileName 由异步层再试一次
            return [_forward_card_ref(raw)]
        return [Plain(text="[卡片消息]")]
    if seg_type == "forward":
        # 嵌套聊天记录优先用协议端随段下发的 content（已递归解析好的内层节点）；只保留
        # resId 会丢掉这些内容、再去拉一个不可用的短 ID，更深层只能降级成文字。
        nested_id = str(data.get("id") or data.get("res_id") or data.get("forward_id") or "")
        inline = data.get("content")
        if isinstance(inline, list) and inline:
            return [_ForwardInlineRef(inline)]
        # 只有 resId 时保留 Forward，交给 _expand_nested_forwards 递归展开
        return [Forward(id=nested_id)] if nested_id else [Plain(text=_FORWARD_PLACEHOLDER)]
    if seg_type == "markdown":
        text = str(data.get("content") or data.get("markdown") or "")
        return [Plain(text=text)] if text else []
    if seg_type == "mface":
        return [Plain(text="[表情]")]
    return []


async def _resolve_forward_cards(
    content: list,
    resolver: Callable[[_ForwardCardRef], Awaitable[Nodes | None]] | None,
) -> list:
    """把节点内容里的「聊天记录」卡片占位换成嵌套记录。

    还原不了时优先把卡片原始 XML 原样发出去（保住外观、标题与条数，与老版本行为一致）；
    只有连原始 XML 都没有时才降级为文字占位（标题 + 条数 + 卡片自带预览行）。"""
    resolved = []
    for comp in content:
        if not isinstance(comp, _ForwardCardRef):
            resolved.append(comp)
            continue
        nested = None
        if resolver is not None:
            try:
                nested = await resolver(comp)
            except Exception as e:
                # 协议端调用异常类型不确定，单张卡片失败不能拖垮整条转发的重建
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 聊天记录卡片还原失败，改为原样发卡片：{e}"
                )
        if nested is not None:
            resolved.append(nested)
        elif comp.raw:
            resolved.append(_RawXmlCard(comp.raw))
            logger.info(
                f"ℹ️ [astrbot_plugin_msg_forward_cc] 聊天记录卡片内容取不到，改为原样发卡片："
                f"{comp.title or '(无标题)'}（{comp.count}条）"
            )
        else:
            resolved.append(Plain(text=_forward_card_text(comp)))
    return resolved


def _forward_file_resolver(
    bot: object | None, event
) -> Callable[[_ForwardFileRef, str], Awaitable[str | None]]:
    """构造「聊天记录内群文件 → 下载直链」的解析器。

    转发聊天记录时 QQ 会把记录里的文件重传到接收会话的群文件，节点自带的来源群号
    反而可能取不到（协议端按群校验文件归属），因此再用接收记录的会话群号与几个常见
    busid 兜底；全部失败返回 None，由调用方降级为文字占位。"""
    source_group = str(getattr(getattr(event, "message_obj", None), "group_id", "") or "")

    async def _resolve(ref: _ForwardFileRef, group_id: str) -> str | None:
        candidates: list[tuple[str, object]] = []
        # 接收记录的会话群优先：QQ 转发聊天记录时会把记录里的文件重传到该群文件，
        # 按接收群取直链通常一次即中；节点来源群（机器人可能不在）作为兜底。
        for gid in (source_group, group_id):
            if not gid:
                continue
            for busid in (ref.busid, None, 102, 104):
                if (gid, busid) not in candidates:
                    candidates.append((gid, busid))
        for gid, busid in candidates:
            url = await _resolve_group_file_url(bot, gid, ref.file_id, busid)
            if url:
                return url
        return None

    return _resolve


async def _build_forward_nodes(
    messages: list,
    *,
    keep_time: bool = True,
    card_preview_mode: str = _CARD_PREVIEW_SOURCE,
    file_url_resolver: Callable[[_ForwardFileRef, str], Awaitable[str | None]] | None = None,
    card_resolver: Callable[[_ForwardCardRef], Awaitable[Nodes | None]] | None = None,
    depth: int = _FORWARD_MAX_DEPTH,
    event=None,
    rebuild_card: bool = False,
) -> _ForwardNodes | None:
    """把 get_forward_msg 返回的节点消息重建为 _ForwardNodes（合并转发组件）。

    keep_time=True 时把每条消息的原始发送时间写进 Node.time，由自定义序列化带给
    目标协议端；否则不携带时间（部分平台会统一显示为转发时的时间）。
    file_url_resolver 非空时用于把节点内只有 file_id 的群文件段换成下载直链
    （入参为文件占位与节点来源群号），换不到时该文件降级为文字占位；
    card_resolver 非空时用于把节点内的「聊天记录」卡片还原成真正的嵌套记录
    （卡片只带标题与资源句柄、不含内容），还原不了时保留标题与条数降级为文字占位；
    depth 是还能再展开的嵌套层数，协议端随段内联下发的嵌套记录（见
    `_ForwardInlineRef`）在这一层直接重建，超过层数上限才降级为文字占位；event 非空时
    用于继续展开内联内容里仍带 resId 的嵌套记录。"""
    nodes = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
        segments = msg.get("message")
        if not isinstance(segments, list):
            segments = msg.get("content")
        uin = sender.get("user_id") or msg.get("user_id") or ""
        name = sender.get("card") or sender.get("nickname") or msg.get("nickname") or ""
        node_time = _forward_node_time(msg.get("time")) if keep_time else 0
        node_group = str(msg.get("group_id") or "")
        # 兼容 {"type": "node", "data": {...}} 包裹格式（NapCat 的 get_forward_msg 用它）
        node_data = msg.get("data") if msg.get("type") == "node" else None
        if isinstance(node_data, dict):
            node_sender = node_data.get("sender") if isinstance(node_data.get("sender"), dict) else {}
            # NapCat 同时给出 content 与 message，其中 content 常为空数组；
            # 只按「是 list」判断会把真正的正文 message 覆盖成空。
            for key in ("content", "message"):
                candidate = node_data.get(key)
                if isinstance(candidate, list) and candidate:
                    segments = candidate
                    break
            uin = node_data.get("user_id") or node_sender.get("user_id") or uin
            name = node_data.get("nickname") or node_sender.get("card") or node_sender.get("nickname") or name
            node_group = node_group or str(node_data.get("group_id") or "")
            if keep_time:
                node_time = node_time or _forward_node_time(node_data.get("time"))
        if not isinstance(segments, list):
            continue
        content = []
        for seg in segments:
            content.extend(_forward_segment_to_components(seg, rebuild_card=rebuild_card))
        content = await _resolve_forward_file_refs(content, file_url_resolver, node_group)
        content = await _resolve_forward_cards(content, card_resolver)
        content = await _resolve_forward_inline_refs(
            content,
            _forward_inline_resolver(
                event,
                keep_time=keep_time,
                depth=depth,
                card_preview_mode=card_preview_mode,
                file_url_resolver=file_url_resolver,
                card_resolver=card_resolver,
                rebuild_card=rebuild_card,
            ),
        )
        if not content:
            continue
        nodes.append(Node(content=content, uin=str(uin or "0"), name=str(name or ""), time=node_time))
    return _ForwardNodes(nodes, card_preview_mode=card_preview_mode) if nodes else None


def _forward_inline_resolver(
    event,
    *,
    keep_time: bool,
    depth: int,
    card_preview_mode: str,
    file_url_resolver: Callable[[_ForwardFileRef, str], Awaitable[str | None]] | None,
    card_resolver: Callable[[_ForwardCardRef], Awaitable[Nodes | None]] | None,
    rebuild_card: bool = False,
) -> Callable[[_ForwardInlineRef], Awaitable[Nodes | None]]:
    """构造「内联嵌套记录 → 重建后的 Nodes」解析器（层数超限时返回 None 由调用方降级）。

    与 `_fetch_forward_nodes` 同一套层数语义：先按剩余层数重建内联节点，再展开其中仍带
    resId 的嵌套记录，让「协议端已递归下发」与「需要再拉取」两种形式等价。"""

    async def _resolve(ref: _ForwardInlineRef) -> Nodes | None:
        if depth <= 0:
            return None
        nested = await _build_forward_nodes(
            ref.content,
            keep_time=keep_time,
            card_preview_mode=card_preview_mode,
            file_url_resolver=file_url_resolver,
            card_resolver=card_resolver,
            depth=depth - 1,
            event=event,
            rebuild_card=rebuild_card,
        )
        if nested is None or event is None:
            return nested
        return await _expand_nested_forwards(
            event,
            nested,
            keep_time=keep_time,
            depth=depth - 1,
            card_preview_mode=card_preview_mode,
            rebuild_card=rebuild_card,
        )

    return _resolve


async def _resolve_forward_inline_refs(
    content: list,
    resolver: Callable[[_ForwardInlineRef], Awaitable[Nodes | None]] | None,
) -> list:
    """把节点内容里内联下发的嵌套记录换成真正的嵌套 Nodes（还原不了时降级为文字占位）。"""
    resolved = []
    for comp in content:
        if not isinstance(comp, _ForwardInlineRef):
            resolved.append(comp)
            continue
        nested = None
        if resolver is not None:
            try:
                nested = await resolver(comp)
            except Exception as e:
                # 协议端返回的节点结构不保证合法，单条嵌套记录失败不能拖垮整条转发的重建
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 内联聊天记录还原失败，降级为文字占位：{e}"
                )
        resolved.append(nested if nested is not None else Plain(text=_FORWARD_PLACEHOLDER))
    return resolved


async def _resolve_forward_file_refs(
    content: list,
    resolver: Callable[[_ForwardFileRef, str], Awaitable[str | None]] | None,
    group_id: str,
) -> list:
    """把节点内容里的群文件占位换成 File 组件（无解析器或换不到直链时降级为文字占位）。"""
    resolved = []
    for comp in content:
        if not isinstance(comp, _ForwardFileRef):
            resolved.append(comp)
            continue
        url = None
        error = ""
        if resolver is not None:
            try:
                url = await resolver(comp, group_id)
            except Exception as e:
                error = str(e)
        if url:
            resolved.append(File(name=comp.name, url=url))
            continue
        logger.warning(
            f"⚠️ [astrbot_plugin_msg_forward_cc] 聊天记录内的群文件拿不到下载直链，"
            f"降级为文字占位（{comp.name}，file_id={comp.file_id}）"
            + (f"：{error}" if error else "")
        )
        resolved.append(Plain(text=f"[文件:{comp.name}]"))
    return resolved


def _forward_node_time(raw) -> int:
    """归一化节点消息的发送时间（秒级时间戳），无法解析时返回 0。"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if 0 < value < 4294967295 else 0


async def _fetch_forward_nodes(
    event,
    forward_id: str,
    *,
    keep_time: bool = True,
    depth: int = _FORWARD_MAX_DEPTH,
    card_preview_mode: str = _CARD_PREVIEW_SOURCE,
    avatar_resolver: Callable[[str], Awaitable[dict]] | None = None,
    log_failure: bool = True,
    rebuild_card: bool = False,
) -> _ForwardNodes | None:
    """通过 get_forward_msg 拉取合并转发内容，重建为可重新上传的 _ForwardNodes。

    合并转发的 resId 只在源会话有效，直接透传会让目标端生成一张打不开的聊天记录
    卡片；拉取真实内容后重建 Nodes，由目标平台重新上传（AstrBot 的 aiocqhttp 适配器
    对 Nodes 走 send_group_forward_msg）。节点内嵌套的聊天记录会递归展开（层数上限
    depth），拉取失败返回 None，由调用方降级为文本占位。

    avatar_resolver 非空时用于按发送者昵称反查真实 QQ 号（见
    `_resolve_forward_sender_uins`），让目标 QQ 端显示每条消息发送者的真实头像；
    为 None 表示直接沿用协议端返回的发送者信息；log_failure 为 False 时不打失败告警
    （卡片兜底重试等「预期可能失败」的调用由调用方自己记日志）。"""
    forward_id = str(forward_id or "").strip()
    if not forward_id:
        return None
    bot = _onebot_bot_of(event)
    if bot is None:
        return None
    payload = None
    last_error = None
    # 不同协议端对参数名要求不同（NapCat / LLOneBot 用 id，go-cqhttp 用 message_id）
    for params in ({"id": forward_id}, {"message_id": forward_id}):
        try:
            payload = _unwrap_onebot_data(await bot.call_action("get_forward_msg", **params))
        except Exception as e:
            last_error = e
            continue
        if _forward_messages_of(payload):
            break
    messages = _forward_messages_of(payload or {})
    if avatar_resolver is not None and messages:
        try:
            fixed = await _resolve_forward_sender_uins(messages, avatar_resolver)
        except Exception as e:
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 聊天记录发送者昵称反查失败，沿用协议端返回的 QQ 号：{e}"
            )
        else:
            if fixed:
                logger.info(
                    f"ℹ️ [astrbot_plugin_msg_forward_cc] 已按昵称反查补回 {fixed} 条聊天记录的发送者 QQ 号（用于显示真实头像）"
                )
    nodes = await _build_forward_nodes(
        messages,
        keep_time=keep_time,
        card_preview_mode=card_preview_mode,
        file_url_resolver=_forward_file_resolver(bot, event),
        card_resolver=_forward_card_resolver(
            event,
            keep_time=keep_time,
            depth=depth - 1,
            card_preview_mode=card_preview_mode,
            avatar_resolver=avatar_resolver,
        ),
        depth=depth,
        event=event,
        rebuild_card=rebuild_card,
    )
    if nodes is None:
        if log_failure:
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 合并转发内容拉取失败或为空（{forward_id[:24]}…），将降级为文本占位：{last_error}"
            )
        else:
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 合并转发内容拉取失败或为空（{forward_id[:24]}…）：{last_error}"
            )
        return None
    logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 已展开合并转发：{len(nodes.nodes)} 条聊天记录")
    return await _expand_nested_forwards(
        event,
        nodes,
        keep_time=keep_time,
        depth=depth,
        card_preview_mode=card_preview_mode,
        avatar_resolver=avatar_resolver,
        rebuild_card=rebuild_card,
    )


def _is_single_forward_chain(chain) -> bool:
    """整条消息是否就是一条合并转发（协议端原生转发的前提）。

    `forward_group_single_msg` / `forward_friend_single_msg` 转发的是**整条消息**，
    无法只取其中一段；消息里混排了文字 / 图片时原样搬过去会连那些内容一起转，
    因此只有「链里恰好一个 Forward」时才允许走原生转发。"""
    return bool(chain) and len(chain) == 1 and isinstance(chain[0], Forward)


# 卡片里能唯一标识「这是一条聊天记录卡片」的标记（QQ 的 viewMultiMsg 卡片）
_FORWARD_CARD_MARKERS = ("viewMultiMsg", "聊天记录")


def _segment_is_forward_card(seg) -> bool:
    """OneBot 消息段是否是一张「聊天记录」卡片（xml viewMultiMsg）。"""
    if not isinstance(seg, dict) or seg.get("type") != "xml":
        return False
    raw = str((seg.get("data") or {}).get("data") or "")
    return any(marker in raw for marker in _FORWARD_CARD_MARKERS)


def _record_has_forward_card(messages) -> bool:
    """记录（get_forward_msg 的节点列表）里是否含「聊天记录」卡片。"""
    return bool(_forward_card_raws(messages))


def _forward_card_raws(messages) -> list[str]:
    """取记录里所有「聊天记录」卡片的原始 XML。

    卡片只有外壳（标题 / 条数 / 预览行 / m_resid / m_fileName），原始 XML 是内容
    取不回时唯一还能原样发出去、保住卡片外观的东西。"""
    raws = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        for seg in (msg.get("message") or msg.get("content") or []):
            if not _segment_is_forward_card(seg):
                continue
            raw = str((seg.get("data") or {}).get("data") or "")
            if raw:
                raws.append(raw)
    return raws


def _native_forward_message_id(event) -> str:
    """取源消息的 message_id（原生转发靠它定位要转发的消息）；取不到返回空串。"""
    obj = getattr(event, "message_obj", None)
    return str(getattr(obj, "message_id", "") or "").strip()


async def _expand_forward_components(
    event,
    chain,
    *,
    keep_time: bool = True,
    card_preview_mode: str = _CARD_PREVIEW_SOURCE,
    avatar_resolver: Callable[[str], Awaitable[dict]] | None = None,
    depth: int = _FORWARD_MAX_DEPTH,
    rebuild_card: bool = False,
) -> list:
    """把链中的合并转发组件统一展开为可跨会话发送的 _ForwardNodes。

    Forward 仅携带源会话 resId，需拉取内容重建；Node 包成 Nodes 以便统一发送；
    拉取失败时降级为文本占位，绝不透传无效的 forward 段（目标端只会显示坏卡片）。
    keep_time 控制是否保留聊天记录里每条消息的原始发送时间；card_preview_mode
    控制卡片预览行的展示方式（仅标题 / 来源 + 标题 / 不显示）；depth 是嵌套记录最多
    再展开的层数（配置 forward_max_depth）；avatar_resolver 见 `_fetch_forward_nodes`。"""
    if not chain:
        return chain
    expanded = []
    for comp in chain:
        if isinstance(comp, Forward):
            nodes = await _fetch_forward_nodes(
                event,
                getattr(comp, "id", ""),
                keep_time=keep_time,
                depth=depth,
                card_preview_mode=card_preview_mode,
                avatar_resolver=avatar_resolver,
                rebuild_card=rebuild_card,
            )
            expanded.append(nodes if nodes is not None else Plain(text=_FORWARD_PLACEHOLDER))
        elif isinstance(comp, Node):
            expanded.append(_ForwardNodes([comp], card_preview_mode=card_preview_mode))
        else:
            expanded.append(comp)
    return expanded


async def _map_chain_components(chain, mapper) -> list:
    """对链中组件逐个应用异步变换 mapper，Node/Nodes 的内容递归处理。

    合并转发（Nodes）节点内的媒体同样需要本地化 / 注册 URL，否则队列延迟后源端
    媒体失效；节点元信息（uin / name）保持不变。"""
    if not chain:
        return chain
    mapped = []
    for comp in chain:
        if isinstance(comp, Node):
            content = await _map_chain_components(comp.content or [], mapper)
            mapped.append(Node(content=content, uin=comp.uin, name=comp.name, time=comp.time))
        elif isinstance(comp, Nodes):
            nodes = []
            for node in comp.nodes:
                content = await _map_chain_components(node.content or [], mapper)
                nodes.append(Node(content=content, uin=node.uin, name=node.name, time=node.time))
            # 保留子类（_ForwardNodes 的自定义序列化与卡片预览配置不能被降级成内置 Nodes）
            if isinstance(comp, _ForwardNodes):
                mapped.append(_ForwardNodes(nodes, card_preview_mode=comp.card_preview_mode))
            else:
                mapped.append(Nodes(nodes))
        else:
            mapped.append(await mapper(comp))
    return mapped


def _chain_has_media(chain) -> bool:
    """链中是否含媒体组件（含合并转发节点内的媒体）。"""
    for comp in chain or []:
        if isinstance(comp, (Image, Record, Video, File)):
            return True
        if isinstance(comp, Node) and _chain_has_media(comp.content):
            return True
        if isinstance(comp, Nodes) and any(_chain_has_media(n.content) for n in comp.nodes):
            return True
    return False


def _extract_remote_url(comp) -> str | None:
    """返回组件引用的远程 http(s) URL；本地文件 / base64 / data URI 返回 None。

    注意：File 组件的 `.file` 是 property，在异步上下文访问会触发同步下载并报
    警告，因此对 File 只检查 `.url` 与 `.file_`。
    """
    url = getattr(comp, "url", None)
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    if isinstance(comp, File):
        file_ref = getattr(comp, "file_", None)
    else:
        file_ref = getattr(comp, "file", None)
    if isinstance(file_ref, str) and file_ref.startswith(("http://", "https://")):
        return file_ref
    return None


def _guess_media_ext(comp, url: str, content_type: str) -> str:
    """根据 Content-Type / URL 后缀 / 组件类型确定临时文件后缀。"""
    mime = (content_type or "").split(";")[0].strip().lower()
    ext = _MIME_EXT_MAP.get(mime)
    if ext:
        return ext
    url_ext = Path(urlparse(url).path).suffix.lower()
    if url_ext in _VALID_URL_EXT:
        return url_ext
    for comp_type, default in _DEFAULT_MEDIA_EXT.items():
        if isinstance(comp, comp_type):
            return default
    return ".bin"


async def _download_url_to_local(comp, url: str, use_proxy: bool = False, proxy_url: str | None = None) -> str:
    """把远程媒体下载到本地临时目录，返回本地路径。

    先用正常网络（aiohttp 默认 AF_UNSPEC / happy eyeballs）尝试，失败后改用强制
    IPv4（AF_INET）重试，规避宿主机 IPv6 无默认路由 / DNS no-data 时 aiohttp 报
    `Cannot connect ... ssl:default [None]`（aio-libs/aiohttp#9447）的问题。
    代理三态：use_proxy=False 直连；use_proxy=True 且 proxy_url 空走系统代理（环境变量）；
    use_proxy=True 且 proxy_url 非空走该代理地址。两次都失败则抛异常，由调用方降级为占位文本。
    """
    try:
        import aiohttp
    except ImportError as e:
        raise RuntimeError("aiohttp 不可用，无法本地化媒体") from e

    try:
        import certifi
        ssl_context = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ssl_context = ssl.create_default_context()

    import socket

    # 代理三态：关→直连；开且无地址→系统代理（读环境变量）；开且有地址→指定代理
    if not use_proxy:
        trust_env, proxy = False, None
    elif proxy_url:
        trust_env, proxy = False, proxy_url
    else:
        trust_env, proxy = True, None

    async def _fetch(connector):
        async with aiohttp.ClientSession(trust_env=trust_env, connector=connector) as session:
            async with session.get(url, proxy=proxy, timeout=120) as resp:
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "")
                return await resp.read(), content_type

    # 先正常网络（默认 AF_UNSPEC），失败再强制 IPv4
    try:
        data, content_type = await _fetch(aiohttp.TCPConnector(ssl=ssl_context))
    except Exception as e:
        logger.warning(f"⚠️ 正常网络下载媒体失败（{e}），改用强制 IPv4 重试")
        data, content_type = await _fetch(
            aiohttp.TCPConnector(ssl=ssl_context, family=socket.AF_INET)
        )

    suffix = _guess_media_ext(comp, url, content_type)
    tmp_dir = _get_media_cache_dir()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=suffix, dir=str(tmp_dir))
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def _rebuild_from_local_path(comp, local_path: str, keep_local: bool = False):
    """按本地文件路径重建组件（fromFileSystem）。

    注意：File/Video 重建时优先使用原始 URL（NapCat 通过 URL 下载），而非本地路径
    （NapCat 读不到本地路径会报 retcode=1200 '路径不存在'）。
    本地文件仅作为下载缓存保留在磁盘上。
    队列场景（keep_local=True）：保留本地路径（fromFileSystem / file=本地路径），
    由发送前的 _prepare_chain_for_media_urls 注册 AstrBot 文件服务 token，
    生成短时稳定 URL（跨容器可下载、发送时实时注册不过期）。"""
    if isinstance(comp, Image):
        return Image.fromFileSystem(local_path)
    if isinstance(comp, Record):
        return Record.fromFileSystem(local_path)
    if isinstance(comp, Video):
        # 清空 cover：源端封面通常是源平台临时路径，跨进程不可达
        if keep_local:
            # 保留本地路径（path 字段），发送前注册文件服务 URL
            return Video.fromFileSystem(local_path)
        # 优先保留原始 URL，让目标端（NapCat）通过 URL 下载
        url = getattr(comp, "url", None) or ""
        if url:
            return Video(file=url, url=url)
        return Video.fromFileSystem(local_path)
    if isinstance(comp, File):
        # File 组件优先使用 URL（NapCat 通过 URL 下载），
        # 无 URL 时降级为本地路径（从 local_path 缓存重建）
        name = getattr(comp, "name", None) or ""
        if keep_local:
            # 保留本地路径（file_ 字段），发送前注册文件服务 URL
            return File(name=name, file=local_path)
        url = getattr(comp, "url", None) or ""
        if url:
            return File(name=name, url=url)
        return File(name=name, file=local_path)
    return comp


async def _rebuild_media_component(comp, use_proxy: bool = False, proxy_url: str | None = None):
    """把媒体组件重新下载到本进程临时目录并以 fromFileSystem 重建。

    解决跨会话转发时，组件内嵌的 file/cover 是源端临时路径、目标端不可达，导致 ENOENT / FileNotFoundError 的问题。
    注意：File 组件没有 convert_to_file_path()/fromFileSystem()，等价方法是 get_file() 与构造函数 File(name=..., file=...)。
    如果本地文件不可用（如群文件未下载到本地），尝试从远程 URL 下载。
    全部失败时退化为 Plain 占位文本，绝不向上抛异常影响整条转发。"""
    comp_type = _comp_type_name(comp)
    # 1) 先尝试获取本地文件路径（Image/Record/Video 用 convert_to_file_path；File 用 get_file）
    try:
        if isinstance(comp, File):
            # File 组件没有 convert_to_file_path()，等价方法是 get_file()（异步下载并返回本地路径）
            local_path = await comp.get_file()
        else:
            local_path = await comp.convert_to_file_path()
        if local_path:
            try:
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ 按本地路径重建媒体失败（{comp_type}），尝试远程 URL 下载：{e}")
        else:
            logger.warning(f"⚠️ 获取文件路径返回空（{comp_type}），尝试远程 URL 下载")
    except Exception as e:
        logger.warning(f"⚠️ 获取文件路径失败（{comp_type}），尝试远程 URL 下载：{e}")

    # 2) 本地文件不可用，尝试从远程 URL 下载后重建
    remote_url = _extract_remote_url(comp)
    if remote_url:
        try:
            local_path = await _download_url_to_local(comp, remote_url, use_proxy=use_proxy, proxy_url=proxy_url)
            try:
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ 按下载路径重建媒体失败（{comp_type}），将以占位文本代替：{e}")
        except Exception as e:
            logger.warning(f"⚠️ 转发时重下载媒体失败（{comp_type}，本地文件与远程下载均失败），将以占位文本代替：{e}")
    else:
        logger.warning(f"⚠️ 转发时重下载媒体失败（{comp_type}，无远程 URL 且本地文件不可用），将以占位文本代替")
    return Plain(text=f"[{comp_type}转发失败：源文件不可达]")


async def _prepare_chain_for_forward(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """转发前对消息链做「本地化」预处理，返回新的可安全跨会话发送的链。

    合并转发（Nodes）节点内的媒体一并本地化，避免目标端读不到源端临时文件。"""
    async def _localize(comp):
        if isinstance(comp, (Image, Record, Video, File)):
            return await _rebuild_media_component(comp, use_proxy=use_proxy, proxy_url=proxy_url)
        return comp
    return await _map_chain_components(chain, _localize)


async def _prepare_chain_fallback(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """把远程 URL 媒体下载到本地（内部先正常网络、失败再 IPv4），作为转发失败后的兜底链。

    仅处理引用远程 http(s) URL 的媒体组件（图片/语音/视频/文件），下载失败降级为
    Plain 占位文本；本地文件/base64 与非媒体组件原样保留。与 _prepare_chain_for_forward
    的区别：后者走 AstrBot 核心 download_file，本函数自带「正常网络 → 强制 IPv4」的
    兜底下载器，用于规避宿主机 IPv6 无默认路由 / DNS no-data 时核心 download_file
    连接远程源报 `Cannot connect ... ssl:default [None]`（aio-libs/aiohttp#9447）的问题。
    代理三态：use_proxy=False 直连；use_proxy=True 且 proxy_url 空走系统代理；非空走该地址。
    合并转发（Nodes）节点内的媒体同样处理。
    """
    async def _localize(comp):
        if not isinstance(comp, (Image, Record, Video, File)):
            return comp
        remote_url = _extract_remote_url(comp)
        if remote_url:
            comp_type = _comp_type_name(comp)
            try:
                local_path = await _download_url_to_local(comp, remote_url, use_proxy=use_proxy, proxy_url=proxy_url)
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ 转发失败后本地化媒体失败（{comp_type}），将以占位文本代替：{e}")
                return Plain(text=f"[{comp_type}转发失败：源文件不可达]")
        # 无远程 URL，尝试本地文件路径兜底（File 用 get_file，其余用 convert_to_file_path）
        try:
            if isinstance(comp, File):
                local_path = await comp.get_file()
            else:
                local_path = await comp.convert_to_file_path()
            if local_path:
                return _rebuild_from_local_path(comp, local_path)
        except Exception:
            pass
        return comp
    return await _map_chain_components(chain, _localize)


def _media_component_source(comp) -> str:
    """媒体组件的原始来源字符串（base64 / data URI / URL / 本地路径）。

    取不到返回空串。**不能**读 `File.file`——那是 property，访问会触发同步下载，
    对 File 只能读 `file_`。"""
    try:
        if isinstance(comp, File):
            return str(getattr(comp, "file_", "") or "")
        return str(getattr(comp, "file", "") or "")
    except Exception:
        return ""


def _media_is_self_contained(comp) -> bool:
    """媒体是否自带内容（base64 / data URI）——入队后不会失效，不必落盘。"""
    return _media_component_source(comp).startswith(("base64://", "data:"))


async def _prepare_chain_for_queue(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """将消息链中的所有媒体本地化到插件自有临时目录，防止队列延迟后源端文件被清理。

    优先用 AstrBot 核心 convert_to_file_path() 获取本地缓存路径（适配器层已缓存，
    通常瞬间返回）；失败后回退到远程 URL 下载。所有文件复制到 AstrBot data 目录下的
    msg_forward_cc_media 自有目录（持久化，重启不丢），确保队列延迟后仍可访问。
    合并转发（Nodes）节点内的媒体同样本地化，队列延迟后仍可发送。

    自带 base64 / data URI 的媒体与已经在插件缓存里的文件直接跳过：前者本身就是内容，
    后者再拷一份没有意义（重启恢复的条目、重复入队都会走到这里）。"""
    if not chain:
        return chain
    tmp_dir = _get_media_cache_dir()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cache_root = tmp_dir.resolve()

    def _in_cache(path: str) -> bool:
        try:
            Path(path).resolve().relative_to(cache_root)
            return True
        except (OSError, ValueError):
            return False

    async def _localize(comp):
        if not isinstance(comp, (Image, Record, Video, File)):
            return comp
        comp_type = _comp_type_name(comp)
        if _media_is_self_contained(comp):
            return comp
        existing = _local_media_path_of(comp)
        if existing and _in_cache(existing):
            return comp
        try:
            # 用 AstrBot 核心获取本地路径（适配器层已缓存，通常很快）
            # 注意：File 组件没有 convert_to_file_path()，等价方法是 get_file()
            if isinstance(comp, File):
                local_path = await comp.get_file()
            else:
                local_path = await comp.convert_to_file_path()
            if local_path and os.path.isfile(local_path):
                suffix = Path(local_path).suffix or ""
                fd, dest = tempfile.mkstemp(suffix=suffix, dir=str(tmp_dir))
                os.close(fd)
                shutil.copy2(local_path, dest)
                # keep_local=True：保留本地路径，发送前由 _prepare_chain_for_media_urls
                # 注册 AstrBot 文件服务 token 生成跨容器可下载的 URL
                return _rebuild_from_local_path(comp, dest, keep_local=True)
        except Exception:
            pass  # convert_to_file_path 失败，尝试远程 URL

        # 回退：远程 URL 下载
        remote_url = _extract_remote_url(comp)
        if remote_url:
            try:
                local_path = await _download_url_to_local(comp, remote_url, use_proxy, proxy_url)
                return _rebuild_from_local_path(comp, local_path, keep_local=True)
            except Exception as e:
                logger.warning(f"⚠️ 队列本地化媒体失败（{comp_type}），将以占位文本代替：{e}")
                return Plain(text=f"[{comp_type}转发失败：源文件不可达]")

        logger.warning(f"⚠️ 队列本地化媒体失败（{comp_type}），无法获取文件，将以占位文本代替")
        return Plain(text=f"[{comp_type}转发失败：源文件不可达]")

    return await _map_chain_components(chain, _localize)


# ------------------------
# AstrBot 内置文件服务（跨容器媒体 URL）
# ------------------------

# 队列媒体缓存目录：AstrBot data 目录下持久化子目录（重启/重载不丢文件）
# 实际路径由插件 __init__ 按 data_dir 设置（StarTools.get_data_dir）
_MEDIA_CACHE_DIR: Path | None = None


def _get_media_cache_dir() -> Path:
    """返回队列媒体缓存目录（AstrBot data 目录下，持久化）。"""
    global _MEDIA_CACHE_DIR
    if _MEDIA_CACHE_DIR is not None:
        return _MEDIA_CACHE_DIR
    return Path(tempfile.gettempdir()) / "msg_forward_cc_media"


def _get_file_service_base_url() -> str:
    """读取 AstrBot 全局配置 callback_api_base（外部访问 AstrBot 的地址）。

    供文件服务 URL 拼接：{callback_api_base}/api/file/{token}。
    未配置时返回空串（文件服务不可用）。"""
    try:
        from astrbot.core import astrbot_config
        base = (astrbot_config.get("callback_api_base") or "").strip().rstrip("/")
        return base
    except Exception:
        return ""


def _file_service_available() -> bool:
    """AstrBot 内置文件服务是否可用（需配置 callback_api_base）。"""
    return bool(_get_file_service_base_url())


async def _register_file_with_service(local_path: str, timeout: float = 3600) -> str | None:
    """把本地文件注册到 AstrBot 文件服务，返回可下载的 URL。

    返回 {callback_api_base}/api/file/{token}；token 单次使用、默认 300s 过期，
    因此需在每次发送前重新注册（本实现用较长 timeout + 发送前注册保证有效）。
    未配置 callback_api_base 或注册失败时返回 None。"""
    base = _get_file_service_base_url()
    if not base:
        return None
    try:
        from astrbot.core import file_token_service
        token = await file_token_service.register_file(local_path, timeout=timeout)
        return f"{base}/api/file/{token}"
    except Exception as e:
        logger.warning(f"⚠️ 注册媒体文件服务失败（{local_path}）：{e}")
        return None


def _local_media_path_of(comp) -> str | None:
    """提取媒体组件本地化的文件路径；无本地文件返回 None（序列化时存的是本地路径）。"""
    try:
        if isinstance(comp, Video):
            # keep_local 场景下 file 是 file:// URI 或本地路径
            cand = getattr(comp, "file", "") or ""
        elif isinstance(comp, File):
            cand = getattr(comp, "file_", "") or ""
        elif isinstance(comp, (Image, Record)):
            cand = getattr(comp, "file", "") or ""
        else:
            return None
    except Exception:
        return None
    if not cand:
        return None
    # file:// URI → 本地路径
    if cand.startswith("file://"):
        from urllib.parse import unquote, urlparse
        try:
            p = urlparse(cand)
            return unquote(p.path)
        except Exception:
            return None
    # base64/data URI / http(s) URL 不算本地路径
    if cand.startswith(("base64://", "data:", "http://", "https://")):
        return None
    p = Path(cand)
    if p.is_absolute() and p.is_file():
        return str(p)
    # 兼容相对路径（在媒体缓存目录内查找）
    try:
        rel = _get_media_cache_dir() / cand
        if rel.is_file():
            return str(rel)
    except Exception:
        pass
    return None


async def _prepare_chain_for_media_urls(chain) -> list:
    """发送前把链中媒体组件注册到 AstrBot 文件服务，生成可下载的 URL。

    队列场景下媒体已本地化到 AstrBot data 目录（持久化），但由于 NapCat 在另一容器
    读不到本地路径、源端短效 URL 又会在队列延迟后过期，这里在「发送前」实时注册
    新 token（每次发送、每个目标都重新注册，避免单次 token 与 300s 过期问题）。
    Image/Record 由 aiocqhttp 转 base64 内嵌，无需文件服务；仅处理 Video/File。
    合并转发（Nodes）节点内的 Video/File 同样注册。
    callback_api_base 未配置时返回原链（回退原始 URL 行为）。"""
    if not chain or not _file_service_available():
        return chain

    async def _register(comp):
        if not isinstance(comp, (Video, File)):
            return comp
        local_path = _local_media_path_of(comp)
        if not local_path:
            return comp
        url = await _register_file_with_service(local_path)
        if not url:
            return comp
        if isinstance(comp, Video):
            return Video(file=url, url=url)
        return File(name=getattr(comp, "name", "") or "", url=url)

    return await _map_chain_components(chain, _register)


# ------------------------
# 发送超时检测与重试（协议端调用超时，如 NapCat sendMsg）
# ------------------------

# 协议端调用超时属瞬时故障：短延迟后重发原链即可恢复，媒体重下载只会延长耗时、加重超时
_SEND_TIMEOUT_RETRY_DELAY = 3.0
_SEND_TIMEOUT_MAX_RETRIES = 2


def _is_send_timeout(exc: Exception) -> bool:
    """判断发送失败是否为协议端调用超时（如 NapCat sendMsg retcode-1208）。

    NapCat 返回的 ActionFailed 带 retcode=1208（NTService 调用超时）与
    "Timeout/Tineout: NTEvent ... sendMsg" 文案；1200 同为 QQ 内核调用超时
    （历史上出现在群成员查询场景）。其余适配器以 timeout/超时 文案表达时同样命中。"""
    retcode = getattr(exc, "retcode", None)
    if retcode is not None and str(retcode) in ("1200", "1208"):
        return True
    text = str(exc).lower()
    return "timeout" in text or "tineout" in text or "超时" in text


async def _send_with_timeout_retry(send: Callable[[], Awaitable[None]],
                                   max_retries: int = _SEND_TIMEOUT_MAX_RETRIES,
                                   retry_delay: float = _SEND_TIMEOUT_RETRY_DELAY) -> tuple[bool, Exception | None]:
    """发送并在「超时类失败」时短延迟重发原链，返回 (是否成功, 最后一次异常)。

    send 为零参可调用，每次尝试时新建协程（避免复用已 await 的协程）；
    非超时失败不重试、立即返回；超时重试耗尽后返回最后一次异常，由调用方继续媒体降级。"""
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            await send()
            return True, None
        except Exception as e:
            last_err = e
            if not _is_send_timeout(e) or attempt >= max_retries:
                break
            await asyncio.sleep(retry_delay)
    return False, last_err


def _next_send_at(send_started: float, interval: float, now: float) -> float:
    """某规则桶的下一次可发送时刻（单调时钟）。

    间隔从**开始发送**起算，而不是发送完成：聊天记录重建 / 上传可能要几十秒，
    按完成时刻起算会把后面所有消息整体推后（每次都多等一段发送耗时）；发送耗时
    本身超过间隔时，则在发送结束后立即补发下一条（`now`）。"""
    try:
        gap = max(float(interval or 0), 0.0)
    except (TypeError, ValueError):
        gap = 0.0
    return max(float(now), float(send_started) + gap)


# ------------------------
# 消息链序列化（队列持久化）
# ------------------------

def _serialize_node(node) -> dict:
    """把单个合并转发节点序列化为可 JSON 存储的 dict（含节点内组件）。"""
    return {
        "uin": str(getattr(node, "uin", "") or ""),
        "name": str(getattr(node, "name", "") or ""),
        "time": int(getattr(node, "time", 0) or 0),
        "content": _serialize_chain(getattr(node, "content", None) or []),
    }


def _deserialize_node(data, *, card_preview_mode: str = _CARD_PREVIEW_SOURCE) -> Node | None:
    """把序列化的合并转发节点还原为 Node；内容为空时返回 None。"""
    if not isinstance(data, dict):
        return None
    content = _deserialize_chain(data.get("content") or [], card_preview_mode=card_preview_mode)
    if not content:
        return None
    return Node(
        content=content,
        uin=str(data.get("uin") or "0"),
        name=str(data.get("name") or ""),
        time=_forward_node_time(data.get("time")),
    )


def _serialize_chain(chain) -> list:
    """把消息链组件序列化为可 JSON 存储的 dict 列表（供队列持久化）。

    覆盖队列转发涉及的组件类型（Plain/Image/Record/Video/File/At/Face/Json/Nodes/Node）；
    合并转发（Nodes）递归序列化节点内容，保证队列延迟后仍能重新上传聊天记录。
    其余组件类型跳过（队列持久化不覆盖）。"""
    out = []
    for comp in chain:
        try:
            if isinstance(comp, Plain):
                out.append({"t": "plain", "text": comp.text})
            elif isinstance(comp, Image):
                out.append({"t": "image", "file": comp.file, "url": comp.url or ""})
            elif isinstance(comp, Record):
                out.append({"t": "record", "file": comp.file, "url": comp.url or ""})
            elif isinstance(comp, Video):
                out.append({"t": "video", "file": comp.file, "url": comp.url or "", "cover": getattr(comp, "cover", None) or ""})
            elif isinstance(comp, File):
                out.append({"t": "file", "name": comp.name or "", "file_": comp.file_ or "", "url": comp.url or ""})
            elif isinstance(comp, At):
                out.append({"t": "at", "qq": str(comp.qq), "name": comp.name or ""})
            elif isinstance(comp, Face):
                out.append({"t": "face", "id": int(comp.id)})
            elif isinstance(comp, Json):
                out.append({"t": "json", "data": comp.data})
            elif isinstance(comp, _RawXmlCard):
                # 原样 XML 卡片是「内容取不回」时的最终降级，队列持久化必须带上它，
                # 否则重启后内层记录会直接消失（比文字占位更糟）
                out.append({"t": "raw_xml", "raw": comp.raw})
            elif isinstance(comp, Nodes):
                out.append({"t": "nodes", "nodes": [_serialize_node(n) for n in comp.nodes]})
            elif isinstance(comp, Node):
                out.append({"t": "node", "node": _serialize_node(comp)})
            else:
                # 无法序列化的组件类型：跳过（队列持久化不覆盖）
                continue
        except Exception:
            continue
    return out


def _deserialize_chain(data: list, *, card_preview_mode: str = _CARD_PREVIEW_SOURCE) -> list:
    """把序列化的 dict 列表还原为消息链组件列表。

    card_preview_mode 透传给合并转发节点：队列恢复时按当前配置决定卡片预览
    是否显示真实标题。"""
    chain = []
    for item in data or []:
        try:
            t = item.get("t")
            if t == "plain":
                chain.append(Plain(text=item.get("text", "")))
            elif t == "image":
                chain.append(Image(file=item.get("file", ""), url=item.get("url", "")))
            elif t == "record":
                chain.append(Record(file=item.get("file", ""), url=item.get("url", "")))
            elif t == "video":
                chain.append(Video(file=item.get("file", ""), url=item.get("url", ""), cover=item.get("cover", "")))
            elif t == "file":
                chain.append(File(name=item.get("name", ""), file=item.get("file_", ""), url=item.get("url", "")))
            elif t == "at":
                chain.append(At(qq=item.get("qq", ""), name=item.get("name", "")))
            elif t == "face":
                chain.append(Face(id=int(item.get("id", 0))))
            elif t == "json":
                chain.append(Json(data=item.get("data") or {}))
            elif t == "raw_xml":
                raw = str(item.get("raw") or "")
                if raw:
                    chain.append(_RawXmlCard(raw))
            elif t == "nodes":
                nodes = [
                    n
                    for n in (
                        _deserialize_node(x, card_preview_mode=card_preview_mode)
                        for x in item.get("nodes") or []
                    )
                    if n
                ]
                if nodes:
                    chain.append(_ForwardNodes(nodes, card_preview_mode=card_preview_mode))
            elif t == "node":
                node = _deserialize_node(item.get("node"), card_preview_mode=card_preview_mode)
                if node:
                    chain.append(_ForwardNodes([node], card_preview_mode=card_preview_mode))
        except Exception:
            continue
    return chain


def _sanitize_chain_for_forward(chain):
    """转发前清洗 @ 提及组件（事件级无损清洗，不决定转发时的 At 策略）。

    处理顺序（逐组件）：
      1. @全体（qq="all"）与纯数字目标 → 保留 At 组件（供后续按策略透传/反查）；
      2. 非数字但非空的目标（如 openid / uid / "qq_official"）→ 同样保留 At 组件
         与 qq 与 name；
      3. 空目标（qq 为空、None 或 "0"）→ 无任何可解析信息，且透传会让目标平台
         （如 OneBot/NapCat）用空 uid 查询群成员，内核调用超时导致整个转发失败
         （retcode=1200 invoke timeout），故丢弃；有昵称则降级为纯文本 @昵称。

    注意：转发时的 @ 策略（默认文本化 / 高级 @ 透传+反查）由 _textify_at_chain 与
    _sanitize_at_chain_for_target / _resolve_at_mentions 在目标级执行，本函数只做清洗。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq = getattr(comp, "qq", None)
        qq_str = str(qq).strip() if qq is not None else ""
        name = (getattr(comp, "name", "") or "").strip()
        # 纯数字是 OneBot 标准 @ 目标；本项目历史配置中 "0" 表示无效值，一并按空目标处理
        if qq_str == "all" or (qq_str.isdigit() and qq_str != "0"):
            cleaned.append(comp)
            continue
        if qq_str and qq_str != "0":
            # 非数字但非空：保留 qq 与 name 原样透传，由目标协议端按 qq 解析
            if name:
                logger.info(f"ℹ️ 转发时 @ 目标({qq_str!r})非数字，已原样透传（昵称 {name!r} 作为兜底）")
            else:
                logger.info(f"ℹ️ 转发时 @ 目标({qq_str!r})非数字，已原样透传交由目标协议端解析")
            cleaned.append(comp)
            continue
        # 空目标：无语义，原样透传会触发目标平台空 uid 查询超时，丢弃
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            logger.info(f"⚠️ 转发时 @ 目标为空，已降级为文本 @{name}")
        else:
            logger.warning(f"⚠️ 转发时丢弃无效的 @ 目标: {qq_str!r}")
    return cleaned


# 源目标可被目标协议端按 qq 解析的平台（qq 透传白名单的默认值，可由配置追加）
_QQ_TARGET_PLATFORMS = {
    "aiocqhttp", "qq_official", "qq_official_webhook",
    "onebot", "napcat", "llonebot", "lagrange",
}


def _parse_platform_set(raw) -> set:
    """把配置里的平台列表（list 或按行/逗号分隔的字符串）解析为小写集合。"""
    if not raw:
        return set()
    if isinstance(raw, str):
        items = [x for line in raw.splitlines() for x in line.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = [raw]
    return {str(x).strip().lower() for x in items if str(x).strip()}


_SCHEMA_DEFAULTS_CACHE: dict[str, object] | None = None


def _schema_default(group: str, key: str, fallback=None):
    """取某个配置项的 schema 默认值（用于判断配置是否被用户改过）。

    迁移旧分组时不能只看「新分组里有没有这个键」——AstrBot 在插件初始化前
    就会按 schema 把新分组填成默认值，那个键永远存在。只能对比默认值本身。"""
    global _SCHEMA_DEFAULTS_CACHE
    if _SCHEMA_DEFAULTS_CACHE is None:
        try:
            import json as _json
            from pathlib import Path as _Path

            raw = _Path(__file__).with_name("_conf_schema.json").read_text("utf-8")
            schema = _json.loads(raw)
            cache: dict[str, object] = {}
            for gname, gnode in schema.items():
                items = (gnode or {}).get("items") if isinstance(gnode, dict) else None
                if isinstance(items, dict):
                    for k, v in items.items():
                        if isinstance(v, dict) and "default" in v:
                            cache[f"{gname}.{k}"] = v["default"]
            _SCHEMA_DEFAULTS_CACHE = cache
        except Exception:
            _SCHEMA_DEFAULTS_CACHE = {}
    return _SCHEMA_DEFAULTS_CACHE.get(f"{group}.{key}", fallback)


def _at_passthrough_platforms(extra_platforms=None) -> set:
    """返回允许 At 透传（按 qq 解析）的目标平台集合。

    内置 QQ 系平台默认透传；配置 at_passthrough_extra_platforms 可追加
    （如自建适配器平台名）。追加项只增不减，无法用于关闭内置平台。

    入参是**已解析的追加项**（由调用方按分组结构读取）：配置改为分组存放后，
    若在此直读扁平键会永远取不到值，追加平台就静默失效。"""
    platforms = set(_QQ_TARGET_PLATFORMS)
    platforms |= _parse_platform_set(extra_platforms)
    return platforms


def _sanitize_at_chain_for_target(chain, target: str, passthrough_platforms: set | None = None):
    """高级 @ 模式下的目标级 At 处理：仅在「目标端无法按 qq 解析」时降级为文本 @昵称。

    （仅在 at_nickname_lookup 开启时被调用；默认关闭时 At 一律由 _textify_at_chain 转文本。）
    目标平台属于 QQ 系（见 _QQ_TARGET_PLATFORMS）时，At 原样透传（高级 @ 主路径）：
    qq 数字命中即可精确 @，协议端解析不到时自己按 At.name 降级显示。
    目标平台为跨平台（微信 / Telegram / Discord 等）时，「@ + 源 qq」在该平台
    没有任何可解析含义，透传可能因空/非法目标查询成员而超时或报错，
    故降级为文本 @昵称，保证信息不丢失。

    与旧版（v0.4.7）的区别：旧版对所有目标一律按「非数字即降级」处理，
    本版把非数字目标的判断下沉到目标平台粒度，从而做到「优先 qq 精确匹配」。"""
    if not chain:
        return chain
    platform = ""
    parts = str(target).split(":")
    if len(parts) == 3:
        platform = parts[0].strip().lower()
    allowed = _QQ_TARGET_PLATFORMS if passthrough_platforms is None else passthrough_platforms
    if platform in allowed:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq_str = str(getattr(comp, "qq", "") or "").strip()
        # @全体成员与纯数字目标在各平台均有意义（数字目标交给目标端尽力解析）
        if qq_str == "all" or (qq_str.isdigit() and qq_str != "0"):
            cleaned.append(comp)
            continue
        name = (getattr(comp, "name", "") or "").strip()
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            logger.info(f"ℹ️ 目标平台 {platform or '未知'} 无法解析 @({qq_str!r})，已降级为文本 @{name}")
        else:
            logger.warning(f"⚠️ 目标平台 {platform or '未知'} 无法解析且无昵称的 @ 目标已丢弃: {qq_str!r}")
    return cleaned


def _textify_at_chain(chain):
    """把链中所有 At 组件一律转为纯文本 @昵称（默认 At 转发策略）。

    默认不发送真实 At 组件：彻底规避目标协议端按 qq 解析、查询群成员时的
    内核调用超时（retcod=-1200）与跨平台无法解析问题，信息以 @昵称 文本保留。
      - @全体（qq="all"）→ "@全体成员"（name 非 "all" 时优先用 name）；
      - 普通 At → "@昵称"（name 为空时用 qq 兜底；两者皆无则丢弃）。
    开启高级 @（at_nickname_lookup）后不再走本函数，由
    _sanitize_at_chain_for_target + _resolve_at_mentions 处理真实 At。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq = str(getattr(comp, "qq", "") or "").strip()
        name = (getattr(comp, "name", "") or "").strip()
        if qq == "all":
            label = name if name and name != "all" else "全体成员"
            cleaned.append(Plain(text=f"@{label}"))
            logger.info("ℹ️ @全体成员已按默认策略转为文本 @全体成员")
            continue
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            continue
        if qq and qq != "0":
            cleaned.append(Plain(text=f"@{qq}"))
            continue
        logger.warning(f"⚠️ 丢弃无昵称且无有效目标的 @ 组件（qq={qq!r}）")
    return cleaned


def _sanitize_file_chain_for_forward(chain):
    """清洗 File/Video 组件的本地路径引用，只保留 URL。

    OneBot/NapCat 的 File/Video 组件 `file_`/`file` 常是源端容器内本地路径
    （如 `/app/llbot/data/temp/...`），透传给目标端后 NapCat 读不到该路径，
    报 retcode=1200 'rich media transfer failed'；仅保留 `url` 字段让 NapCat 走 URL 下载。
    无 URL 的本地文件（如 base64/纯路径）原样保留。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if isinstance(comp, File):
            url = getattr(comp, "url", None) or ""
            if url and url.startswith(("http://", "https://")):
                name = getattr(comp, "name", None) or ""
                cleaned.append(File(name=name, url=url))
                continue
            if not url:
                name = getattr(comp, "name", None) or ""
                file_ = getattr(comp, "file_", None) or ""
                logger.warning(f"⚠️ 群文件 {name!r} 无远程 URL（file_={file_!r}），尝试 API 获取")
        elif isinstance(comp, Video):
            url = getattr(comp, "url", None) or ""
            if url and url.startswith(("http://", "https://")):
                # 保留 URL，清空本地路径（file 字段设为 url）
                cleaned.append(Video(file=url, url=url))
                continue
            if not url:
                logger.info(f"ℹ️ 视频无远程 URL（file={getattr(comp, 'file', '')!r}），NapCat 将尝试读取本地路径")
        cleaned.append(comp)
    return cleaned


def load_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        logger.error("❌ 文件不存在！本次创建空 JSON！")
        return {}
    except json.JSONDecodeError as e:
        logger.error(f"❌ 文件 {path} 不是有效 JSON: {e}")
        raise ValueError(f"❌ 文件 {path} 不是有效 JSON: {e}") from e
    except OSError as e:
        logger.error(f"❌ 读取文件 {path} 失败: {e}")
        raise RuntimeError(f"❌ 读取文件 {path} 失败: {e}") from e
    except Exception as e:
        logger.error(f"❌ 发生预期外的 JSON 读取错误: {e}！")
        raise RuntimeError(f"❌ 发生预期外的 JSON 读取错误: {e}！")


def save_json(path: Path, data: dict):
    try:
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(path)
    except OSError as e:
        logger.error(f"❌ 写入文件 {path} 失败: {e}")
        raise RuntimeError(f"❌ 写入文件 {path} 失败: {e}") from e
    except TypeError as e:
        logger.error(f"❌ 数据无法序列化为 JSON: {e}")
        raise ValueError(f"❌ 数据无法序列化为 JSON: {e}") from e
    except Exception as e:
        logger.error(f"❌ 发生预期外的 JSON 写入错误: {e}")
        raise RuntimeError(f"❌ 发生预期外的 JSON 写入错误: {e}") from e


def gen_code(n=6):
    # 使用 secrets 模块生成更安全的随机字符串
    alphabet = string.ascii_lowercase + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(n))



# ------------------------
# 存储层（无锁简化）
# ------------------------
class MsgForwardStore:
    def __init__(self, pending_file: Path):
        self.pending_file = pending_file
        self._ensure_files()

    def _ensure_files(self):
        if not self.pending_file.exists():
            self.pending_file.write_text("{}", encoding="utf-8")

    # ----- pending -----
    def load_pending(self):
        return load_json(self.pending_file)

    def save_pending(self, data: dict):
        save_json(self.pending_file, data)

    def add_pending(self, code: str, source_umo: str):
        p = self.load_pending()
        p[code] = source_umo
        self.save_pending(p)

    def pop_pending(self, code: str):
        p = self.load_pending()
        if code not in p:
            raise KeyError("绑定码不存在或已使用")
        source_umo = p.pop(code)
        self.save_pending(p)
        return source_umo


class _PacedQueue(asyncio.Queue):
    """发送队列桶：普通 asyncio.Queue，额外提供队首条目的计划发送时刻。

    per_message 节奏模式给每条消息单独记一个「计划发送时刻」（到达时刻 + 间隔），
    worker 需要在不取走条目的前提下知道队首什么时候到点，故提供只读的 head_due()。
    条目里的 due_at 在入队时写入（队列空闲时的第一条记 0＝立即发）。
    """

    def head_due(self) -> float:
        """队首条目的计划发送时刻（单调时钟；空队列返回 0.0）。"""
        # 只读窥视内部 FIFO（asyncio.Queue 自 3.11 起移除的是公开的 .queue 属性）
        items = getattr(self, "_queue", None)
        if not items:
            return 0.0
        try:
            return float((items[0] or {}).get("due_at") or 0.0)
        except (TypeError, ValueError, AttributeError):
            return 0.0


# ------------------------
# 插件主体
# ------------------------
class MsgForward(star.Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}

        self.data_dir = star.StarTools.get_data_dir("msg_forward_cc")
        self.pending_file = self.data_dir / "pending.json"
        self.queue_file = self.data_dir / "queue.json"

        # 队列媒体缓存目录：AstrBot data 目录下持久化子目录（重启/重载不丢文件）
        global _MEDIA_CACHE_DIR
        _MEDIA_CACHE_DIR = self.data_dir / "media"
        _MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)

        self.store = MsgForwardStore(self.pending_file)

        # 冷却计时器：key = "source_umo|target_umo"，value = 冷却结束时间戳
        self._cooldowns: dict[str, float] = {}
        # 冷却失效提示：队列模式下冷却被跳过，按 rule_key 只告警一次（避免刷屏日志）
        self._cooldown_warned: set = set()

        # 发送队列：按规则（rule_key）分桶的 FIFO 队列，队列间隔 > 0 时消息
        # 不立即转发，而是由后台 worker 按每规则独立间隔依次发送（与「冷却」的
        # 丢弃语义互补）。各规则桶互不阻塞——某规则间隔长不会拖慢其他规则的节拍；
        # 同一规则桶内串行保序（节奏模式决定桶内下一条什么时候发）。
        self._rule_queues: dict[str, asyncio.Queue] = {}
        # 每个队列桶下一次允许发送的单调时钟时间戳（无记录=立即可发），
        # 实现规则级独立限流；per_message 模式不用它，时刻记在条目自身
        self._rule_next_send: dict[str, float] = {}
        # 唤醒 worker 的事件：新条目入队 / 磁盘恢复入队时 set，
        # 避免 worker 睡在等待中错过到点的条目
        self._queue_wake: asyncio.Event = asyncio.Event()
        # 队列积压按规则归集计数：rule_key → 当前积压条数（入队 +1，worker 取走 -1）
        self._queue_rule_counts: dict[str, int] = {}
        # 每个队列桶在途的发送任务集合：finish / start 桶内串行（集合里最多 1 个），
        # per_message 允许并发（到点就发，不等上一条）；不同规则之间始终并行
        self._queue_tasks: dict[str, set[asyncio.Task]] = {}
        self._queue_worker_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        # 队列暂停标志：pause 后 worker 停止消费（积压消息暂不发送），resume 恢复
        self._queue_paused: bool = False
        # 同一来源会话的转发顺序锁（见 forward_message）：AstrBot 为每条事件单独起
        # task 并发处理，聊天记录展开 / 媒体本地化较慢，后到的消息会先入队、先发送。
        # 引用计数归零时回收锁对象，避免长期运行下按来源无限增长。
        self._forward_order_locks: dict[str, asyncio.Lock] = {}
        self._forward_order_lock_refs: dict[str, int] = {}

        # 迁移旧版 list 存储的 UMO 字段 → 每行一条的文本（修复 WebUI 校验失败）
        self._migrate_legacy_umo_lists()
        # 迁移旧分组：media / at / platform 已合并进 enhance
        self._migrate_config_groups()
        self._migrate_forward_mode()
        self._migrate_forward_layers()
        self._migrate_queue_pacing_mode()

    def _migrate_legacy_umo_lists(self):
        """把旧版 list 类型存储的 source_umo / target_umo 迁移为每行一条的 text。

        旧版 schema 中这两个字段是 list 类型，存量规则里可能是 ["umo1", "umo2"] 数组；
        现 schema 为 text（每行一条），AstrBot 在 WebUI 保存时校验会因 list 值报
        「期望是 string, 得到了 list」导致无法保存。这里在启动时一次性转换并持久化。
        """
        try:
            rules = self.config.get("rules", [])
            if not isinstance(rules, list) or not rules:
                return
            changed = False
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                for key in ("source_umo", "target_umo"):
                    val = rule.get(key)
                    if isinstance(val, list):
                        rule[key] = "\n".join(str(x).strip() for x in val if str(x).strip())
                        changed = True
            if changed:
                self.config.save_config()
                logger.info("✅ 已将旧版列表格式的 source_umo/target_umo 迁移为每行一条的文本格式")
        except Exception as e:
            logger.warning(f"⚠️ UMO 字段迁移失败（不影响正常运行）：{e}")

    # 已合并进 enhance 的旧分组 → 其下的配置项
    _LEGACY_GROUP_MOVES: dict[str, tuple[str, ...]] = {
        "media": ("download_media_before_send",),
        "at": (
            "at_nickname_lookup",
            "at_nickname_lookup_cache_ttl",
            "at_passthrough_extra_platforms",
        ),
        "platform": ("platform_names",),
    }

    def _migrate_config_groups(self):
        """把旧分组 media / at / platform 的配置值搬进 enhance。

        分组合并后配置路径变化，不迁移的话用户这几组的设置会静默回到默认值。
        **旧分组必须继续留在 schema 里（标记 invisible）**：AstrBot 在插件初始化前
        就按 schema 裁剪配置，schema 里没有的键会被直接丢弃并写回磁盘——那样这里
        根本读不到存量值，迁移就无从下手。

        只补 enhance 里还没有的键，避免覆盖用户已在新分组写入的值；搬迁后不删除旧
        分组（它们已被 AstrBot 按 schema 重建，删除只会每次加载都触发一次保存），
        旧值随之留作惰性残留，读取始终以 enhance 为准。"""
        try:
            enhance = self.config.get("enhance")
            if not isinstance(enhance, dict):
                enhance = {}
            changed = False
            for old_group, keys in self._LEGACY_GROUP_MOVES.items():
                section = self.config.get(old_group)
                if not isinstance(section, dict):
                    continue
                for key in keys:
                    if key not in section:
                        continue
                    old_val = section[key]
                    # 旧值等于旧分组的默认值 → 没有用户意图需要保留
                    if old_val == _schema_default(old_group, key):
                        continue
                    # 新分组已被用户改过 → 以新值为准，不用旧值覆盖。
                    # 注意比对的是**新分组**的默认值：旧分组的默认值可能与之不同
                    # （如 platform_names 旧默认空列表、新默认是完整映射表）。
                    if key in enhance and enhance[key] != _schema_default("enhance", key):
                        continue
                    enhance[key] = old_val
                    changed = True
            if changed:
                self.config["enhance"] = enhance
                self.config.save_config()
                logger.info(
                    "✅ 已将旧分组（media / at / platform）的配置迁移到 enhance"
                )
        except Exception as e:
            logger.warning(f"⚠️ 配置分组迁移失败（不影响正常运行）：{e}")

    def _migrate_forward_mode(self) -> None:
        """把旧版「原生转发 / 卡片重建」两个布尔开关折算成三态 forward_send_mode。

        只在「新键仍是默认 auto」且旧键被用户改过时迁移：原生关 → rebuild；
        原生开但卡片重建关 → native；两个都保持默认（都开）则无需迁移。
        旧键必须继续留在 schema 里（标记 invisible），否则 AstrBot 在插件初始化
        之前就会把值裁掉，这里读不到用户设置。"""
        try:
            current = str(self._conf_get("forward_send_mode", "auto") or "").strip().lower()
            if current != "auto":
                return
            if not self._conf_bool("forward_native_relay", True):
                new_mode = "rebuild"
            elif not self._conf_bool("forward_card_auto_rebuild", True):
                new_mode = "native"
            else:
                return
            section = self.config.get("forward")
            if not isinstance(section, dict):
                section = {}
            if section.get("forward_send_mode") == new_mode:
                return
            section["forward_send_mode"] = new_mode
            self.config["forward"] = section
            self.config.save_config()
            logger.info(
                f"✅ 已将旧的原生转发/卡片重建开关迁移为 forward_send_mode={new_mode}"
            )
        except Exception as e:
            logger.warning(f"⚠️ 合并记录发送方式迁移失败（不影响正常运行）：{e}")

    def _migrate_forward_layers(self) -> None:
        """把旧「再展开层数」的 forward_max_depth 折算成「总层数」forward_total_layers。

        旧语义是「除最外层外还能再展开几层」（默认 2 = 合计 3 层），新语义是总层数
        （默认 3）。同一个键无法区分两种语义，因此换了键名：旧键保留为 invisible
        供这里读取，折算规则为「新值 = 旧值 + 1」。

        只在新键仍是默认值 3 且旧键被改过时迁移——用户显式设过新值就以新值为准。
        旧键等于旧默认值 2 时无需迁移（2 + 1 = 3，正好是新默认值）。"""
        try:
            legacy = self._conf_get("forward_max_depth", None)
            if legacy is None:
                return
            try:
                old_value = int(legacy)
            except (TypeError, ValueError):
                return
            if old_value == _FORWARD_TOTAL_DEPTH - 1:
                return
            section = self.config.get("forward")
            if not isinstance(section, dict):
                section = {}
            if "forward_total_layers" in section and section["forward_total_layers"] != _FORWARD_TOTAL_DEPTH:
                return
            new_value = max(_FORWARD_TOTAL_DEPTH_MIN, min(old_value + 1, _FORWARD_TOTAL_DEPTH_LIMIT))
            if section.get("forward_total_layers") == new_value:
                return
            section["forward_total_layers"] = new_value
            self.config["forward"] = section
            self.config.save_config()
            logger.info(
                f"✅ 已将聊天记录层数设置从「再展开 {old_value} 层」迁移为「合计 {new_value} 层」"
            )
        except Exception as e:
            logger.warning(f"⚠️ 聊天记录层数迁移失败（不影响正常运行）：{e}")

    def _migrate_queue_pacing_mode(self) -> None:
        """把已移除的「记录与普通消息分开排队」（independent / split）折算成 per_message。

        第三个选项已换成「从实际发出算间隔」，旧值不在新 schema 的 options 里，
        WebUI 下拉框会显示成没选中；启动时改写并保存，避免用户以为配置丢了。
        只改写这两个旧值，其余值（含未知值）保持原样，交给 `_queue_pacing_mode` 兜底。"""
        try:
            current = str(self._conf_get("queue_pacing_mode", "start") or "").strip().lower()
            if current not in ("independent", "split"):
                return
            self._conf_set("queue_pacing_mode", "per_message")
            self.config.save_config()
            logger.info(
                "✅ 队列发送节奏旧选项 independent 已改为 per_message（从实际发出算间隔）"
            )
        except Exception as e:
            logger.warning(f"⚠️ 队列发送节奏迁移失败（不影响正常运行）：{e}")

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
        if template:
            header = template.format(
                sender_name=sender_name,
                sender_id=sender_id,
                platform=source_platform_human,
                msg_type=msg_type_human,
                conversation_id=conversation_id,
            )
        else:
            header = (
                f"[转发] {sender_name} ({sender_id})\n"
                f"来自 {source_platform_human} 的 {msg_type_human}（ID: {conversation_id}）消息"
            )

        return header

    @staticmethod
    def _umo_list(rule: dict, key: str) -> list:
        """把规则中的 UMO 字段统一归一化为列表。

        兼容三种存储格式：text 按行拆分（每行一条）、list 列表、单字符串。"""
        val = rule.get(key)
        if not val:
            return []
        if isinstance(val, str):
            # 单字符串或多行 text 均按行拆分（单个 UMO 无换行，拆出单项）
            return [x.strip() for x in val.splitlines() if x.strip()]
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        return []

    @staticmethod
    def _rule_name(rule: dict) -> str:
        """规则展示名称：优先取自定义备注 remark，留空则回退为 source_umo → target_umo。"""
        remark = (rule.get("remark") or "").strip()
        if remark:
            return remark
        src = ", ".join(MsgForward._umo_list(rule, "source_umo")) or "?"
        dst = ", ".join(MsgForward._umo_list(rule, "target_umo")) or "?"
        return f"{src} → {dst}"

    @staticmethod
    def _rule_key(rule: dict) -> str:
        """规则的稳定标识（供队列积压按规则归集统计）。

        由规则自身的 source_umo 与 target_umo 内容派生，不依赖规则编号，
        因此规则增删、排序后已入队的消息仍能正确归属到对应规则。"""
        srcs = "|".join(MsgForward._umo_list(rule, "source_umo"))
        dsts = "|".join(MsgForward._umo_list(rule, "target_umo"))
        return f"{srcs}=>{dsts}"

    def _add_rule(self, source_umo: str, target_umo: str, hide_header: bool) -> int:
        """新增一条转发规则并持久化，返回新规则的编号（1-based）。

        统一 bind / bindraw 的建规则逻辑：构造带 __template_key 的规则 dict、
        自动生成 remark 编号、追加到 rules 并保存。"""
        rules = list(self.config.get("rules", []))
        rules.append({
            "__template_key": "rule",
            "remark": f"规则 #{len(rules) + 1}",
            "source_umo": source_umo,
            "target_umo": target_umo,
            "hide_header": hide_header,
            "enabled": True,
        })
        self.config["rules"] = rules
        self.config.save_config()
        return len(rules)

    async def initialize(self):
        # 恢复上次未发送完的持久化队列（重启/重载不丢消息）
        self._restore_persisted_queue()
        self._queue_worker_task = asyncio.create_task(self._queue_worker())
        # 启动时清理所有队列媒体缓存
        self._cleanup_old_media()
        # 启动定期清理任务
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("MsgForward plugin init OK")

    @filter.command_group("mf")
    def mf(self):
        """mf 命令组"""
        pass

    @mf.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """显示帮助信息"""
        yield event.plain_result(
            "📋 MsgForward 帮助\n\n"
            "mf\n"
            "├── 🔗 绑定\n"
            "│   ├── add: 创建一则转发绑定请求\n"
            "│   ├── bind (code(str)): 接受一则转发绑定请求\n"
            "│   └── bindraw ([源平台] 源ID [目标平台] 目标ID): 直接创建转发绑定\n"
            "│       平台简写 df/qq/wx/tg/dc，加s为私聊，省略平台=default\n"
            "│       例：/mf bindraw 654321 wx 123456\n"
            "│       例：/mf bindraw dfs 114514 wx 123456s（私聊）\n"
            "├── 📋 规则\n"
            "│   ├── list: 列出当前会话的转发规则（含群号）\n"
            "│   ├── listall: 列出所有转发规则\n"
            "│   ├── del (编号(str)): 删除一条转发规则\n"
            "│   ├── hide (编号(str)): 切换规则来源信息显示/隐藏\n"
            "│   ├── toggle (编号(str)): 启用/停用一条转发规则\n"
            "│   └── remark (编号(str), 备注(str)): 设置规则备注名称，留空清除备注\n"
            "├── ❄ 冷却\n"
            "│   ├── cooldown: 查看当前冷却配置\n"
            "│   ├── cooldown default <秒>: 设置全局默认冷却（0=关闭）\n"
            "│   ├── cooldown <编号> <秒>: 设置某条规则冷却（0=关闭该规则冷却）\n"
            "│   └── cooldown <编号> inherit: 重置为继承全局默认\n"
            "├── 🎯 过滤 / 用户名单\n"
            "│   ├── filter: 查看关键词过滤配置（含指令处理方式）\n"
            "│   ├── sender: 查看用户黑白名单配置（按发送者 UID 精确过滤）\n"
            "│   ├── sender default <off|blacklist|whitelist>: 设置全局用户黑白名单模式\n"
            "│   ├── sender default add|del <UID...> / clear: 增删 / 清空全局名单（UID 见 /sid）\n"
            "│   ├── sender <编号> <模式|inherit>: 设置某条规则的用户黑白名单模式\n"
            "│   └── sender <编号> add|del <UID...>|clear: 增删 / 清空某条规则的名单\n"
            "├── 📦 内容类型\n"
            "│   ├── content: 查看内容类型筛选配置\n"
            "│   ├── content list: 查看可选内容类型与别名\n"
            "│   ├── content default <类型...>: 设置全局默认（all=全选）\n"
            "│   ├── content <编号> <类型...>: 设置某条规则转发的内容类型（多选）\n"
            "│   └── content <编号> inherit: 重置为继承全局默认\n"

            "├── ⏳ 发送队列\n"
            "│   ├── queue status: 查看发送队列状态与配置\n"
            "│   ├── queue on / queue off: 启用/停用发送队列总开关\n"
            "│   ├── queue interval <秒>: 设置全局默认发送队列间隔（0=关闭）\n"
            "│   ├── queue maxsize <条数>: 设置发送队列总上限（0=不限制）\n"
            "│   ├── queue maxsize default <条数>: 同上（与规则编号区分）\n"
            "│   ├── queue maxsize <编号> <条数>: 设置某条规则队列长度上限（0=不限制）\n"
            "│   ├── queue maxsize <编号> inherit: 重置为继承全局上限\n"
            "│   ├── queue retention <小时>: 队列媒体缓存保留时长（0=默认24小时）\n"
            "│   ├── queue set <编号> <秒>: 设置某条规则队列间隔（0=关闭该规则队列）\n"
            "│   ├── queue set <编号> inherit: 重置为继承全局默认\n"
            "│   ├── queue clear: 清空积压队列与媒体缓存\n"
            "│   └── queue pause / queue resume: 暂停/恢复队列消费\n"
            "└── help: 显示此帮助\n\n"
            "冷却：转发一次后在该时间内不会再次转发，避免刷屏。\n"
            "队列：规则设置 queue_interval_seconds > 0 时进入队列，\n"
            "每隔该秒数转发一条；queue_max_size 控制该规则队列长度，\n"
            "达上限后新消息丢弃（总上限同理）。\n"
            "冷却与队列同时开启时冷却失效（队列间隔已在限流），\n"
            "list 中以 ❄失效(队列中) 标记，日志会告警一次。\n"
            "@ 转发：默认 At 一律转为文本 @昵称（不发送真实 At，稳妥）；开启「按昵称反查\n"
            "@ 对象」后按目标群成员列表把 @昵称 换成真实 qq 再精确 @（默认关闭，WebUI 配置）。\n"
            "指令消息：以唤醒词开头的消息（如 /help）整条归入内容类型「指令」，默认不勾选=不转发；\n"
            "要转发就 /mf content default 指令 或 /mf content <编号> 指令 勾上（/mf content list 看类型）。\n"
            "唤醒词只跟随 AstrBot 全局唤醒词（wake_prefix，默认 /），插件不单独设置前缀。\n"
            "用户黑白名单：按发送者 UID 精确过滤（UID 见 AstrBot /sid 输出），黑名单=名单里的 UID 不转发，\n"
            "白名单=只转发名单里的 UID；规则级可覆盖全局，名单为空时不生效。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("add")
    async def cmd_add(self, event: AstrMessageEvent):
        """创建一则消息转发绑定的请求"""
        code = gen_code()
        source_umo = str(event.unified_msg_origin)
        self.store.add_pending(code, source_umo)

        yield event.plain_result(
            f"📌 已创建绑定请求\n"
            f"请在目标会话执行：/mf bind {code}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("bind")
    async def cmd_bind(self, event: AstrMessageEvent, code: str):
        """接受一则消息转发绑定的请求"""
        try:
            target_umo = str(event.unified_msg_origin)
            source_umo = self.store.pop_pending(code)
            hide_header = self._conf_get("default_hide_header", False)

            idx = self._add_rule(source_umo, target_umo, hide_header)
            yield event.plain_result(f"✅ 已绑定 #{idx}\n{source_umo} → {target_umo}")
        except Exception as e:
            yield event.plain_result(f"❌ 绑定失败：{e}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("bindraw")
    async def cmd_bindraw(self, event: AstrMessageEvent, args: str = ""):
        """直接创建转发绑定（格式：/mf bindraw 平台 群号 平台 群号）"""
        PLATFORM_MAP = {
            "df": "default",
            "qq": "aiocqhttp",
            "wx": "weixin_oc",
            "tg": "telegram",
            "dc": "discord",
        }

        def build_umo(plat: str, uid: str) -> str:
            plat_lower = plat.lower()
            msg_type = "FriendMessage" if plat_lower.endswith("s") else "GroupMessage"
            plat_key = plat_lower[:-1] if plat_lower.endswith("s") else plat_lower
            if not plat_key or plat_key == "default":
                plat_key = "default"
            # 大于 3 个字母的平台名直接作为完整平台标识使用（如 aiocqhttp、weixin_oc）
            if len(plat_key) > 3:
                platform = plat_key
            else:
                platform = PLATFORM_MAP.get(plat_key, plat_key)
            # 兼容在 ID 末尾加 s 表示私聊（如 /mf bindraw 654321 123456s）
            if uid.endswith("s") and msg_type == "GroupMessage" and plat_lower == plat_key:
                msg_type = "FriendMessage"
                uid = uid[:-1]
            return f"{platform}:{msg_type}:{uid}"

        try:
            raw = (event.message_str or "").strip()
            idx = raw.lower().find("bindraw")
            args_str = raw[idx + len("bindraw"):].strip() if idx != -1 else (args or "")
            parts = args_str.split()
            if len(parts) == 2:
                src_plat, dst_plat = "default", "default"
                src_id, dst_id = parts[0], parts[1]
            elif len(parts) == 3:
                if parts[0].isdigit():
                    src_plat = "default"
                    src_id, dst_plat, dst_id = parts
                else:
                    src_plat, src_id, dst_id = parts
                    dst_plat = "default"
            elif len(parts) == 4:
                src_plat, src_id, dst_plat, dst_id = parts
            else:
                yield event.plain_result("❌ 格式错误，用法：/mf bindraw [源平台] 源ID [目标平台] 目标ID\n例：/mf bindraw 654321 wx 123456（省略源平台=default）")
                return
            source_umo = build_umo(src_plat, src_id)
            target_umo = build_umo(dst_plat, dst_id)
            hide_header = self._conf_get("default_hide_header", False)

            idx = self._add_rule(source_umo, target_umo, hide_header)
            yield event.plain_result(f"✅ 已绑定 #{idx}\n{source_umo} → {target_umo}")
        except Exception as e:
            yield event.plain_result(f"❌ 直接绑定失败：{e}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("del")
    async def cmd_del(self, event: AstrMessageEvent, rid: str):
        """删除一条转发规则（规则编号从 /mf list 查看）"""
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        removed = rules.pop(idx)
        self.config["rules"] = rules
        self.config.save_config()
        yield event.plain_result(
            f"🗑️ 已删除规则 #{rid}（{self._rule_name(removed)}）"
        )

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
        """把 (规则编号, 规则) 对列表格式化为展示行（启用/隐藏/冷却/队列间隔/队列长度/@反查/内容类型/用户名单状态）。

        供 /mf list 与 /mf listall 复用，避免两处重复；编号由调用方决定
        （list 传原始编号，listall 传 1..n 递增编号）。"""
        lines = []
        for idx, r in items:
            en_status = "🟢" if r.get("enabled", True) else "⛔"
            hide_status = "🔒" if r.get("hide_header", False) else "🔓"
            cd = self._cooldown_for(r)
            qi = self._queue_interval_for(r)
            qi_str = f"⏳{qi}s" if qi > 0 else ""
            # 队列模式下冷却检查被跳过（队列分支先于冷却检查 continue），标记失效避免误判
            if cd <= 0:
                cd_str = ""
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
            parts = [en_status, f"#{idx}", self._rule_name(r), hide_status, cd_str, qi_str, qmax_str, at_str, ct_str, sf_str]
            lines.append(" ".join(p for p in parts if p))
        return lines

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        """列出与当前会话相关的所有转发规则"""
        source_umo = str(event.unified_msg_origin)
        rules = self.config.get("rules", [])
        matched = [(idx, r) for idx, r in enumerate(rules, start=1)
                   if source_umo in MsgForward._umo_list(r, "source_umo")]
        if not matched:
            yield event.plain_result(f"📭 当前会话 {source_umo} 没有规则")
            return

        lines = [f"📜 当前会话({source_umo}) 的规则："]
        lines.extend(self._format_rules(matched))
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("hide")
    async def cmd_hide_header(self, event: AstrMessageEvent, rid: str):
        """切换规则的来源信息显示状态（隐藏/显示）"""
        msg = self._toggle_rule_field(rid, "hide_header", "来源信息已隐藏", "来源信息已显示")
        if msg is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("toggle")
    async def cmd_toggle(self, event: AstrMessageEvent, rid: str):
        """切换规则的启用状态（启用/停用）"""
        msg = self._toggle_rule_field(rid, "enabled", "已启用", "已停用")
        if msg is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("remark")
    async def cmd_remark(self, event: AstrMessageEvent, rid: str, remark: str = ""):
        """设置规则的备注名称（留空清除备注，恢复默认显示）"""
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        remark = (remark or "").strip()
        if remark:
            rule["remark"] = remark
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid} 备注已设为：{remark}")
        else:
            rule.pop("remark", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid} 备注已清除（恢复为默认显示）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("cooldown")
    async def cmd_cooldown(self, event: AstrMessageEvent, args: str = ""):
        """查看/设置转发冷却时间。

        用法：
          /mf cooldown                查看当前冷却配置
          /mf cooldown default <秒>   设置全局默认冷却（0=关闭）
          /mf cooldown <编号> <秒>    设置某条规则冷却（0=关闭，inherit=继承全局）
        """
        args = (args or "").strip()
        # 无参数：查看当前冷却配置
        if not args:
            default_cd = int(self._conf_get("default_cooldown_seconds", 0) or 0)
            lines = [f"📋 转发冷却：全局默认 ❄{default_cd}s" if default_cd > 0 else "📋 转发冷却：全局默认 ❄关闭"]
            rules = self.config.get("rules", [])
            has_per_rule = False
            for idx, r in enumerate(rules, start=1):
                cd = r.get("cooldown_seconds")
                if cd is None:
                    continue
                cd = int(cd)
                if not has_per_rule:
                    lines.append("规则级冷却：")
                    has_per_rule = True
                lines.append(f"  #{idx} | {self._rule_name(r)} | ❄{cd}s" if cd > 0 else f"  #{idx} | {self._rule_name(r)} | ❄关闭")
            if not has_per_rule:
                lines.append("（所有规则使用全局默认冷却）")
            lines.append("\n用法：/mf cooldown default <秒> 设全局默认；/mf cooldown <编号> <秒|inherit> 设规则级")
            yield event.plain_result("\n".join(lines))
            return

        parts = args.split()
        # 首参数为 default：设置全局默认冷却
        if parts[0].lower() == "default":
            if len(parts) != 2:
                yield event.plain_result("❌ 用法：/mf cooldown default <秒>（非负整数）")
                return
            try:
                val = int(parts[1])
                if val < 0:
                    raise ValueError
            except ValueError:
                yield event.plain_result("❌ 用法：/mf cooldown default <秒>（非负整数）")
                return
            self._conf_set("default_cooldown_seconds", val)
            self.config.save_config()
            desc = f"❄{val}s" if val > 0 else "❄关闭"
            yield event.plain_result(f"✅ 全局默认冷却已设为 {desc}")
            return

        # 单参数（纯数字）：兼容旧用法，设置全局默认冷却
        if len(parts) == 1:
            try:
                val = int(parts[0])
                if val < 0:
                    raise ValueError
            except ValueError:
                yield event.plain_result("❌ 用法：/mf cooldown default <秒> 设全局默认；/mf cooldown <编号> <秒|inherit> 设规则级")
                return
            self._conf_set("default_cooldown_seconds", val)
            self.config.save_config()
            desc = f"❄{val}s" if val > 0 else "❄关闭"
            yield event.plain_result(f"✅ 全局默认冷却已设为 {desc}")
            return

        # 双参数：设置规则级冷却
        rid, arg = parts[0], parts[1].strip().lower()
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        if arg == "inherit":
            rule.pop("cooldown_seconds", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rule)}）冷却已重置为继承全局默认")
            return
        try:
            val = int(arg)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 用法：/mf cooldown <编号> <秒|inherit>，秒必须是非负整数")
            return
        rule["cooldown_seconds"] = val
        self.config["rules"] = rules
        self.config.save_config()
        desc = f"❄{val}s" if val > 0 else "❄关闭"
        yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rule)}）冷却已设为 {desc}")

    # ----- 内容类型筛选命令（v0.5.0） -----

    @staticmethod
    def _parse_content_type_args(tokens) -> tuple[set | None, str]:
        """解析内容类型参数序列（/mf content 命令用），返回 (类型集合, 错误信息)。

        支持 all（全部类型）与别名（text/img/sticker/emoji/voice/mention 等）；
        含未知类型或为空时返回 (None, 错误提示)，由调用方直接回复给用户。"""
        out = set()
        for tok in tokens:
            t = str(tok).strip().lower()
            if not t:
                continue
            if t == "all":
                out.update(CONTENT_TYPES.keys())
                continue
            key = _CONTENT_TYPE_ALIASES.get(t)
            if not key:
                return None, f"❌ 未知内容类型「{tok}」，用 /mf content list 查看可用类型"
            out.add(key)
        if not out:
            return None, "❌ 未指定任何内容类型，例：/mf content default plain image"
        return out, ""

    @staticmethod
    def _content_types_text(allowed: set) -> str:
        """把内容类型集合格式化为按固定顺序的中文显示名（顿号分隔）。"""
        return "、".join(label for key, label in CONTENT_TYPES.items() if key in allowed)

    @staticmethod
    def _rule_content_types_raw(rule: dict) -> set:
        """读取规则显式配置的 content_types（list 或逗号分隔字符串），返回类型键集合。

        仅解析规则自身的覆盖值，不做全局回退；未配置/为空返回空集合。"""
        ct = rule.get("content_types")
        if isinstance(ct, str):
            ct = [x for x in ct.split(",") if x.strip()]
        if not isinstance(ct, (list, tuple)):
            return set()
        return {_CONTENT_TYPE_ALIASES.get(str(x).strip().lower()) for x in ct} - {None}

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("content")
    async def cmd_content(self, event: AstrMessageEvent, args: str = ""):
        """查看/设置转发的内容类型筛选（多选，未勾选的类型不转发）"""
        args = (args or "").strip()
        # 无参数或 list：查看当前配置与可用类型
        if not args or args.lower() == "list":
            default_types = _content_types_for({}, self.config)
            lines = [
                "📦 内容类型筛选（多选，未勾选的类型不转发）：",
                f"  全局默认：{self._content_types_text(default_types)}",
            ]
            rules = self.config.get("rules", [])
            has_override = False
            for idx, r in enumerate(rules, start=1):
                keys = self._rule_content_types_raw(r)
                if not keys:
                    continue
                if not has_override:
                    lines.append("规则级覆盖：")
                    has_override = True
                lines.append(f"  #{idx} | {self._rule_name(r)} | {self._content_types_text(keys)}")
            if not has_override:
                lines.append("（所有规则继承全局默认）")
            else:
                lines.append("（其余规则继承全局默认）")
            lines.append(
                "类型：plain=文字 command=指令 image=图片 face=表情 record=语音 video=视频 file=文件 at=@提及 other=其他\n"
                "      指令=以唤醒词开头的整条消息，默认不勾选（即指令消息默认不转发）\n"
                "别名：text=文字 cmd/指令=指令 img=图片 sticker/emoji=表情 voice=语音 mention=@提及 all=全部\n"
                "      中文名可直接使用，例：/mf content 2 表情（等价 face）、/mf content 3 图片 文字\n"
                "用法：/mf content default <类型...> 设全局默认（all=全选）；\n"
                "/mf content <编号> <类型...> 设规则级；/mf content <编号> inherit 继承全局"
            )
            yield event.plain_result("\n".join(lines))
            return

        parts = args.split()
        # default 前缀：设置全局默认内容类型
        if parts[0].lower() == "default":
            types, err = self._parse_content_type_args(parts[1:])
            if types is None:
                yield event.plain_result(err)
                return
            self._conf_set("default_content_types", [k for k in CONTENT_TYPES if k in types])
            self.config.save_config()
            yield event.plain_result(f"✅ 全局默认内容类型已设为：{self._content_types_text(types)}")
            return

        # 规则级：<编号> <类型...|inherit>
        rid = parts[0]
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        if len(parts) == 1:
            yield event.plain_result(
                "❌ 用法：/mf content <编号> <类型...|inherit>\n"
                "例：/mf content 2 表情 或 /mf content 2 face（只转发表情）；\n"
                "/mf content 3 文字 图片 或 /mf content 3 plain image（只转发文字和图片）；\n"
                "/mf content 2 all（全选）；/mf content 2 inherit（继承全局默认）"
            )
            return
        if len(parts) == 2 and parts[1].strip().lower() == "inherit":
            rule.pop("content_types", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rule)}）内容类型已重置为继承全局默认")
            return
        types, err = self._parse_content_type_args(parts[1:])
        if types is None:
            yield event.plain_result(err)
            return
        rule["content_types"] = [k for k in CONTENT_TYPES if k in types]
        self.config["rules"] = rules
        self.config.save_config()
        yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rule)}）内容类型已设为：{self._content_types_text(types)}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("listall")
    async def cmd_list_all(self, event: AstrMessageEvent):
        """列出所有转发规则"""
        rules = self.config.get("rules", [])
        if not rules:
            yield event.plain_result("📭 暂无规则")
            return

        lines = ["📜 所有转发规则："]
        lines.extend(self._format_rules(list(enumerate(rules, start=1))))
        yield event.plain_result("\n".join(lines))

    @staticmethod
    def _filter_item_tag(item_type: str) -> str:
        """过滤条目的类型标记：正则 / 指令 / 关键词。"""
        return {"regex": "[正]", "command": "[指]"}.get(item_type, "[关]")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("filter")
    async def cmd_filter_list(self, event: AstrMessageEvent):
        """查看当前的过滤配置（含指令处理方式，只读）"""
        filter_mode = self._conf_get("filter_mode", "off")
        patterns_data = MsgForward._unwrap_patterns(self._conf_get("filter_patterns"))

        mode_text = {"off": "关闭", "blacklist": "黑名单", "whitelist": "白名单"}.get(filter_mode, filter_mode)
        lines = [f"📋 全局过滤：{mode_text}" + (f"（共 {len(patterns_data)} 条）" if patterns_data else "")]

        if filter_mode == "off":
            lines.append("      （关闭，未启用过滤）")
        elif not patterns_data:
            lines.append("      （已启用但未配置过滤规则）")
        else:
            for i, item in enumerate(patterns_data, start=1):
                tp, val = MsgForward._parse_filter_item(item)
                lines.append(f"      {MsgForward._filter_item_tag(tp)} {i}. {val}")

        # 指令消息：以唤醒词开头的整条消息归入内容类型「指令」，默认不勾选=不转发
        lines.append(
            f"\n🎯 指令消息：按内容类型「指令」处理"
            f"｜唤醒词：{' / '.join(_global_wake_prefixes())}（跟随 AstrBot 全局唤醒词）"
        )
        lines.append("      默认不转发（「指令」默认不勾选，用 /mf content 勾选后才会转发）")

        # 显示各规则的单独过滤配置
        rules = self.config.get("rules", [])
        has_per_rule = False
        for idx, r in enumerate(rules, start=1):
            rfm = r.get("filter_mode", "inherit")
            rfp = r.get("filter_patterns", [])
            if rfm != "inherit" or (rfp and len(rfp) > 0):
                if not has_per_rule:
                    lines.append(f"\n📋 规则级过滤（共 {len(rules)} 条规则）：")
                    has_per_rule = True
                rm_text = {"off": "关闭", "blacklist": "黑名单", "whitelist": "白名单"}.get(rfm, "继承全局") if rfm != "inherit" else "继承全局"
                lines.append(f"  #{idx} | {self._rule_name(r)} | {rm_text}")
                if rfp:
                    for j, item in enumerate(rfp, start=1):
                        tp, val = MsgForward._parse_filter_item(str(item))
                        lines.append(f"      {MsgForward._filter_item_tag(tp)} {j}. {val}")

        if not has_per_rule:
            lines.append("（所有规则使用全局过滤配置）")

        # 显示冷却配置
        default_cd = self._conf_get("default_cooldown_seconds", 0)
        cd_desc = f"{default_cd}s" if int(default_cd) > 0 else "关闭"
        lines.append(f"\n📋 转发冷却：全局默认 ❄{cd_desc}")
        for idx, r in enumerate(rules, start=1):
            if r.get("cooldown_seconds") is None:
                continue
            try:
                cd_val = max(int(r.get("cooldown_seconds") or 0), 0)
            except (TypeError, ValueError):
                cd_val = 0
            if cd_val > 0:
                tail = "（队列中失效）" if self._cooldown_ignored(r) else ""
                lines.append(f"  #{idx} | {self._rule_name(r)} | ❄{cd_val}s{tail}")
            else:
                lines.append(f"  #{idx} | {self._rule_name(r)} | ❄关闭")

        # 用户黑白名单摘要（按发送者过滤，详细配置用 /mf sender）
        g_sender_mode = _sender_filter_mode(self._conf_get("sender_filter_mode", "off"))
        g_sender_entries = _unwrap_sender_entries(self._conf_get("sender_filter_list"))
        lines.append(
            f"\n👤 用户黑白名单：{_SENDER_FILTER_MODE_TEXT[g_sender_mode]}"
            + (f"（{len(g_sender_entries)} 人）" if g_sender_entries else "")
        )
        lines.append("      用 /mf sender 查看 / 设置（按发送者过滤，全局与规则级两级）")

        lines.append(
            "\n用法：指令是否转发用 /mf content 勾选「指令」（默认不勾）；"
            "唤醒词跟随 AstrBot 全局配置，插件不单独设置"
        )

        yield event.plain_result("\n".join(lines))

    # ----- 用户黑白名单命令 -----

    @staticmethod
    def _sender_usage_text() -> str:
        """生成 /mf sender 的用法说明文本。"""
        return (
            "用法：\n"
            "/mf sender                                   查看用户黑白名单配置\n"
            "/mf sender default <off|blacklist|whitelist>   设置全局模式（不过滤 / 黑名单 / 白名单）\n"
            "/mf sender default add|del <UID...>          增删全局名单（UID 见 /sid 输出的 UID 行，多个用空格分隔）\n"
            "/mf sender default clear                     清空全局名单\n"
            "/mf sender <编号> <模式|inherit>              设置某条规则的模式（inherit=继承全局）\n"
            "/mf sender <编号> add|del <用户...>|clear     增删 / 清空某条规则的名单"
        )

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

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("sender")
    async def cmd_sender(self, event: AstrMessageEvent, args: str = ""):
        """查看 / 设置用户黑白名单（按消息发送者过滤，全局与规则级两级）"""
        args = (args or "").strip()
        if not args:
            yield event.plain_result(self._sender_view_text())
            return

        parts = args.split()
        to_global = parts[0].strip().lower() in ("default", "全局")
        rules: list = []
        rule: dict | None = None
        rid = ""
        if to_global:
            holder: dict = self.config
            target_label = "全局"
        else:
            rid = parts[0]
            rules, _, rule = self._get_rule(rid)
            if rule is None:
                yield event.plain_result(f"❌ 规则 #{rid} 不存在")
                return
            holder = rule
            target_label = f"规则 #{rid}（{self._rule_name(rule)}）"

        rest = parts[1:]
        if not rest:
            yield event.plain_result("❌ " + self._sender_usage_text())
            return

        op = rest[0].strip().lower()
        # 名单增删：add / del <用户...>、clear
        if op in ("add", "del", "delete", "remove", "rm", "clear"):
            current = _unwrap_sender_entries(holder.get("sender_filter_list"))
            if op == "clear":
                entries: list[str] = []
            else:
                if len(rest) < 2:
                    yield event.plain_result("❌ add / del 后面要跟 UID（见 /sid 输出的 UID，多个用空格分隔）")
                    return
                if op == "add":
                    entries = list(current)
                    seen = {entry.casefold() for entry in entries}
                    for item in rest[1:]:
                        entry = item.strip()
                        if entry and entry.casefold() not in seen:
                            seen.add(entry.casefold())
                            entries.append(entry)
                else:
                    removals = {item.strip().casefold() for item in rest[1:] if item.strip()}
                    entries = [entry for entry in current if entry.casefold() not in removals]
                    if len(entries) == len(current):
                        yield event.plain_result(f"❌ {target_label}的名单里没有：{' '.join(rest[1:])}")
                        return
            if entries:
                holder["sender_filter_list"] = "\n".join(entries)
            else:
                # 清空后删除字段：规则级回到继承全局名单，全局回到「不按用户过滤」
                holder.pop("sender_filter_list", None)
            if rule is not None:
                self.config["rules"] = rules
            self.config.save_config()
            mode_now, _ = _sender_filter_for(rule, self.config)
            tail = (
                f"，当前模式：{_SENDER_FILTER_MODE_TEXT[mode_now]}"
                if mode_now != "off"
                else "，当前模式：不过滤（名单暂不生效）"
            )
            yield event.plain_result(f"✅ {target_label}的用户名单已更新（{len(entries)} 人）{tail}")
            return

        # 模式设置：off / blacklist / whitelist（规则级另有 inherit）
        mode = _SENDER_FILTER_MODE_ALIASES.get(op)
        if mode is None:
            yield event.plain_result("❌ " + self._sender_usage_text())
            return
        if mode == "inherit":
            if rule is None:
                yield event.plain_result("❌ 全局只能设为 off / blacklist / whitelist，规则级才能 inherit（继承全局）")
                return
            rule.pop("sender_filter_mode", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ {target_label}用户名单模式已重置为继承全局")
            return
        holder["sender_filter_mode"] = mode
        if rule is not None:
            self.config["rules"] = rules
        self.config.save_config()
        _, entries_now = _sender_filter_for(rule, self.config)
        warn = "（名单为空，暂不生效，用 add 添加用户）" if mode != "off" and not entries_now else ""
        yield event.plain_result(
            f"✅ {target_label}用户名单模式已设为 {_SENDER_FILTER_MODE_TEXT[mode]}{warn}"
        )

    @mf.group("queue")
    def queue(self):
        """queue 命令组：发送队列配置"""
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("status")
    async def cmd_queue_status(self, event: AstrMessageEvent):
        """查看发送队列状态与配置"""
        enabled = bool(self._conf_get("queue_enabled", True))
        default_qi = int(self._conf_get("default_queue_interval_seconds", 0) or 0)
        max_size = int(self._conf_get("queue_max_size", 0) or 0)
        retention = int(self._conf_get("queue_media_retention_hours", 0) or 0)
        if retention <= 0:
            retention = 24
        pending = self._queue_total_size()

        lines = [
            "📋 发送队列状态：",
            f"  总开关：{'🟢 已启用' if enabled else '⛔ 已停用'}",
            f"  消费状态：{'⏸️ 已暂停' if self._queue_paused else '▶️ 运行中'}",
            f"  默认间隔：{'⏳' + str(default_qi) + 's' if default_qi > 0 else '关闭'}",
            f"  队列总上限：{'无限制' if max_size <= 0 else str(max_size) + ' 条'}",
            f"  媒体本地化：{self._queue_localize_label()}",
            f"  节奏模式：{self._queue_pacing_label()}",
            f"  媒体缓存保留：{retention} 小时",
            f"  当前积压：{pending} 条",
        ]
        if not enabled:
            # 只在确实有规则设了间隔时才提示，否则开关关着也是正常状态
            queued_rules = sum(
                1
                for r in self.config.get("rules", [])
                if isinstance(r, dict) and self._queue_interval_for(r) > 0
            )
            if queued_rules:
                lines.append(
                    f"  ⚠️ 总开关已停用，{queued_rules} 条设置了间隔的规则正在立即转发"
                    f"（/mf queue on 恢复队列）"
                )
            else:
                lines.append("  ⛔ 总开关已停用，所有规则立即转发")
        if self._queue_paused:
            lines.append("  ⚠️ 队列已暂停，积压消息暂不发送（/mf queue resume 恢复）")
        lines.append("\n📋 各规则队列（间隔 / 长度上限 / 当前积压）：")
        lines.extend(self._queue_rule_table_lines())
        lines.append(
            "\n提示：下表规则已进入队列模式，其冷却 ❄ 会被跳过（队列间隔本身已在限流），"
            "/mf list 中以 ❄失效(队列中) 标记"
        )
        lines.append(
            "\n用法：/mf queue maxsize <条数>（或 default <条数>）设总上限；"
            "/mf queue maxsize <编号> <条数|inherit> 设规则级长度上限"
        )
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("on")
    async def cmd_queue_on(self, event: AstrMessageEvent):
        """启用发送队列总开关"""
        self._conf_set("queue_enabled", True)
        self.config.save_config()
        yield event.plain_result("✅ 发送队列已启用")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("off")
    async def cmd_queue_off(self, event: AstrMessageEvent):
        """停用发送队列总开关"""
        self._conf_set("queue_enabled", False)
        self.config.save_config()
        yield event.plain_result("✅ 发送队列已停用（规则设置的间隔将不再生效）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("interval")
    async def cmd_queue_interval(self, event: AstrMessageEvent, seconds: str):
        """设置全局默认发送队列间隔（秒），0=关闭"""
        try:
            val = int(seconds)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 间隔必须是非负整数（秒），如 /mf queue interval 5")
            return
        self._conf_set("default_queue_interval_seconds", val)
        self.config.save_config()
        desc = f"⏳{val}s" if val > 0 else "关闭"
        yield event.plain_result(f"✅ 全局默认队列间隔已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("maxsize")
    async def cmd_queue_maxsize(self, event: AstrMessageEvent, size: str = ""):
        """设置发送队列长度上限。

        用法：
          /mf queue maxsize                      查看总上限与各规则长度上限
          /mf queue maxsize <条数>               设置全局队列总上限（0=不限制）
          /mf queue maxsize default <条数>       同上（与规则编号区分）
          /mf queue maxsize <编号> <条数>        设置某条规则的队列长度上限（0=不限制）
          /mf queue maxsize <编号> inherit       重置为继承全局上限
        """
        args = (size or "").strip()
        # 无参数：查看当前配置
        if not args:
            gmax = self._queue_global_max()
            lines = [
                f"📋 队列总上限：{'无限制' if gmax <= 0 else str(gmax) + ' 条'}",
                "各规则队列长度上限（间隔 / 上限 / 当前积压）：",
            ]
            lines.extend(self._queue_rule_table_lines())
            lines.append(
                "\n用法：/mf queue maxsize <条数>（或 default <条数>）设总上限；"
                "/mf queue maxsize <编号> <条数|inherit> 设规则级长度上限"
            )
            yield event.plain_result("\n".join(lines))
            return

        parts = args.split()
        # default 前缀：设置全局总上限
        if parts[0].lower() == "default":
            if len(parts) != 2:
                yield event.plain_result("❌ 用法：/mf queue maxsize default <条数>（非负整数）")
                return
            try:
                val = int(parts[1])
                if val < 0:
                    raise ValueError
            except ValueError:
                yield event.plain_result("❌ 用法：/mf queue maxsize default <条数>（非负整数）")
                return
            self._conf_set("queue_max_size", val)
            self.config.save_config()
            desc = "不限制" if val == 0 else f"{val} 条"
            yield event.plain_result(f"✅ 发送队列总上限已设为 {desc}")
            return

        # 单参数（纯数字）：兼容旧用法，设置全局总上限
        if len(parts) == 1:
            try:
                val = int(parts[0])
                if val < 0:
                    raise ValueError
            except ValueError:
                yield event.plain_result(
                    "❌ 用法：/mf queue maxsize <条数>（全局总上限）或 "
                    "/mf queue maxsize <编号> <条数|inherit>（规则级）"
                )
                return
            self._conf_set("queue_max_size", val)
            self.config.save_config()
            desc = "不限制" if val == 0 else f"{val} 条"
            yield event.plain_result(f"✅ 发送队列总上限已设为 {desc}")
            return

        # 双参数：设置规则级队列长度上限
        rid, arg = parts[0], parts[1].strip().lower()
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        if arg == "inherit":
            # 删除键 → 恢复为继承全局上限（无独立上限）
            rules[idx].pop("queue_max_size", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）队列长度上限已重置为继承全局")
            return
        try:
            val = int(arg)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result(
                "❌ 用法：/mf queue maxsize <编号> <条数|inherit>，条数必须是非负整数，如 /mf queue maxsize 2 10"
            )
            return
        rules[idx]["queue_max_size"] = val
        self.config["rules"] = rules
        self.config.save_config()
        desc = "不限制（继承全局总上限）" if val == 0 else f"≤{val} 条"
        yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）队列长度上限已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("retention")
    async def cmd_queue_retention(self, event: AstrMessageEvent, hours: str):
        """设置队列媒体缓存保留时长（小时），0=默认24小时"""
        try:
            val = int(hours)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 保留时长必须是非负整数（小时），如 /mf queue retention 48")
            return
        self._conf_set("queue_media_retention_hours", val)
        self.config.save_config()
        desc = f"{val} 小时" if val > 0 else "默认 24 小时"
        yield event.plain_result(f"✅ 队列媒体缓存保留时长已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("set")
    async def cmd_queue_set(self, event: AstrMessageEvent, rid: str, seconds: str):
        """设置某条规则的队列间隔（秒），0=关闭该规则队列，inherit=重置为继承全局"""
        try:
            idx = int(rid) - 1
        except ValueError:
            yield event.plain_result("❌ 用法：/mf queue set <规则编号> <秒|inherit>，如 /mf queue set 2 5 或 /mf queue set 2 inherit")
            return
        rules = list(self.config.get("rules", []))
        if idx < 0 or idx >= len(rules):
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return

        arg = (seconds or "").strip().lower()
        if arg == "inherit":
            # 删除键 → 恢复为继承全局默认间隔
            rules[idx].pop("queue_interval_seconds", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）队列间隔已重置为继承全局默认")
            return

        try:
            val = int(arg)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 用法：/mf queue set <规则编号> <秒|inherit>，秒必须是非负整数，如 /mf queue set 2 5")
            return
        rules[idx]["queue_interval_seconds"] = val
        self.config["rules"] = rules
        self.config.save_config()
        desc = f"⏳{val}s" if val > 0 else "关闭（立即转发）"
        yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）队列间隔已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("clear")
    async def cmd_queue_clear(self, event: AstrMessageEvent):
        """清空当前积压的发送队列，并清理队列媒体缓存"""
        n = self._queue_total_size()
        # 先取消在途发送，避免清空后又把旧条目发出去
        for tasks in list(self._queue_tasks.values()):
            for task in list(tasks):
                task.cancel()
        self._queue_tasks.clear()
        for q in self._rule_queues.values():
            while not q.empty():
                try:
                    q.get_nowait()
                    q.task_done()
                except asyncio.QueueEmpty:
                    break
        self._rule_queues.clear()
        # 队列已空，按规则归集的积压计数与下次发送记录一并清零
        self._queue_rule_counts = {}
        self._rule_next_send.clear()
        # 唤醒 worker 及时重算（它可能正睡在某规则的等待时刻上）
        self._queue_wake.set()
        # 同步清空磁盘持久化队列
        try:
            self._save_persisted_queue([])
        except Exception:
            pass
        cache_deleted = self._clear_media_cache()
        msg = f"🗑️ 已清空发送队列（丢弃 {n} 条积压消息）"
        if cache_deleted is not None:
            msg += f"\n🧹 已清理 {cache_deleted} 个队列媒体缓存文件"
        yield event.plain_result(msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("pause")
    async def cmd_queue_pause(self, event: AstrMessageEvent):
        """暂停发送队列消费：已入队的消息暂不发送，新消息仍可入队"""
        if self._queue_paused:
            yield event.plain_result("⏸️ 发送队列已处于暂停状态")
            return
        self._queue_paused = True
        yield event.plain_result(f"⏸️ 发送队列已暂停（当前积压 {self._queue_total_size()} 条暂不发送）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("resume")
    async def cmd_queue_resume(self, event: AstrMessageEvent):
        """恢复发送队列消费"""
        if not self._queue_paused:
            yield event.plain_result("▶️ 发送队列未处于暂停状态")
            return
        self._queue_paused = False
        # 唤醒 worker：它可能正睡在等待条目的唤醒事件上（见 _queue_worker）
        self._queue_wake.set()
        yield event.plain_result(f"▶️ 发送队列已恢复（继续发送积压的 {self._queue_total_size()} 条消息）")

    def _clear_media_cache(self) -> int | None:
        """清空队列媒体缓存目录（AstrBot data 目录下 media/）下的所有文件。

        返回删除的文件数；目录不存在时返回 None（表示无缓存可清理）。"""
        tmp_dir = _get_media_cache_dir()
        if not tmp_dir.exists():
            return None
        deleted = 0
        for f in tmp_dir.iterdir():
            if f.is_file():
                try:
                    f.unlink()
                    deleted += 1
                except OSError:
                    pass
        return deleted

    async def _resolve_file_urls(self, event: AstrMessageEvent, chain):
        """为链中无 URL 的 File 组件尝试从原始 OneBot 消息获取下载 URL。

        通过 `event.message_obj.raw_message` 获取原始 OneBot 消息段中的 `file_id`，
        调用 `get_group_file_url` API 获取下载 URL，使 File 组件能通过 URL 转发
        （而非本地路径，NapCat 读不到跨进程的容器内本地路径）。"""
        umo = str(event.unified_msg_origin)
        raw_event = getattr(event.message_obj, "raw_message", None)
        if not raw_event or not isinstance(raw_event, dict):
            return chain

        raw_segments = raw_event.get("message")
        if not isinstance(raw_segments, list):
            return chain

        # 从原始消息段中提取 file_path → url 映射
        file_url_map = {}
        for seg in raw_segments:
            if seg.get("type") != "file":
                continue
            data = seg.get("data", {})
            file_path = data.get("file", "")
            url = data.get("url", "")
            if url and url.startswith(("http://", "https://")):
                file_url_map[file_path] = url
            elif data.get("file_id"):
                # 尝试调用 OneBot API 获取下载 URL
                try:
                    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
                    parts = umo.split(":")
                    group_id = parts[2] if len(parts) >= 3 and parts[1] == "GroupMessage" else None
                    if not group_id:
                        continue
                    for platform in self.context.platform_manager.get_insts():
                        if isinstance(platform, AiocqhttpAdapter):
                            ret = await platform.bot.call_action(
                                action="get_group_file_url",
                                file_id=data["file_id"],
                                group_id=group_id,
                            )
                            if ret and "url" in ret:
                                file_url_map[file_path] = ret["url"]
                                logger.info("ℹ️ 通过 get_group_file_url 获取到文件下载 URL")
                except ImportError:
                    pass
                except Exception as e:
                    logger.warning(f"⚠️ 调用 get_group_file_url 失败: {e}")

        if not file_url_map:
            return chain

        # 替换链中无 URL 的 File 组件（有 URL 的用最新获取的 URL 替换，可能更有效/未过期）
        cleaned = []
        for comp in chain:
            if isinstance(comp, File):
                name = getattr(comp, "name", None) or ""
                file_ = getattr(comp, "file_", None) or ""
                url = getattr(comp, "url", None) or ""
                if url and url.startswith(("http://", "https://")):
                    new_url = file_url_map.get(name) or file_url_map.get(file_)
                    if new_url and new_url != url:
                        cleaned.append(File(name=name, url=new_url))
                        continue
                    cleaned.append(comp)
                    continue
                # 用文件名或 file_ 路径匹配（OneBot 消息段 file 字段可能是文件名或路径）
                matched_url = file_url_map.get(name) or file_url_map.get(file_)
                if matched_url:
                    cleaned.append(File(name=name, url=matched_url))
                    continue
            cleaned.append(comp)
        return cleaned

    def _target_platform_type(self, target: str) -> str:
        """解析目标 UMO 对应平台适配器的类型（如 aiocqhttp）；无法解析返回空串。"""
        platform_id = str(target).split(":", 1)[0].strip()
        if not platform_id:
            return ""
        try:
            inst = self.context.get_platform_inst(platform_id)
            if inst is None:
                return ""
            return str(inst.meta().name or "").lower()
        except Exception:
            return ""

    def _degrade_forward_for_target(self, chain: list, target: str) -> list:
        """目标平台不支持发送 Nodes（合并转发）时，降级为文本占位。

        合并转发只有 QQ 系（aiocqhttp）与 satori 适配器能重新上传，跨平台目标
        （Telegram / Discord / 微信等）发送 Nodes 会因无对应组件而报错，故降级为
        [聊天记录] 文本，至少不丢失「这里有一条聊天记录」的信息。"""
        if not chain or not any(isinstance(c, (Node, Nodes)) for c in chain):
            return chain
        if self._target_platform_type(target) in _NODES_TARGET_PLATFORMS:
            return chain
        logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 目标平台不支持合并转发，已降级为文本占位 → {target}")
        return [Plain(text=_FORWARD_PLACEHOLDER) if isinstance(c, (Node, Nodes)) else c for c in chain]

    # ----- 合并转发：协议端原生转发（默认启用，同协议端时优先） -----

    def _conf_bool(self, key: str, default: bool) -> bool:
        """读取布尔配置，兼容字符串形式的 false / 0 / off / no。"""
        val = self._conf_get(key, default)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "off", "no")
        return bool(val)

    def _forward_send_mode(self) -> str:
        """合并记录的发送方式（配置 forward_send_mode）：auto / native / rebuild。

        - auto：能原生就原生；记录里有能还原的聊天记录卡片时改走重建，把内层还原成
          可点开的嵌套记录；
        - native：一律优先让协议端搬运，不因卡片改走重建（重建兜底时卡片原样 XML）；
        - rebuild：一律逐条重建，卡片尽量还原、取不回时原样发卡片。

        该键缺失时按旧版两个布尔开关推导，保证升级后行为与旧配置一致：
        `forward_native_relay=false` → rebuild；原生开但 `forward_card_auto_rebuild=false`
        → native。"""
        mode = str(self._conf_get("forward_send_mode", "") or "").strip().lower()
        if mode in _FORWARD_SEND_MODES:
            return mode
        if not self._conf_bool("forward_native_relay", True):
            return "rebuild"
        if not self._conf_bool("forward_card_auto_rebuild", True):
            return "native"
        return "auto"

    def _native_forward_enabled(self) -> bool:
        """是否优先尝试协议端原生转发合并转发（发送方式为 auto / native 时开启）。

        开启时，源消息就是一条合并转发、且目标与源在同一个 QQ 协议端实例上，就先让
        协议端自己搬这条记录（`forward_group_single_msg` / `forward_friend_single_msg`）：
        记录内容、发送者身份、嵌套层数、内嵌卡片全部原样保留，省掉「拉取→重建→重传」
        这一圈，也不会因重建丢头像或把深层记录压成文字。失败、跨平台、跨实例、消息里
        混排了别的内容时一律回退到重建链路，所以它只是一条快路径，不是唯一路径。"""
        return self._forward_send_mode() in ("auto", "native")

    def _forward_card_auto_rebuild(self) -> bool:
        """重建时是否尝试还原「聊天记录」卡片（auto / rebuild 开启，native 关闭）。

        auto / rebuild：先探测卡片能否按 `m_resid` / `m_fileName` 取回内容——能取回
        就还原成可点开的嵌套记录，取不回则改发原样 XML 卡片。
        native：不探测、不还原，重建兜底时卡片直接原样 XML 发出。"""
        return self._forward_send_mode() in ("auto", "rebuild")

    def _same_platform_instance(self, event: AstrMessageEvent, target: str) -> bool:
        """目标会话是否与事件来源在同一个协议端实例上（原生转发的硬前提）。

        原生转发是「让某个协议端去搬一条它自己看得见的消息」，源与目标必须由同一个
        适配器实例服务；跨账号 / 跨实例 / 跨平台时该消息在目标端不存在，只能重建。"""
        source_id = str(event.get_platform_id() or "")
        target_platform = str(target).split(":", 1)[0].strip()
        if not source_id or not target_platform:
            return False
        return source_id == target_platform

    def _native_forward_ready(self, event: AstrMessageEvent, chain, target: str) -> bool:
        """判断这条消息能否对目标走原生转发（所有前提都满足才返回 True）。

        前提：开关开启 → 整条消息就是一条合并转发 → 目标与源同实例 → 双方都是
        aiocqhttp → 目标会话类型可解析（群聊 / 私聊）→ 能拿到源消息 message_id。
        任何一条不满足都返回 False，由调用方回退到重建链路。"""
        if not self._native_forward_enabled():
            return False
        if not _is_single_forward_chain(chain):
            return False
        if not self._same_platform_instance(event, target):
            return False
        platform_type = self._target_platform_type(target)
        if platform_type not in _NATIVE_FORWARD_PLATFORMS:
            return False
        if not _native_forward_message_id(event):
            return False
        parts = str(target).split(":")
        if len(parts) != 3 or not parts[1] or not parts[2].strip():
            return False
        return True

    def _bot_of_platform(self, platform_id: str):
        """按平台实例 ID 取 OneBot 协议端（队列发送时事件已结束，只能靠实例反查）。"""
        if not platform_id:
            return None
        try:
            inst = self.context.get_platform_inst(platform_id)
        except Exception:
            return None
        bot = getattr(inst, "bot", None)
        if bot is not None and hasattr(bot, "call_action"):
            return bot
        return None

    async def _probe_card_restorable(self, bot, raw: str) -> bool:
        """探测一张「聊天记录」卡片能否按 m_resid / m_fileName 取回内容。

        取回任意一份内容即可还原成嵌套记录；两者都取不到说明协议端读不到这份卡片
        （例如 SnowLuma 对只剩 m_fileName 的卡片一律返回 retcode=100），此时不该
        把卡片降级成文字，应当保留原生转发或原样 XML 卡片。"""
        if bot is None or not raw:
            return False
        card = _forward_card_ref(raw)
        for handle in (card.resid, card.file_name):
            if not handle:
                continue
            try:
                payload = _unwrap_onebot_data(
                    await bot.call_action("get_forward_msg", id=handle)
                )
            except Exception:
                continue
            if _forward_messages_of(payload):
                return True
        return False

    async def _record_card_state(self, bot, message_id: str) -> str:
        """这条消息对应的合并记录里「聊天记录」卡片的可还原性。

        返回三态：
        - "none"：没有卡片，或用户关闭了卡片自动重建（选择一律走原生转发）；
        - "restorable"：有卡片且每张都能取回内容，交给重建链路还原成嵌套记录
          （原生转发会把 xml 段搬过去，QQ 客户端显示成 `[XML消息]` 且点不开）；
        - "unresolvable"：有卡片但至少一张取不回，不拦原生转发——重建同样还原
          不了，只会把卡片降级（取不回时重建改为原样发 XML 卡片）。

        拉不到记录时返回 "none"（不阻断原生转发）：探测本身不该让快路径失效——
        真含卡片的记录通常都能拉到，拉不到时多半记录已失效，原生转发也会失败回退。"""
        if not self._forward_card_auto_rebuild():
            return "none"
        if bot is None or not message_id:
            return "none"
        # 先由 message_id 取出这条消息的 res_id：get_forward_msg 只认记录 ID，
        # 直接传 message_id 会失败（SnowLuma 返回「payload is empty」）。
        forward_id = ""
        try:
            detail = _unwrap_onebot_data(
                await bot.call_action("get_msg", message_id=int(message_id))
            )
        except (TypeError, ValueError):
            # message_id 不是整数（部分协议端用字符串 ID），退回按原值调用
            try:
                detail = _unwrap_onebot_data(
                    await bot.call_action("get_msg", message_id=message_id)
                )
            except Exception:
                detail = {}
        except Exception:
            detail = {}
        for seg in (detail.get("message") or []):
            if isinstance(seg, dict) and seg.get("type") == "forward":
                forward_id = str((seg.get("data") or {}).get("id") or "").strip()
                if forward_id:
                    break
        if not forward_id:
            # 取不到记录 ID 说明不是「可搬运的合并转发」，交给原生转发自己判断
            return "none"
        try:
            payload = _unwrap_onebot_data(
                await bot.call_action("get_forward_msg", id=forward_id)
            )
        except Exception:
            return "none"
        raws = _forward_card_raws(_forward_messages_of(payload))
        if not raws:
            return "none"
        for raw in raws:
            if not await self._probe_card_restorable(bot, raw):
                return "unresolvable"
        return "restorable"

    # 上一次原生转发放弃是否因为「记录里含聊天记录卡片」。
    # 队列路径据此在回退时换用入队时备好的「卡片已还原」链；
    # 卡片是否还原本身由 forward_card_auto_rebuild 决定，这里不做强制。
    _native_card_blocked: bool = False

    async def _forward_by_message_id(self, bot, message_id: str, target: str) -> bool:
        """让协议端把 `message_id` 指向的消息原样转发到目标会话；成功返回 True。

        群聊用 `forward_group_single_msg`（参数 group_id），私聊用
        `forward_friend_single_msg`（参数 user_id）。失败只记 debug：这是快路径，
        调用方会立刻回退到重建链路，不必刷告警。"""
        if bot is None or not message_id:
            return False
        parts = str(target).split(":")
        if len(parts) != 3:
            return False
        msg_type = parts[1].strip()
        conversation_id = parts[2].strip()
        if not conversation_id.isdigit():
            # 两个 action 的会话参数都是整数 ID，非数字说明 UMO 形态不对，直接放弃
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 原生转发跳过：目标会话 ID 非数字（{conversation_id!r}）"
            )
            return False
        if msg_type == "GroupMessage":
            action, params = "forward_group_single_msg", {"group_id": int(conversation_id)}
        elif msg_type == "FriendMessage":
            action, params = "forward_friend_single_msg", {"user_id": int(conversation_id)}
        else:
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 原生转发跳过：未知会话类型 {msg_type!r}"
            )
            return False
        # 含「聊天记录」卡片的记录不能原样搬运：QQ 客户端不解析记录里的 xml 段，
        # 只会显示 `[XML消息]` 且点不开；交给重建链路按 m_resid 还原成嵌套记录
        # 卡片是否拦原生转发取决于「能不能还原」：能还原才值得重建（原生搬过去会被
        # QQ 显示成 `[XML消息]` 且点不开）；还原不了时重建只会把卡片降级，宁可保留原生。
        self._native_card_blocked = False
        card_state = await self._record_card_state(bot, message_id)
        if card_state == "restorable":
            self._native_card_blocked = True
            logger.info(
                f"ℹ️ [astrbot_plugin_msg_forward_cc] 记录内含可还原的聊天记录卡片，"
                f"改走重建链路以便点开 → {target}"
            )
            return False
        if card_state == "unresolvable":
            logger.info(
                f"ℹ️ [astrbot_plugin_msg_forward_cc] 记录内含无法还原的聊天记录卡片，"
                f"保留原生转发以免卡片被降级 → {target}"
            )
        try:
            await bot.call_action(action, message_id=message_id, **params)
        except Exception as e:
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 原生转发失败（{action} → {target}），"
                f"回退重建链路：{e}"
            )
            return False
        logger.info(
            f"ℹ️ [astrbot_plugin_msg_forward_cc] 已通过协议端原生转发合并记录 → {target}"
        )
        return True

    async def _send_native_forward(self, event: AstrMessageEvent, target: str) -> bool:
        """即时转发路径的原生转发入口（协议端与 message_id 都来自当前事件）。"""
        return await self._forward_by_message_id(
            _onebot_bot_of(event), _native_forward_message_id(event), target
        )

    # ----- @昵称反查 qq（v0.5.0 可选增强，默认关闭） -----

    # 群成员列表缓存：group_id → (拉取时间戳, {昵称/群名片: user_id}, {user_id: 昵称},
    # {昵称/群名片: user_id}（仅同群唯一匹配）)
    # 反查 @ 时优先用缓存，避免每条消息都拉一次成员列表
    _group_member_cache: dict = {}
    _GROUP_MEMBER_CACHE_TTL = 300  # 秒
    _GROUP_MEMBER_CACHE_MAX = 32   # 最多缓存的群数，超出按最旧淘汰
    # 同一群的并发拉取合并：group_id → asyncio 任务（避免瞬间多条消息各拉一次）
    _group_member_inflight: dict = {}

    # 聊天记录发送者头像反查用的「全群名册」：显示名 → QQ 号（同名对应多人的不收）
    _forward_book: dict = {}
    _forward_book_at: float = 0.0
    _forward_book_inflight: object | None = None

    def _should_at_lookup(self, rule: dict) -> bool:
        """判断某条规则是否开启「高级 @（昵称反查）」。

        关闭（默认）：转发时 At 一律转为文本 @昵称，不发送真实 At 组件；
        开启：QQ 系目标按 qq 透传真实 At，并按目标群成员列表反查昵称精确 @。
        规则显式设置为 true/false 时按规则值决定；inherit（或未设置）时继承全局配置。
        兼容旧版 bool 存储（True/False）。"""
        val = rule.get("at_nickname_lookup")
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            if val == "true":
                return True
            if val == "false":
                return False
            # "inherit" 或其他值 → 继承全局
        return bool(self._conf_get("at_nickname_lookup", False))

    def _at_lookup_ttl(self) -> int:
        """群成员列表缓存有效期（秒），0 表示每次都重新拉取；默认 300 秒。"""
        try:
            ttl = int(self._conf_get("at_nickname_lookup_cache_ttl", 300) or 0)
        except (TypeError, ValueError):
            ttl = 300
        return max(ttl, 0)

    def _member_cache_get(self, group_id: str):
        """取群成员缓存（未命中或已过期返回 None）；过期项顺手清除。"""
        cached = self._group_member_cache.get(group_id)
        if not cached:
            return None
        ttl = self._at_lookup_ttl()
        if ttl <= 0 or time.time() - cached[0] >= ttl:
            self._group_member_cache.pop(group_id, None)
            return None
        return cached

    def _member_cache_put(self, group_id: str, name_map: dict, id_map: dict, unique_map: dict | None = None):
        """写入群成员缓存，并按上限淘汰最旧的条目。

        unique_map 只保留「显示名 → QQ 号」唯一匹配的键，供聊天记录头像反查使用
        （昵称重名时不能确定是哪个人，宁可不动）。"""
        self._group_member_cache[group_id] = (time.time(), name_map, id_map, unique_map or {})
        max_size = self._GROUP_MEMBER_CACHE_MAX
        if max_size > 0 and len(self._group_member_cache) > max_size:
            oldest = sorted(self._group_member_cache.items(), key=lambda kv: kv[1][0])
            for key, _ in oldest[:len(self._group_member_cache) - max_size]:
                self._group_member_cache.pop(key, None)

    def _aiocqhttp_adapters(self) -> list:
        """取已加载的 aiocqhttp 平台实例列表（不可用时返回空列表）。"""
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
        except Exception as e:
            logger.warning(f"⚠️ 无法加载 aiocqhttp 适配器，群成员反查不可用：{e}")
            return []
        try:
            return [p for p in self.context.platform_manager.get_insts()
                    if isinstance(p, AiocqhttpAdapter)]
        except Exception as e:
            logger.warning(f"⚠️ 获取平台实例失败，群成员反查降级：{e}")
            return []

    async def _fetch_group_member_list(self, group_id: str, quiet: bool = False):
        """调用 get_group_member_list 拉取目标群成员列表（不缓存、不抛异常）。

        逐个已加载平台尝试：按群号数字匹配 AiocqhttpAdapter；匹配不到时回退到
        首个 AiocqhttpAdapter（兼容非 QQ 协议端 / 群号非纯数字的 UMO）。
        全部失败返回 None，由调用方降级为文本 @昵称。quiet=True 时不记录告警，
        供「聊天记录发送者头像反查」使用（记录可能来自机器人已退出的群）。"""
        adapters = self._aiocqhttp_adapters()
        if not adapters:
            return None
        candidates = []
        if group_id.isdigit():
            for p in adapters:
                try:
                    if str(getattr(p, "self_id", "") or "") == group_id:
                        continue
                    candidates.append(p)
                except Exception:
                    candidates.append(p)
        # 数字群号优先逐个尝试；非数字 UMO 或都未命中时回退首个适配器
        for platform in (candidates or adapters[:1]):
            try:
                ret = await platform.bot.call_action(
                    action="get_group_member_list",
                    group_id=int(group_id),
                )
            except Exception as e:
                if quiet:
                    logger.debug(f"ℹ️ 无法获取群 {group_id} 成员列表（聊天记录头像反查跳过）：{e}")
                else:
                    logger.warning(f"⚠️ 拉取群成员列表失败（群 {group_id}），@ 昵称反查降级为文本：{e}")
                continue
            if isinstance(ret, dict):
                # 部分协议端把成员列表包在 {"data": [...]} / {"members": [...]} 里
                for key in ("data", "members", "list"):
                    if isinstance(ret.get(key), list):
                        ret = ret[key]
                        break
            if isinstance(ret, list):
                return ret
        return None

    async def _get_group_member_name_map(self, group_id: str, quiet: bool = False):
        """拉取（或取缓存）目标群成员列表，返回 (昵称→user_id, user_id→昵称) 映射。

        群名片（card）优先、昵称（nickname）兜底；同名时后者覆盖前者。
        缓存有效期由 at_nickname_lookup_cache_ttl 控制；同一群的并发拉取会合并。
        失败返回 (None, None)（不抛异常，由调用方降级为文本 @昵称）。
        quiet=True 时不记录告警，并把「取不到成员列表」的失败结果也缓存一个周期，
        避免每条聊天记录都重复请求机器人已退出的群。"""
        cached = self._member_cache_get(group_id)
        if cached:
            return cached[1], cached[2]
        inflight = self._group_member_inflight.get(group_id)
        if inflight is None:
            inflight = asyncio.ensure_future(self._fetch_group_member_list(group_id, quiet))
            self._group_member_inflight[group_id] = inflight
            inflight.add_done_callback(lambda _t, gid=group_id: self._group_member_inflight.pop(gid, None))
        try:
            ret = await asyncio.shield(inflight)
        except Exception as e:
            if not quiet:
                logger.warning(f"⚠️ 拉取群成员列表失败（群 {group_id}），@ 昵称反查降级为文本：{e}")
            return None, None
        if not ret:
            if quiet:
                self._member_cache_put(group_id, {}, {}, {})
            return None, None
        name_map = {}
        id_map = {}
        candidates: dict[str, set[str]] = {}
        for m in ret:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("user_id", "") or "")
            if not uid:
                continue
            card = (m.get("card") or "").strip()
            nickname = (m.get("nickname") or "").strip()
            display = card or nickname
            if display:
                id_map[uid] = display
            # 群名片优先，昵称作为独立的可匹配键（同名时后出现的覆盖）
            for name in (card, nickname):
                if not name:
                    continue
                name_map[name] = uid
                candidates.setdefault(name, set()).add(uid)
        # 只保留唯一匹配：同名成员无法确定是哪个人，直接放弃（宁可显示默认头像也不错挂）
        unique_map = {name: next(iter(uids)) for name, uids in candidates.items() if len(uids) == 1}
        self._member_cache_put(group_id, name_map, id_map, unique_map)
        if not quiet:
            logger.info(f"ℹ️ 已拉取群 {group_id} 成员列表：{len(id_map)} 人（缓存 {self._at_lookup_ttl()}s）")
        return name_map, id_map

    async def _group_unique_name_map(self, group_id: str) -> dict:
        """某个群的「显示名 → QQ 号」映射（只含同群唯一匹配），供头像反查用。

        复用 @ 昵称反查的成员列表缓存（缓存时长同 at_nickname_lookup_cache_ttl）。
        机器人不在该群时返回空 dict 且不记录告警；失败结果同样缓存一个周期，
        避免每条聊天记录都重复请求机器人已退出的群。
        群号为空（协议端没给出节点来源群）时直接返回空 dict，由调用方走全群名册。"""
        if not group_id:
            return {}
        cached = self._member_cache_get(group_id)
        if cached is None:
            await self._get_group_member_name_map(group_id, quiet=True)
            cached = self._member_cache_get(group_id)
        if not cached:
            return {}
        return cached[3] if len(cached) > 3 else {}

    async def _forward_name_book(self) -> dict:
        """机器人所在全部群的「显示名 → QQ 号」名册（同名对应多人的名称不收录）。

        聊天记录里的发送者可能来自机器人所在的其它群，只按记录来源群反查覆盖太低，
        因此额外维护一份全群名册：合并各群「唯一匹配」的名称，同一名称在不同群指向
        不同 QQ 号时视为不可靠、直接丢弃。名册按 at_nickname_lookup_cache_ttl
        （不短于 5 分钟）缓存；首次建立需要拉取各群成员列表，群多时会慢一次，
        因此最多扫描 `_GROUP_MEMBER_CACHE_MAX` 个群。拉取失败或没有 QQ 协议端时
        返回空 dict，不影响转发。"""
        ttl = max(self._at_lookup_ttl(), self._GROUP_MEMBER_CACHE_TTL)
        if self._forward_book_at and time.time() - self._forward_book_at < ttl:
            return self._forward_book
        if self._forward_book_inflight is None:
            task = asyncio.ensure_future(self._build_forward_name_book())
            self._forward_book_inflight = task
            task.add_done_callback(lambda _t: setattr(MsgForward, "_forward_book_inflight", None))
        try:
            return await asyncio.shield(self._forward_book_inflight)
        except Exception as e:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 构建聊天记录头像名册失败，本轮不反查头像：{e}")
            return {}

    async def _build_forward_name_book(self) -> dict:
        """扫描机器人所在的群，建立聊天记录头像反查用的全群名册（见 `_forward_name_book`）。"""
        adapters = self._aiocqhttp_adapters()
        groups: list = []
        for platform in adapters[:1]:
            try:
                ret = await platform.bot.call_action(action="get_group_list")
            except Exception as e:
                logger.debug(f"ℹ️ 获取机器人群列表失败（聊天记录头像反查跳过）：{e}")
                continue
            if isinstance(ret, dict):
                for key in ("data", "groups", "list"):
                    if isinstance(ret.get(key), list):
                        ret = ret[key]
                        break
            if isinstance(ret, list):
                groups = ret
                break
        group_ids = []
        for group in groups[: self._GROUP_MEMBER_CACHE_MAX]:
            if not isinstance(group, dict):
                continue
            group_id = str(group.get("group_id") or "").strip()
            if group_id:
                group_ids.append(group_id)
        owners: dict[str, set[str]] = {}
        # 分批并发拉取（单批 5 个群），避免群多时串行等待过久、也避免一次打爆协议端
        for start in range(0, len(group_ids), 5):
            chunk = group_ids[start:start + 5]
            for name_map in await asyncio.gather(
                *(self._group_unique_name_map(gid) for gid in chunk)
            ):
                for name, uin in name_map.items():
                    owners.setdefault(name, set()).add(uin)
        scanned = len(group_ids)
        book = {name: next(iter(uins)) for name, uins in owners.items() if len(uins) == 1}
        self._forward_book = book
        self._forward_book_at = time.time()
        logger.info(
            f"ℹ️ [astrbot_plugin_msg_forward_cc] 聊天记录头像名册就绪：扫描 {scanned} 个群、{len(book)} 个昵称"
            f"（缓存 {int(max(self._at_lookup_ttl(), self._GROUP_MEMBER_CACHE_TTL))}s）"
        )
        return book

    async def _forward_node_name_map(self, group_id: str) -> dict:
        """聊天记录发送者「显示名 → QQ 号」映射：全群名册 + 记录来源群（来源群优先）。

        记录来源群内唯一匹配最可靠（同群名片不会挂到别人身上），其次才是全群名册；
        两者都查不到的发送者保持协议端返回的 QQ 号，头像可能仍是默认头像。"""
        own = await self._group_unique_name_map(group_id)
        book = await self._forward_name_book()
        if not own:
            return book
        merged = dict(book)
        merged.update(own)
        return merged

    async def _resolve_at_mentions(self, chain, target: str) -> list:
        """高级 @ 模式：把链中「无法解析的 @ 提及」按昵称反查为目标群真实成员。

        反查顺序（优先 qq 精确匹配，昵称仅作兜底）：
          1. 纯数字 qq / @全体 → 不动，直接透传（协议端可精确解析，无需反查）；
          2. 数字 qq 但目标群中不存在该成员 → 用 At.name 反查目标群成员，命中则替换 qq；
          3. 非数字目标（openid / uid 等）→ 同样按 name 反查替换为数字 qq；
          4. 反查不到 / 目标非 QQ 群 / 拉取失败 → 保留原 At 与 name，后续由
             _sanitize_at_chain_for_target 按目标平台决定透传或降级为文本 @昵称。

        昵称重名（多人同名）时不做替换：随机 @ 错人比降级为文本更糟，仅记录日志。"""
        if not chain:
            return chain
        parts = str(target).split(":")
        if len(parts) != 3 or parts[0].strip().lower() not in _QQ_TARGET_PLATFORMS or parts[1] != "GroupMessage":
            return chain
        group_id = parts[2]
        name_map, id_map = await self._get_group_member_name_map(group_id)
        if not name_map:
            return chain
        # 同名检测：同一昵称被两个及以上成员占用时，该昵称不参与反查
        # （用 id_map 反查：id_map 一个 user_id 对应一个人，计数准确）
        ambiguous = set()
        counts = {}
        for uid, display in id_map.items():
            counts[display] = counts.get(display, 0) + 1
        for nick in name_map:
            if counts.get(nick, 0) > 1:
                ambiguous.add(nick)
        cleaned = []
        for comp in chain:
            if not isinstance(comp, At):
                cleaned.append(comp)
                continue
            qq = str(getattr(comp, "qq", "") or "").strip()
            name = (getattr(comp, "name", "") or "").strip()
            if qq == "all":
                cleaned.append(comp)
                continue
            if qq.isdigit() and qq != "0" and qq in id_map:
                # qq 本身在目标群可精确解析：不改动
                cleaned.append(comp)
                continue
            if not name:
                cleaned.append(comp)
                continue
            if name in ambiguous:
                logger.warning(f"⚠️ 目标群 {group_id} 中存在多个昵称 {name!r}，@ 反查跳过（避免 @ 错人）")
                cleaned.append(comp)
                continue
            found = name_map.get(name)
            if found:
                cleaned.append(At(qq=found, name=name))
                logger.info(f"ℹ️ 已将昵称 {name!r} 反查为目标群成员 {found}（原目标 {qq or '空'}）")
            else:
                cleaned.append(comp)
        return cleaned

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
                fp = MsgForward._unwrap_patterns(self._conf_get("filter_patterns"))
        else:
            fm = self._conf_get("filter_mode", "off")
            fp = MsgForward._unwrap_patterns(self._conf_get("filter_patterns"))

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

    @staticmethod
    def _parse_filter_item(item: str):
        """解析一条过滤规则，返回 (type, value)。

        regex:正则表达式 → 正则匹配；其余 → 关键词（不区分大小写的包含匹配）。
        指令消息由内容类型「指令」控制，不再是过滤条目类型。"""
        s = item.strip()
        if s.startswith("regex:"):
            return "regex", s[6:].strip()
        return "keyword", s

    @staticmethod
    def _unwrap_patterns(patterns):
        """将全局 filter_patterns 统一转为字符串列表（兼容 text 和 template_list 格式）"""
        if not patterns:
            return []
        if isinstance(patterns, str):
            return [x.strip() for x in patterns.splitlines() if x.strip()]
        if isinstance(patterns, list):
            return [item.get("rule", "").strip() for item in patterns
                    if isinstance(item, dict) and item.get("rule", "").strip()]
        return []

    def _should_download_media(self, rule: dict) -> bool:
        """判断某条规则是否需要在发送前先把媒体下载到本地。

        规则显式设置为 true/false 时按规则值决定；inherit（或未设置）时继承全局配置。
        兼容旧版 bool 存储（True/False）。"""
        val = rule.get("download_media_before_send")
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            if val == "true":
                return True
            if val == "false":
                return False
            # "inherit" 或其他值 → 继承全局
        return bool(self._conf_get("download_media_before_send", False))

    # 配置分组：扁平 key → (分组名, 组内 key)。schema 改为 object 分组后配置变成
    # 嵌套结构，读写必须走分组路径；此处集中映射，避免散落的 config 访问各写一遍。
    _CONFIG_GROUPS: dict[str, tuple[str, str]] = {
        "default_hide_header": ("basic", "default_hide_header"),
        "header_template": ("basic", "header_template"),
        "default_content_types": ("basic", "default_content_types"),
        "forward_keep_time": ("forward", "forward_keep_time"),
        "forward_send_mode": ("forward", "forward_send_mode"),
        "forward_native_relay": ("forward", "forward_native_relay"),
        "forward_card_auto_rebuild": ("forward", "forward_card_auto_rebuild"),
        "forward_node_avatar": ("forward", "forward_node_avatar"),
        "forward_card_preview": ("forward", "forward_card_preview"),
        "forward_total_layers": ("forward", "forward_total_layers"),
        "forward_max_depth": ("forward", "forward_max_depth"),
        "filter_mode": ("filter", "filter_mode"),
        "filter_patterns": ("filter", "filter_patterns"),
        "sender_filter_mode": ("filter", "sender_filter_mode"),
        "sender_filter_list": ("filter", "sender_filter_list"),
        "queue_enabled": ("queue", "queue_enabled"),
        "default_queue_interval_seconds": ("queue", "default_queue_interval_seconds"),
        "default_cooldown_seconds": ("queue", "default_cooldown_seconds"),
        "queue_max_size": ("queue", "queue_max_size"),
        "queue_localize_media": ("queue", "queue_localize_media"),
        "queue_pacing_mode": ("queue", "queue_pacing_mode"),
        "queue_media_retention_hours": ("queue", "queue_media_retention_hours"),
        "download_media_before_send": ("enhance", "download_media_before_send"),
        "at_nickname_lookup": ("enhance", "at_nickname_lookup"),
        "at_nickname_lookup_cache_ttl": ("enhance", "at_nickname_lookup_cache_ttl"),
        "at_passthrough_extra_platforms": ("enhance", "at_passthrough_extra_platforms"),
        "platform_names": ("enhance", "platform_names"),
    }

    def _conf_get(self, key: str, default=None):
        """读取配置项（兼容分组结构与旧扁平结构）。

        schema 使用 object 分组后配置为嵌套 dict；旧配置或迁移未完成时仍是扁平键，
        两种情况都要能读到，避免升级后配置整体失效。

        另外兼容「分组被合并」的旧位置（media / at / platform → enhance）：
        `_migrate_config_groups` 已负责搬迁，这里兜底以防迁移被跳过或保存失败。"""
        group = self._CONFIG_GROUPS.get(key)
        if group:
            gname, gkey = group
            section = self.config.get(gname)
            if isinstance(section, dict) and gkey in section:
                return section[gkey]
            for legacy, keys in self._LEGACY_GROUP_MOVES.items():
                if key in keys:
                    old_section = self.config.get(legacy)
                    if isinstance(old_section, dict) and key in old_section:
                        return old_section[key]
        return self.config.get(key, default)

    def _conf_set(self, key: str, value) -> None:
        """写入配置项（分组结构写入对应分组；旧扁平结构退回顶层写入）。"""
        group = self._CONFIG_GROUPS.get(key)
        if group:
            gname, gkey = group
            section = self.config.get(gname)
            if not isinstance(section, dict):
                section = {}
                self.config[gname] = section
            section[gkey] = value
            return
        self.config[key] = value

    def _card_preview_mode(self) -> str:
        """聊天记录卡片预览模式（配置 forward_card_preview）。

        source=显示卡片原本传递的预览文本（保留「[QQ小程序]」等来源前缀，默认）；
        title=仅显示卡片标题；off=统一显示「[卡片消息]」；非法值回退 source。"""
        return _normalize_card_preview_mode(self._conf_get("forward_card_preview", "source"))

    def _forward_total_depth(self) -> int:
        """聊天记录最多保留几层（含最外层记录），配置 forward_max_depth，默认 3。

        配置值是**总层数**：1 = 只保留最外层，内层记录降级为文字占位；3 = 最外层 +
        两层嵌套，也是默认值（各协议端的实际层数处理见 `_FORWARD_LAYER_LIMIT` 的注释）。
        非法值回退默认值并钳制到 1~10。"""
        val = self._conf_get("forward_total_layers", _FORWARD_TOTAL_DEPTH)
        try:
            total = int(val)
        except (TypeError, ValueError):
            return _FORWARD_TOTAL_DEPTH
        return max(_FORWARD_TOTAL_DEPTH_MIN, min(total, _FORWARD_TOTAL_DEPTH_LIMIT))

    def _forward_max_depth(self) -> int:
        """转成内部展开函数使用的「还能再展开几层」= 总层数 - 1。

        内部函数把最外层记录算作第 1 层，因此再展开层数比总层数少 1。"""
        return self._forward_total_depth() - 1

    def _forward_avatar_enabled(self) -> bool:
        """转发聊天记录时是否按发送者昵称反查真实 QQ 号（用于显示真实头像）。

        配置 forward_node_avatar 默认开启；关闭后直接沿用协议端返回的发送者信息，
        不再为反查额外拉取群成员列表。"""
        val = self._conf_get("forward_node_avatar", True)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "off", "no")
        return bool(val)

    def _queue_interval_for(self, rule: dict) -> int:
        """解析某条规则生效的发送队列间隔（秒）。

        规则未设置（键不存在）时继承全局 default_queue_interval_seconds；
        显式设置为 0 时关闭队列（立即转发），语义与冷却字段一致。"""
        val = rule.get("queue_interval_seconds")
        if val is None:
            val = self._conf_get("default_queue_interval_seconds", 0)
        try:
            return int(val) if val else 0
        except (TypeError, ValueError):
            return 0

    def _cooldown_for(self, rule: dict) -> int:
        """解析某条规则生效的转发冷却时间（秒）。

        规则未设置（键不存在）时继承全局 default_cooldown_seconds；
        显式设置为 0 时关闭本规则冷却，语义与 queue_interval_seconds 一致。"""
        val = rule.get("cooldown_seconds")
        if val is None:
            val = self._conf_get("default_cooldown_seconds", 0)
        try:
            return max(int(val) if val else 0, 0)
        except (TypeError, ValueError):
            return 0

    def _cooldown_ignored(self, rule: dict) -> bool:
        """判断该规则的冷却是否因进入队列模式而被跳过（实际失效）。

        forward_message 中队列分支先于冷却检查 continue，冷却判断与写入都不再执行，
        后台 worker 也不读冷却表——此时只有队列间隔在限流。
        仅当总开关开启且规则实际处于队列模式（间隔 > 0）时成立；总开关关闭时
        队列间隔被强制置 0，冷却仍正常生效。"""
        return self._queue_interval_for(rule) > 0 and bool(self._conf_get("queue_enabled", True))

    def _queue_global_max(self) -> int:
        """全局发送队列总上限（所有规则合计积压条数），0=不限制。"""
        try:
            return max(int(self._conf_get("queue_max_size", 0) or 0), 0)
        except (TypeError, ValueError):
            return 0

    def _queue_localize_mode(self) -> str:
        """队列媒体本地化策略（配置 queue_localize_media）：auto / always / off。

        auto：原生转发条目入队前不本地化——worker 到点先让协议端搬记录，成功时那份
        重建链根本用不到；其余媒体只拷贝可能失效的（本地临时路径 / 远程 URL），已在
        插件缓存里或自带 base64 的跳过。always：全部本地化（旧行为，回退链最稳）。
        off：完全不本地化（最快）；队列延迟后源端临时文件被清理 / URL 过期时发送可能
        失败，失败后仍走「重新本地化 → 远程 URL → 占位文本」兜底。未知值回退 auto。"""
        mode = str(self._conf_get("queue_localize_media", "auto") or "").strip().lower()
        if mode in ("auto", "always", "off"):
            return mode
        if mode in ("false", "no", "0", "none", "never"):
            return "off"
        if mode in ("true", "yes", "1"):
            return "always"
        return "auto"

    def _queue_localize_label(self) -> str:
        """队列媒体本地化策略的中文展示（/mf queue status 用）。"""
        return {
            "auto": "自动（原生记录不预下载）",
            "always": "全部本地化",
            "off": "不本地化",
        }.get(self._queue_localize_mode(), "自动（原生记录不预下载）")

    def _queue_pacing_mode(self) -> str:
        """队列发送节奏模式（配置 queue_pacing_mode）：finish / start / per_message。

        finish：间隔从发送完成起算（发完再等满，慢记录会把后面整体推后）；
        start：间隔从开始发送起算，发送耗时不再累加，顺序不变（默认）；本地重建 /
               媒体本地化耗时超过间隔时，下一条在它发完后立刻补发；
        per_message：每条消息从自己的到达时刻起算自己的间隔，**到点就发、不等上一条是否
               发完**（同一规则可以有多条同时在发）；队列真正空闲（没有积压、没有在途
               发送、上一条的间隔也已过）时的第一条立即发。上一条发得慢时，后面到点的
               会先发出去，可能「后发先到」。
        兼容早期写法 legacy（=finish）；independent / split 是已移除的「记录与普通
        消息分车道」写法，统一折算成 per_message；未知值回退 start。"""
        mode = str(self._conf_get("queue_pacing_mode", "start") or "").strip().lower()
        if mode in ("finish", "start", "per_message"):
            return mode
        if mode == "legacy":
            return "finish"
        if mode in ("independent", "split"):
            return "per_message"
        return "start"

    def _queue_pacing_label(self) -> str:
        """队列发送节奏模式的中文展示（/mf queue status 用）。"""
        return {
            "finish": "排队逐条发，发完再等满间隔",
            "start": "排队逐条发，从开始发送算间隔",
            "per_message": "每条从到达算间隔，到点就发（不等上一条），空闲时首条立即发",
        }.get(self._queue_pacing_mode(), "排队逐条发，从开始发送算间隔")

    def _queue_due_at(self, bucket_key: str, q) -> float:
        """某队列桶队首条目的可发送时刻（单调时钟，0 表示立即可发）。

        per_message 只看条目自身的计划时刻（到达 + 间隔，队列空闲时的第一条记 0），
        不跟上一条是否发完 / 是否过了间隔挂钩；其余模式用桶级 _rule_next_send
        （上一条开始 / 完成时间 + 间隔），没有记录就是 0＝立即可发。"""
        if self._queue_pacing_mode() == "per_message":
            head_due = getattr(q, "head_due", None)
            return head_due() if callable(head_due) else 0.0
        return self._rule_next_send.get(bucket_key, 0.0)

    def _queue_next_send_at(self, bucket_key: str, send_started: float, interval: float) -> float:
        """某队列桶下一次可发送时刻（按当前节奏模式计算）。

        finish 按「发送完成 + 间隔」；start 按「开始发送 + 间隔」，本地重建 / 发送
        耗时超过间隔时结束后立即补发；per_message 的条目最早可发时刻由条目自带的
        due_at 决定（见 _queue_due_at），这里算出的桶级时刻作为相邻两条的下限。"""
        if self._queue_pacing_mode() == "finish":
            try:
                gap = max(float(interval or 0), 0.0)
            except (TypeError, ValueError):
                gap = 0.0
            return time.monotonic() + gap
        return _next_send_at(send_started, interval, time.monotonic())

    def _rule_queue_max_size(self, rule: dict) -> int:
        """解析某条规则生效的队列长度上限（条）。

        规则未设置 queue_max_size（键不存在）或为 0 时，该规则没有独立上限，
        仅受全局 queue_max_size 总上限约束；> 0 时该规则最多积压该条数，
        达到后新消息被丢弃（记录错误日志）。语义与 cooldown_seconds 一致。"""
        val = rule.get("queue_max_size")
        try:
            return max(int(val) if val else 0, 0)
        except (TypeError, ValueError):
            return 0

    def _queue_total_size(self) -> int:
        """统计全部规则队列的积压条数总和（各规则桶 qsize 之和）。"""
        return sum(q.qsize() for q in self._rule_queues.values())

    def _rule_queue(self, rule_key: str) -> asyncio.Queue:
        """取某规则的 FIFO 队列，不存在时懒创建（每条规则一个桶，桶内串行保序）。"""
        q = self._rule_queues.get(rule_key)
        if q is None:
            q = _PacedQueue()
            self._rule_queues[rule_key] = q
        return q

    def _queued_count_for_rule(self, rule_key: str) -> int:
        """统计队列中属于某条规则的积压条数（按入队时记录的 rule_key 归集）。

        计数在入队时 +1、worker 取走条目时 -1，不依赖 asyncio.Queue 的内部实现
        （Queue.queue 自 Python 3.11 起废弃、3.13 已移除）。
        同一规则的多目标转发会产生多条队列条目，全部计入该规则。"""
        if not rule_key:
            return 0
        return self._queue_rule_counts.get(rule_key, 0)

    def _dec_queue_count(self, rule_key: str):
        """worker 取走（或清空）一条队列条目后递减该规则的积压计数。"""
        if not rule_key:
            return
        n = self._queue_rule_counts.get(rule_key, 0)
        if n <= 1:
            self._queue_rule_counts.pop(rule_key, None)
        else:
            self._queue_rule_counts[rule_key] = n - 1

    def _rule_queue_max_size_for_key(self, rule_key: str) -> int:
        """按 rule_key 查找对应规则并返回其队列长度上限（0=无独立上限）。

        规则已删除/找不到时返回 0，不再对新消息施加该规则的上限，
        避免残留 key 导致消息被误丢弃。"""
        if not rule_key:
            return 0
        for r in self.config.get("rules", []):
            if isinstance(r, dict) and self._rule_key(r) == rule_key:
                return self._rule_queue_max_size(r)
        return 0

    def _queue_rule_table_lines(self) -> list:
        """生成「各规则队列」状态行：间隔 / 长度上限 / 当前积压。

        仅列出启用了队列间隔或设置了独立长度上限的规则；都没有时返回占位提示。"""
        lines = []
        rules = self.config.get("rules", [])
        has_rule = False
        for idx, r in enumerate(rules, start=1):
            qi = self._queue_interval_for(r)
            qmax = self._rule_queue_max_size(r)
            if qi <= 0 and qmax <= 0:
                continue
            has_rule = True
            qi_txt = f"⏳{qi}s" if qi > 0 else "⏳关闭"
            qmax_txt = f"📮≤{qmax}条" if qmax > 0 else "📮不限"
            cnt = self._queued_count_for_rule(self._rule_key(r))
            lines.append(f"  #{idx} | {self._rule_name(r)} | {qi_txt} {qmax_txt} | 积压 {cnt} 条")
        if not has_rule:
            lines.append("  （无规则启用队列或设置独立长度上限，全部立即转发）")
        return lines

    def _enqueue_send(self, target: str, result: MessageEventResult, interval: int,
                      sanitized_chain, header_text: str, has_media: bool,
                      use_proxy: bool, proxy_url, rule_key: str = "", rule_label: str = "",
                      native_forward: dict | None = None,
                      card_rebuilt_chain: list | None = None,
                      arrived_at: float | None = None):
        """把一次转发任务加入发送队列，交由后台 worker 按间隔依次发送。

        同时保存兜底所需的信息，供发送失败时在 worker 内本地化媒体后重试。
        入队前依次检查两级上限，任一达到即拒绝入队并记录错误：
          1. 全局 queue_max_size —— 所有规则合计的队列总上限；
          2. 规则级 queue_max_size —— 本规则在队列中的独立积压上限（按 rule_key 归集）。
        per_message 节奏模式下每条消息的「计划发送时刻」是「到达时刻 + 间隔」；
        队列真正空闲（没有积压、没有在途发送、上一条的间隔也已过）时的第一条标记为
        立即可发，不额外等一个间隔。arrived_at 缺省时退回入队时刻。
        入队后同步持久化到磁盘（queue.json），重启/重载后由 initialize 恢复。"""
        global_max = self._queue_global_max()
        if global_max > 0 and self._queue_total_size() >= global_max:
            logger.error(
                f"❌ 发送队列已满（总上限 {global_max} 条），本条消息被丢弃 → {target}。"
                f"请调大 queue_max_size 或降低发送频率。"
            )
            return
        rule_max = self._rule_queue_max_size_for_key(rule_key)
        if rule_max > 0:
            used = self._queued_count_for_rule(rule_key)
            if used >= rule_max:
                label = f"（{rule_label}）" if rule_label else ""
                logger.error(
                    f"❌ 规则队列已满{label}（上限 {rule_max} 条，已积压 {used} 条），"
                    f"本条消息被丢弃 → {target}。请调大该规则的 queue_max_size 或降低发送频率。"
                )
                return
        # per_message：每条消息各算一个「到达 + 间隔」的计划发送时刻；队列真正空闲
        # （没有积压、没有在途发送、上一条的间隔也已过）时第一条不等间隔，直接发
        due_at = 0.0
        if self._queue_pacing_mode() == "per_message":
            anchor = arrived_at if arrived_at is not None else time.monotonic()
            q = self._rule_queues.get(rule_key)
            idle = (
                (q is None or q.empty())
                and not self._has_live_queue_task(rule_key)
                and self._rule_next_send.get(rule_key, 0.0) <= time.monotonic()
            )
            due_at = 0.0 if idle else anchor + max(0, interval)
        uid = secrets.token_hex(8)
        item = {
            "uid": uid,
            "target": target,
            "result": result,
            "interval": max(0, interval),
            # 本条的计划发送时刻（仅 per_message 使用，0=立即可发）
            "due_at": due_at,
            "sanitized_chain": sanitized_chain,
            "header_text": header_text,
            "has_media": has_media,
            "use_proxy": use_proxy,
            "proxy_url": proxy_url,
            "rule_key": rule_key,
            # 原生转发快路径所需的信息（协议端实例 ID + 源消息 ID）；
            # 为空表示该条不走快路径，直接按重建链发送
            "native_forward": native_forward or {},
            # 记录含卡片时备好的「卡片已还原」链（worker 回退重建时换用）
            "card_rebuilt_chain": card_rebuilt_chain,
        }
        # 按规则分桶入队（不同规则的桶互不阻塞，各自按自己的间隔调度）
        self._rule_queue(rule_key).put_nowait(item)
        # 唤醒 worker：可能有规则桶已到可发送时刻（或初始立即可发）
        self._queue_wake.set()
        if rule_key:
            self._queue_rule_counts[rule_key] = self._queue_rule_counts.get(rule_key, 0) + 1
        # 持久化：入队即写盘（序列化链组件），发送成功后由 worker 按 uid 移除
        try:
            persisted = self._load_persisted_queue()
            persisted.append({
                "uid": uid,
                "target": target,
                "interval": max(0, interval),
                "chain": _serialize_chain(sanitized_chain),
                "header_text": header_text,
                "has_media": has_media,
                "use_proxy": use_proxy,
                "proxy_url": proxy_url,
                "rule_key": rule_key,
                "native_forward": native_forward or {},
                "card_rebuilt_chain": _serialize_chain(card_rebuilt_chain)
                if card_rebuilt_chain
                else [],
            })
            self._save_persisted_queue(persisted)
        except Exception as e:
            logger.warning(f"⚠️ 队列持久化失败（不影响本次入队）：{e}")

    def _load_persisted_queue(self) -> list:
        """读取磁盘上未发送完的队列条目（queue.json）。"""
        try:
            if self.queue_file.exists():
                data = load_json(self.queue_file)
                if isinstance(data, list):
                    return data
                if isinstance(data, dict) and isinstance(data.get("items"), list):
                    return data["items"]
            return []
        except Exception as e:
            logger.warning(f"⚠️ 读取持久化队列失败：{e}")
            return []

    def _save_persisted_queue(self, items: list):
        """把未发送完的队列条目写回磁盘（queue.json）。"""
        try:
            save_json(self.queue_file, {"items": items})
        except Exception as e:
            logger.warning(f"⚠️ 写入持久化队列失败：{e}")

    def _remove_persisted_item(self, uid: str):
        """发送成功后从磁盘队列移除对应条目（按 uid）。"""
        if not uid:
            return
        try:
            items = self._load_persisted_queue()
            before = len(items)
            items = [it for it in items if it.get("uid") != uid]
            if len(items) != before:
                self._save_persisted_queue(items)
        except Exception as e:
            logger.warning(f"⚠️ 更新持久化队列失败：{e}")

    def _restore_persisted_queue(self):
        """重启/重载后把磁盘上未发送完的队列条目重新入队。

        媒体组件保持序列化时的 URL/路径；若本地化媒体已随清理被删除，
        仍按原样入队，由 worker 发送失败时走媒体兜底降级。
        无法还原的条目（旧版本未序列化合并转发导致 chain 为空）从磁盘清除，
        避免永久残留在 queue.json 里。"""
        items = self._load_persisted_queue()
        if not items:
            return
        restored = 0
        dropped = 0
        kept = []
        card_preview_mode = self._card_preview_mode()
        for it in items:
            try:
                chain = _deserialize_chain(
                    it.get("chain", []), card_preview_mode=card_preview_mode
                )
                if not chain:
                    dropped += 1
                    continue
                kept.append(it)
                header_text = it.get("header_text", "") or ""
                # sanitized_chain 不含来源头；result 才前置来源头（与入队时一致）
                result_chain = ([Plain(text=header_text)] + chain) if header_text else chain
                result = MessageEventResult(chain=result_chain)
                rk = it.get("rule_key", "") or ""
                self._rule_queue(rk).put_nowait({
                    "uid": it.get("uid", ""),
                    "target": it.get("target", ""),
                    "result": result,
                    "interval": int(it.get("interval", 0) or 0),
                    # 重启后单调时钟已重置，先按「立即可发」恢复（due_at=0）
                    "due_at": 0.0,
                    "sanitized_chain": chain,
                    "header_text": header_text,
                    "has_media": bool(it.get("has_media", False)),
                    "use_proxy": bool(it.get("use_proxy", False)),
                    "proxy_url": it.get("proxy_url", None),
                    "rule_key": rk,
                    "native_forward": it.get("native_forward") or {},
                    "card_rebuilt_chain": _deserialize_chain(
                        it.get("card_rebuilt_chain") or [],
                        card_preview_mode=card_preview_mode,
                    )
                    or None,
                })
                if rk:
                    self._queue_rule_counts[rk] = self._queue_rule_counts.get(rk, 0) + 1
                restored += 1
            except Exception as e:
                dropped += 1
                logger.warning(f"⚠️ 恢复队列条目失败：{e}")
        if dropped:
            self._save_persisted_queue(kept)
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 已清理 {dropped} 条无法恢复的队列条目（内容为空或已损坏）")
        if restored:
            logger.info(f"✅ 已从磁盘恢复 {restored} 条未发送完的队列消息")

    async def _queue_worker(self):
        """后台发送队列消费者：按规则（rule_key）分桶，各桶独立调度。

        每条规则一个 FIFO 桶，各自维护「下一次可发送时刻」（_rule_next_send），
        到点才发送该桶的下一条——不同规则的间隔互不拖累：60s 的规则不会因
        300s 的规则刚发过一条而被迫多等（旧版单一全局队列 + 统一 sleep 的
        头阻塞问题，见 __init__ 中 _rule_queues 注释）。桶内串行保序，
        不同规则之间并行发送、互不阻塞。

        per_message 节奏模式按条目自带的「到达 + 间隔」计划时刻调度，到点就派发，
        **不等上一条是否发完**（同一个桶允许多条同时在发，因此上一条慢时后面可能先到）；
        队列真正空闲时的第一条记 due_at=0，立即发。

        单条消息发送失败（含异常）只记录日志、不影响后续消息；整体用外层兜底，
        确保 worker 永不因单条消息或意外异常而退出，避免队列永久卡住。"""
        while True:
            try:
                # 暂停时阻塞等待，直到 resume 唤醒；不消费队列中的消息
                while self._queue_paused:
                    await asyncio.sleep(0.5)
                now = time.monotonic()
                # 逐规则桶派发：到点才取一条。finish / start 桶内串行（有一条在途就等它），
                # per_message 不等上一条——到点就发，同一个桶允许多条同时在发。
                per_message = self._queue_pacing_mode() == "per_message"
                dispatched = False
                next_at: float | None = None
                for bucket_key, q in list(self._rule_queues.items()):
                    if q.empty():
                        continue
                    if not per_message and self._has_live_queue_task(bucket_key):
                        # 这个桶还有一条在发：等它结束（结束时 set 唤醒）再取下一跳
                        continue
                    due = self._queue_due_at(bucket_key, q)
                    if due > now:
                        next_at = due if next_at is None else min(next_at, due)
                        continue
                    item = q.get_nowait()
                    self._dec_queue_count(item.get("rule_key", ""))
                    task = asyncio.create_task(
                        self._send_queue_item(bucket_key, item, now)
                    )
                    self._queue_tasks.setdefault(bucket_key, set()).add(task)
                    task.add_done_callback(
                        lambda t, k=bucket_key: self._forget_queue_task(k, t)
                    )
                    dispatched = True
                if dispatched:
                    # 让出事件循环，继续处理其他到点的规则桶
                    await asyncio.sleep(0)
                    continue
                # 没有立即能发的：睡到最近到期时刻，或等唤醒（新入队 / 桶内发送完成）
                self._queue_wake.clear()
                if next_at is None:
                    await self._queue_wake.wait()
                else:
                    wait = max(0.0, next_at - time.monotonic())
                    try:
                        await asyncio.wait_for(self._queue_wake.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                # 插件终止（terminate 调用 task.cancel()）时正常退出，其余情况不让 worker 挂掉
                raise
            except Exception as e:
                logger.error(f"❌ 队列 worker 异常，已恢复继续运行: {e!r}")
                await asyncio.sleep(1)

    def _has_live_queue_task(self, bucket_key: str) -> bool:
        """该桶是否还有未结束的发送任务（已结束但回调尚未清理的不算）。"""
        return any(not t.done() for t in self._queue_tasks.get(bucket_key, ()))

    def _forget_queue_task(self, bucket_key: str, task: asyncio.Task) -> None:
        """发送任务结束时从桶的在途集合移除；集合空了就把桶键一起删掉。"""
        tasks = self._queue_tasks.get(bucket_key)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            self._queue_tasks.pop(bucket_key, None)

    async def _send_queue_item(self, bucket_key: str, item: dict, send_started: float) -> None:
        """发送某个规则桶里的单条消息，结束后更新该桶的下一次可发送时刻。

        失败只记录日志（与旧 worker 一致，单条失败不影响后续消息）；结束时唤醒
        worker，让它立刻取该桶的下一条（或重算最近的到期时刻）。
        per_message 模式下时刻记在条目自身的 due_at 上、且不等上一条发完，桶级时刻
        不参与调度（同一个桶可以有多条同时在发）。"""
        try:
            await self._send_queued_item(item)
        except Exception as e:
            logger.error(f"❌ 队列发送异常: {e}")
        finally:
            # 三种模式都记一份「上一条开始发送 + 间隔」：finish / start 用它调度，
            # per_message 只用它判断「队列是否真正空闲」（不参与各自 due_at 的调度）
            self._rule_next_send[bucket_key] = self._queue_next_send_at(
                bucket_key, send_started, item.get("interval", 0)
            )
            self._queue_wake.set()

    async def _card_rebuilt_chain_for_queue(
        self, event, sanitized_chain, target: str, at_lookup: bool,
        at_passthrough: set, header_text: str,
    ) -> list | None:
        """为队列条目备一份「卡片已还原」的链（卡片不可还原或没有卡片时返回 None）。

        队列 worker 到点后先试原生转发；若因记录含「可还原的卡片」而回退，就用这份链
        重建。只有卡片确实能取回内容时才构建（`_record_card_state` 为 restorable）——
        取不回的卡片重建也还原不了，那时会保留原生转发或原样发 XML 卡片。

        只有确认需要时才展开——避免给每条队列消息都白做一次完整重建。"""
        bot = _onebot_bot_of(event)
        message_id = _native_forward_message_id(event)
        if bot is None or not message_id:
            return None
        try:
            if await self._record_card_state(bot, message_id) != "restorable":
                return None
        except Exception:
            return None
        expanded = await _expand_forward_components(
            event,
            sanitized_chain,
            keep_time=bool(self._conf_get("forward_keep_time", True)),
            card_preview_mode=self._card_preview_mode(),
            avatar_resolver=(
                self._forward_node_name_map if self._forward_avatar_enabled() else None
            ),
            depth=self._forward_max_depth(),
            rebuild_card=self._forward_card_auto_rebuild(),
        )
        chain = expanded
        if at_lookup:
            chain = _sanitize_at_chain_for_target(chain, target, at_passthrough)
            chain = await self._resolve_at_mentions(chain, target)
        else:
            chain = _textify_at_chain(chain)
        chain = self._degrade_forward_for_target(chain, target)
        return [Plain(text=header_text)] + chain if header_text else chain

    async def _send_queued_native(self, item: dict) -> bool:
        """队列条目优先尝试协议端原生转发；成功（含来源头）返回 True。

        与即时路径一样：来源头必须先发出去，否则退回重建链，避免来源信息丢失。
        队列延迟期间记录可能已被撤回、message_id 可能已失效，故失败只记 debug。"""
        info = item.get("native_forward") or {}
        if not info:
            return False
        if not self._native_forward_enabled():
            return False
        platform_id = str(info.get("platform_id", "") or "")
        message_id = str(info.get("message_id", "") or "")
        target = item["target"]
        if not platform_id or not message_id:
            return False
        # 目标必须仍在同一协议端实例上（规则可能在排队期间被改到别的实例）
        if str(target).split(":", 1)[0].strip() != platform_id:
            return False
        bot = self._bot_of_platform(platform_id)
        if bot is None:
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 队列原生转发跳过：取不到协议端 {platform_id}"
            )
            return False
        header_text = item.get("header_text", "") or ""
        if header_text:
            try:
                await self.context.send_message(
                    target, MessageEventResult(chain=[Plain(text=header_text)])
                )
            except Exception as e:
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 队列来源头发送失败，"
                    f"改由重建链路一并发送：{e}"
                )
                return False
        if await self._forward_by_message_id(bot, message_id, target):
            return True
        if self._native_card_blocked:
            # 记录里含卡片：重建时必须连带把卡片还原成真正的嵌套记录，否则发出去
            # 仍是 `[XML消息]`。入队时若已备好「卡片已还原」的链就换用它。
            card_chain = item.get("card_rebuilt_chain")
            if card_chain:
                item["result"] = MessageEventResult(chain=card_chain)
                item["sanitized_chain"] = card_chain
        return False

    async def _send_queued_item(self, item: dict):
        """发送队列中的单条消息，失败时先尝试重新本地化媒体再重试。

        第一层降级：用 AstrBot 核心 downloader（convert_to_file_path）重新本地化所有
        媒体组件，覆盖因队列延迟导致源端临时文件路径/短效 URL 过期的问题；
        超时保护（45s）防止 downloader 挂死阻塞队列；
        第二层降级：对远程 URL 媒体用裸 aiohttp 下载（_prepare_chain_fallback）兜底。
        任一成功路径都会从磁盘持久化队列移除该条（uid）。
        发送前会为链中 Video/File 媒体注册 AstrBot 文件服务 token（每次发送实时注册，
        避免单次 token 与 300s 过期问题），使跨容器目标端（NapCat）能通过 URL 下载。"""
        target = item["target"]
        result = item["result"]
        uid = item.get("uid", "")
        # 原生转发快路径（配置 forward_native_relay）：入队时若记下了协议端实例与源
        # 消息 ID，就先让协议端搬这条记录。记录可能已被撤回或 message_id 已失效，
        # 失败按预期处理——直接落到下面的重建链，不额外告警。
        if await self._send_queued_native(item):
            self._remove_persisted_item(uid)
            return
        try:
            # 发送前：为 Video/File 注册文件服务 URL（Image/Record 由 aiocqhttp 转 base64）
            outgoing = await _prepare_chain_for_media_urls(result.chain)
            await self.context.send_message(target, MessageEventResult(chain=outgoing))
            self._remove_persisted_item(uid)
        except ValueError as e:
            logger.error(f"❌ 不合法的 session 字符串，转发失败: {e}")
        except Exception as e:
            # 协议端调用超时（NapCat sendMsg 等）属瞬时故障：短延迟后重发原链
            # （媒体 URL 已实时注册、token 尚在有效期内），避免立刻重下载媒体加重超时
            if _is_send_timeout(e):
                first_err = e
                sent_ok, e = await _send_with_timeout_retry(
                    lambda: self.context.send_message(target, MessageEventResult(chain=outgoing))
                )
                if sent_ok:
                    self._remove_persisted_item(uid)
                    logger.warning(f"⚠️ 队列转发超时（{first_err}），延迟后重试成功")
                    return
            # 第一层降级：AstrBot 核心重新本地化所有媒体（覆盖本地临时路径过期）
            try:
                prepared = await asyncio.wait_for(
                    _prepare_chain_for_forward(item["sanitized_chain"]),
                    timeout=45,
                )
                fb_chain = prepared if not item["header_text"] else \
                    [Plain(text=item["header_text"])] + prepared
                # 重试前同样注册文件服务 URL
                fb_chain = await _prepare_chain_for_media_urls(fb_chain)
                await self.context.send_message(target, MessageEventResult(chain=fb_chain))
                self._remove_persisted_item(uid)
                logger.warning(f"⚠️ 队列转发首次失败（{e}），已重新本地化媒体后重试成功")
            except asyncio.TimeoutError:
                logger.warning("⚠️ 队列转发：媒体本地化超时（45s），进入远程 URL 兜底")
                # 第二层降级：远程 URL 媒体
                if item.get("has_media"):
                    try:
                        localized = await _prepare_chain_fallback(
                            item["sanitized_chain"],
                            use_proxy=item["use_proxy"],
                            proxy_url=item["proxy_url"],
                        )
                        fb_chain = localized if not item["header_text"] else \
                            [Plain(text=item["header_text"])] + localized
                        fb_chain = await _prepare_chain_for_media_urls(fb_chain)
                        await self.context.send_message(target, MessageEventResult(chain=fb_chain))
                        self._remove_persisted_item(uid)
                        logger.warning("⚠️ 队列转发二次降级，已通过远程 URL 本地化后重试成功")
                    except Exception as e3:
                        logger.error(f"❌ 队列转发失败（本地化重试后仍失败）: {e3}")
                else:
                    logger.error("❌ 队列转发失败: 媒体本地化超时且无媒体可兜底")
            except Exception as e2:
                # 第二层降级：原始兜底，仅处理远程 URL 媒体
                if item.get("has_media"):
                    try:
                        localized = await _prepare_chain_fallback(
                            item["sanitized_chain"],
                            use_proxy=item["use_proxy"],
                            proxy_url=item["proxy_url"],
                        )
                        fb_chain = localized if not item["header_text"] else \
                            [Plain(text=item["header_text"])] + localized
                        fb_chain = await _prepare_chain_for_media_urls(fb_chain)
                        await self.context.send_message(target, MessageEventResult(chain=fb_chain))
                        self._remove_persisted_item(uid)
                        logger.warning("⚠️ 队列转发二次降级，已通过远程 URL 本地化后重试成功")
                    except Exception as e3:
                        logger.error(f"❌ 队列转发失败（本地化重试后仍失败）: {e3}")
                else:
                    logger.error(f"❌ 队列转发失败: {e2}")

    def _cleanup_old_media(self):
        """清理超过保留时间的媒体缓存文件。"""
        retention_hours = int(self._conf_get("queue_media_retention_hours", 0) or 0)
        if retention_hours <= 0:
            retention_hours = 24
        tmp_dir = _get_media_cache_dir()
        if not tmp_dir.exists():
            return
        cutoff = time.time() - retention_hours * 3600
        deleted = 0
        for f in tmp_dir.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                try:
                    f.unlink()
                    deleted += 1
                except OSError:
                    pass
        if deleted:
            logger.info(f"🧹 已清理 {deleted} 个过期队列媒体缓存文件")

    async def _periodic_cleanup(self):
        """每小时清理一次过期媒体缓存。"""
        while True:
            try:
                await asyncio.sleep(3600)
                self._cleanup_old_media()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def forward_message(self, event: AstrMessageEvent):
        """主转发逻辑（同一来源会话串行处理，保证转发顺序）。"""
        # per_message 节奏模式按「事件到达时刻」给每条消息记独立的计划发送时刻，
        # 必须在取顺序锁之前采样——排队等锁、展开记录的时间都算在这条消息自己的间隔里
        arrived_at = time.monotonic()
        try:
            source_umo = str(event.unified_msg_origin)
            # 带上 1-based 规则编号（与 /mf list 显示的编号一致），供队列上限日志提示等使用
            rules = [(rid, r) for rid, r in enumerate(self.config.get("rules", []), start=1)
                     if source_umo in MsgForward._umo_list(r, "source_umo")]
            if not rules:
                return
            # 指令识别（唤醒词可配置）：指令消息整条归入内容类型「指令」，
            # 命中的规则全都没勾选「指令」时就到此为止，不必再做合并转发展开等重活
            command_name = self._command_name(event)
            is_command = command_name is not None
            if is_command and all("command" not in _content_types_for(r, self.config) for _, r in rules):
                logger.debug(
                    f"[astrbot_plugin_msg_forward_cc] 指令消息 /{command_name} 未勾选内容类型「指令」，不转发"
                )
                return
            # 用户黑白名单：命中规则的名单全都不放行时到此为止，不必再做合并转发展开等重活
            if all(not self._should_forward_by_sender(event, r) for _, r in rules):
                return
            # 顺序保证：AstrBot 为每条消息事件单独创建 task 并发处理
            # （event_bus.dispatch → create_task(scheduler.execute(event))），而聊天记录
            # 要点开拉取、媒体要先本地化，比纯文字慢得多——不串行化时后到的消息会先入队 /
            # 先发送，目标端看到的先后顺序就反了（队列间隔越长越明显）。这里按来源会话
            # 串行：同一会话的消息严格按到达顺序入队 / 发送，不同来源互不阻塞。以上检查
            # 都是同步配置判断，先到的任务一定先拿到锁。
            lock_key = source_umo
            order_lock = self._forward_order_lock(lock_key)
            try:
                async with order_lock:
                    await self._forward_event(
                        event, source_umo, rules, command_name, is_command,
                        arrived_at=arrived_at,
                    )
            finally:
                self._release_forward_order_lock(lock_key)
        except Exception as e:
            logger.error(f"❌ 转发逻辑异常: {e}")

    def _forward_order_lock(self, source_umo: str) -> asyncio.Lock:
        """取本来源会话的转发顺序锁，并把使用计数 +1（由 `forward_message` 释放）。

        计数在取锁时同步 +1、释放时 -1，归零说明既没有持有者也没有等待者，此时回收
        锁对象，避免长期运行下按来源无限增长。归零后下一个事件会新建一把锁，顺序保证
        不受影响——此时不存在需要与它排队的在途事件。"""
        locks = getattr(self, "_forward_order_locks", None)
        if locks is None:
            locks = self._forward_order_locks = {}
            self._forward_order_lock_refs = {}
        lock = locks.get(source_umo)
        if lock is None:
            lock = asyncio.Lock()
            locks[source_umo] = lock
        refs = self._forward_order_lock_refs
        refs[source_umo] = refs.get(source_umo, 0) + 1
        return lock

    def _release_forward_order_lock(self, source_umo: str) -> None:
        """释放顺序锁的使用计数，归零时回收锁对象（见 `_forward_order_lock`）。"""
        refs = getattr(self, "_forward_order_lock_refs", None)
        if not refs:
            return
        left = refs.get(source_umo, 1) - 1
        if left > 0:
            refs[source_umo] = left
            return
        refs.pop(source_umo, None)
        self._forward_order_locks.pop(source_umo, None)

    async def _forward_event(self, event: AstrMessageEvent, source_umo: str,
                             rules: list[tuple[int, dict]], command_name: str | None,
                             is_command: bool, arrived_at: float | None = None) -> None:
        """处理一条事件命中的所有规则（调用方已按来源会话串行化）。

        arrived_at 是事件到达时的单调时钟，供队列的 per_message 节奏模式给每条
        消息记独立的计划发送时刻（None 时在入队处退回入队时刻）。"""
        try:
            raw_chain = event.get_messages()
            # 清洗无效的 @ 提及（空目标），保留 qq 原样透传，昵称仅作兜底
            sanitized_chain = _sanitize_chain_for_forward(raw_chain)
            # 清洗 File 组件的本地路径：NapCat 读不到源端本地路径，仅保留 URL 走下载
            sanitized_chain = _sanitize_file_chain_for_forward(sanitized_chain)
            # 为无 URL 的 File 组件尝试从原始 OneBot 消息获取下载 URL（get_group_file_url）
            sanitized_chain = await self._resolve_file_urls(event, sanitized_chain)
            # 合并转发（聊天记录）：源会话的 forward resId 在目标端无效。默认先把内容
            # 拉取重建为 Nodes 交给目标端重新上传；但整条消息就是一条记录、且目标与源在
            # 同一个协议端实例时，优先让协议端自己搬（见 `_send_native_forward`）——
            # 那条路径不需要重建，故展开结果按需计算，命中快路径时一次拉取都不做。
            keep_forward_time = bool(self._conf_get("forward_keep_time", True))
            # 卡片预览：来源 + 标题（默认）/ 仅标题 / 不显示，见 forward_card_preview
            card_preview_mode = self._card_preview_mode()
            # 聊天记录发送者头像：按昵称反查真实 QQ 号（配置关闭时不反查，沿用协议端返回值）
            avatar_resolver = (
                self._forward_node_name_map if self._forward_avatar_enabled() else None
            )
            expanded_cache: dict = {}

            async def _expanded_chain() -> list:
                """本次事件的合并转发展开结果（只展开一次，多个规则/目标复用）。

                卡片是否还原由配置 `forward_card_auto_rebuild` 统一决定，与
                「含卡片时是否改走重建」是同一个开关：开着就还原、关掉就原样转发。
                不在这里做任何强制覆盖——用户关掉开关时，插件不应自作主张。"""
                if "chain" not in expanded_cache:
                    expanded_cache["chain"] = await _expand_forward_components(
                        event,
                        sanitized_chain,
                        keep_time=keep_forward_time,
                        card_preview_mode=card_preview_mode,
                        avatar_resolver=avatar_resolver,
                        depth=self._forward_max_depth(),
                        rebuild_card=self._forward_card_auto_rebuild(),
                    )
                return expanded_cache["chain"]
            # At 可透传的目标平台集合（内置 QQ 系 + 配置追加）
            at_passthrough = _at_passthrough_platforms(
                self._conf_get("at_passthrough_extra_platforms", [])
            )
            now = time.time()

            for rid, rule in rules:
                targets = MsgForward._umo_list(rule, "target_umo")
                if not targets:
                    continue
                # 规则启用开关：关闭的规则直接跳过（默认启用，兼容旧版规则）
                if not rule.get("enabled", True):
                    continue
                # 队列归集用的稳定规则标识（不依赖编号，规则增删/排序后仍有效）
                rule_key = self._rule_key(rule)
                # 逐规则过滤检查（关键词 / 正则）
                if not self._should_forward(event, rule):
                    continue
                # 用户黑白名单检查（按发送者过滤，全局与规则级两级）
                if not self._should_forward_by_sender(event, rule):
                    continue

                # 内容类型筛选：仅保留规则选中的类型（默认全选，但「指令」默认不勾）。
                # 链里没有合并转发时可以就地判定（不触发任何拉取）；有合并转发时必须等
                # 展开之后再筛——原始链里的一条 Forward 归入「其他」，展开失败后会变成
                # 「文字」占位，两者命中不同的类型，提前按原始链判定会改变语义。
                allowed = _content_types_for(rule, self.config)
                has_forward = any(isinstance(c, Forward) for c in sanitized_chain)
                if not has_forward and not _filter_chain_by_types(
                    sanitized_chain, allowed, is_command
                ):
                    # 消息不含任何选中类型，跳过该规则（不转发、不占冷却）
                    continue

                # 冷却检查
                cooldown_sec = self._cooldown_for(rule)

                # 发送队列间隔：> 0 时消息进入队列，由后台 worker 每隔该秒数发送一条
                queue_interval = self._queue_interval_for(rule)
                if queue_interval > 0 and not self._conf_get("queue_enabled", True):
                    queue_interval = 0
                # 队列模式下冷却检查与写入都会被跳过（队列分支先于冷却检查 continue），冷却实际失效；
                # 同时配置两者容易误判，按 rule_key 只告警一次
                if queue_interval > 0 and cooldown_sec > 0 and rule_key not in self._cooldown_warned:
                    self._cooldown_warned.add(rule_key)
                    logger.warning(
                        f"⚠️ 规则 #{rid}（{self._rule_name(rule)}）同时设置了冷却 ❄{cooldown_sec}s 与队列间隔 "
                        f"⏳{queue_interval}s：队列模式下冷却检查被跳过，实际只有队列间隔在限流。"
                        f"如需冷却生效请关闭该规则的队列间隔（/mf queue set {rid} 0）"
                    )

                # 主消息链：默认透传（正常网络，媒体交给目标端自行处理）；
                # 开启 download_media_before_send 时，发送前先本地化。
                # 合并转发的展开结果按需计算：命中原生转发快路径时一次都不展开。
                chain_cache: dict = {}

                async def _filtered_chain(allowed_types: set = allowed) -> list:
                    """本规则的转发内容（展开 → 按内容类型筛选），只算一次。

                    顺序与改造前一致：先展开合并转发、再按本规则的内容类型筛选，
                    否则「只勾了文字」的规则会连聊天记录一起转出去。"""
                    if "filtered" not in chain_cache:
                        expanded = await _expanded_chain()
                        chain_cache["filtered"] = _filter_chain_by_types(
                            expanded, allowed_types, is_command
                        )
                    return chain_cache["filtered"]

                async def _message_chain(rule: dict = rule) -> list:
                    """本规则的主消息链（转发内容 + 可选媒体本地化），只算一次。"""
                    if "chain" not in chain_cache:
                        filtered = await _filtered_chain()
                        chain_cache["chain"] = (
                            await _prepare_chain_for_forward(filtered)
                            if self._should_download_media(rule)
                            else filtered
                        )
                    return chain_cache["chain"]

                # 来源头：仅当「文字」在选中类型中才前置（hide_header 时始终不前置）。
                # 只转发图片/视频等纯媒体时，消息里不含任何文字，来源头也不附带。
                header_text = ""
                if _should_attach_header(rule, allowed):
                    header_text = self._format_origin_header(event, source_umo) + "\n\n\u200b"

                # 是否含媒体组件（含合并转发节点内的媒体，决定失败时是否值得本地化后重试）。
                # 节点内媒体要展开后才看得见，故按需计算，命中原生转发时不触发展开。
                has_media_cache: dict = {}

                async def _has_media() -> bool:
                    # 用本地化**之前**的链判断：媒体本地化失败会被替换成占位文本，
                    # 拿本地化后的链判断会把「本来有媒体」误判成没有，从而跳过兜底重试
                    if "value" not in has_media_cache:
                        has_media_cache["value"] = _chain_has_media(await _filtered_chain())
                    return has_media_cache["value"]
                # 规则级代理三态：use_proxy 关→直连；开且 proxy_url 空→系统代理；开且非空→该地址
                use_proxy = bool(rule.get("use_proxy", False))
                proxy_url = (rule.get("proxy_url") or "").strip() or None
                # @昵称反查（v0.5.0 可选增强，默认关闭）：仅当选中 @提及 类型时生效
                at_lookup = self._should_at_lookup(rule) and "at" in allowed
                fallback_chain = None

                # 逐目标发送：一个目标失败不影响其他目标（冷却按 源|目标 对记录）
                for target in targets:
                    cd_key = f"{source_umo}|{target}"
                    # 原生转发快路径：整条消息就是一条合并转发，且目标与源在同一个协议端
                    # 实例上——让协议端自己搬这条记录，不拉取、不重建，内容 / 发送者身份 /
                    # 嵌套层数 / 内嵌卡片全部原样保留。队列模式改为入队时记下协议端实例与
                    # 源消息 ID，由 worker 到点后先试一次（记录可能已撤回，失败即回退）。
                    header_sent = False
                    # 判断对象必须是**原始**消息链：原生转发转的是整条源消息，若原消息
                    # 还带文字 / 图片，内容类型筛选后即使只剩一条 Forward 也不能走这条路，
                    # 否则会把没选中的内容一起转过去。同理，规则没勾「其他」（聊天记录
                    # 归入的类型）时也不能走——那条路绕过了重建链路的类型筛选。
                    native_ready = (
                        "other" in allowed
                        and _is_single_forward_chain(sanitized_chain)
                        and self._native_forward_ready(event, sanitized_chain, target)
                    )
                    # 队列模式不在这里发：把协议端实例与源消息 ID 记进队列条目，
                    # 由 worker 到点后先试原生转发、失败再回退重建（记录可能已撤回）
                    queue_native_info = (
                        {
                            "platform_id": str(event.get_platform_id() or ""),
                            "message_id": _native_forward_message_id(event),
                        }
                        if native_ready and queue_interval > 0
                        else None
                    )
                    if native_ready and queue_interval <= 0:
                        if cooldown_sec > 0 and now < self._cooldowns.get(cd_key, 0):
                            continue
                        header_ok = True
                        if header_text:
                            # 重建链路里来源头本来就是单独一条消息（aiocqhttp 对 Nodes 逐段
                            # 发送），这里保持一致：先发头，再让协议端转发记录
                            try:
                                await self.context.send_message(
                                    target, event.chain_result([Plain(text=header_text)])
                                )
                                header_sent = True
                            except Exception as e:
                                # 头没发出去就不能走原生转发：那条路只发记录本身，
                                # 没有第二次机会补上来源头，会静默丢掉来源信息
                                header_ok = False
                                logger.warning(
                                    f"⚠️ [astrbot_plugin_msg_forward_cc] 来源头发送失败，"
                                    f"改由重建链路一并发送：{e}"
                                )
                        if header_ok and await self._send_native_forward(event, target):
                            if cooldown_sec > 0:
                                self._cooldowns[cd_key] = now + cooldown_sec
                            continue
                        # 原生转发失败（或来源头没发出去）→ 落到下面的重建链路。
                        # 卡片是否还原由 forward_card_auto_rebuild 统一决定，
                        # 这里不再做任何强制覆盖。

                    message_chain = await _message_chain()
                    if not message_chain:
                        # 展开后按本规则的内容类型筛完为空：整条消息不含选中类型，
                        # 跳过该目标（不发送、不占冷却），与改造前一致
                        continue
                    # 目标级链：at_nickname_lookup 开启（高级 @）→ QQ 系按 qq 透传真实 At，
                    # 并按目标群成员列表反查昵称精确 @；默认关闭 → At 一律转为文本 @昵称
                    # （不发送真实 At 组件，彻底规避协议端 At 解析/群成员查询超时）
                    if at_lookup:
                        base_chain = _sanitize_at_chain_for_target(message_chain, target, at_passthrough)
                        base_chain = await self._resolve_at_mentions(base_chain, target)
                    else:
                        base_chain = _textify_at_chain(message_chain)
                    # 目标平台不支持合并转发时降级为文本占位（跨平台目标）
                    base_chain = self._degrade_forward_for_target(base_chain, target)
                    target_header = "" if header_sent else header_text
                    new_chain = base_chain if not target_header else [Plain(text=target_header)] + base_chain

                    # 队列模式：按 queue_localize_media 策略决定入队前是否本地化媒体，
                    # 再交给后台 worker 按间隔依次转发
                    if queue_interval > 0:
                        # 原生转发条目成功时根本用不到这份重建链（worker 先让协议端搬），
                        # 记录里几十张图在入队前白下载一遍还拖慢同群后续消息；auto/off
                        # 下直接复用源端链，真回退时再走发送侧的注册 / 重下 / 占位兜底。
                        localize_mode = self._queue_localize_mode()
                        if localize_mode == "off" or (
                            localize_mode == "auto" and queue_native_info
                        ):
                            queue_chain = base_chain
                        else:
                            queue_chain = await _prepare_chain_for_queue(
                                base_chain, use_proxy=use_proxy, proxy_url=proxy_url,
                            )
                        # 队列条目若带原生转发信息，备一份「卡片已还原」的链：worker
                        # 到点后发现记录含卡片、回退重建时直接换用，避免发出 `[XML消息]`
                        card_rebuilt = None
                        if queue_native_info:
                            card_rebuilt = await self._card_rebuilt_chain_for_queue(
                                event, sanitized_chain, target, at_lookup,
                                at_passthrough, header_text,
                            )
                        self._enqueue_send(
                            target, event.chain_result(queue_chain), queue_interval,
                            base_chain, header_text, await _has_media(),
                            use_proxy, proxy_url,
                            rule_key=rule_key, rule_label=f"#{rid}",
                            native_forward=queue_native_info,
                            card_rebuilt_chain=card_rebuilt,
                            arrived_at=arrived_at,
                        )
                        continue
                    if cooldown_sec > 0 and now < self._cooldowns.get(cd_key, 0):
                        continue
                    try:
                        await self.context.send_message(target, event.chain_result(new_chain))
                        # 转发成功后设置冷却
                        if cooldown_sec > 0:
                            self._cooldowns[cd_key] = now + cooldown_sec
                    except ValueError as e:
                        logger.error(f"❌ 不合法的 session 字符串，转发失败: {e}")
                    except Exception as e:
                        # 协议端调用超时（NapCat sendMsg 等）属瞬时故障：短延迟后原链重发，
                        # 比立刻重下载媒体更有效（重下载只会延长耗时、加重超时）
                        sent_ok = False
                        if _is_send_timeout(e):
                            first_err = e
                            sent_ok, e = await _send_with_timeout_retry(
                                lambda: self.context.send_message(target, event.chain_result(new_chain))
                            )
                            if sent_ok:
                                if cooldown_sec > 0:
                                    self._cooldowns[cd_key] = now + cooldown_sec
                                logger.warning(f"⚠️ 转发超时（{first_err}），延迟后重试成功")
                        if not sent_ok:
                            # 第一层降级：AstrBot 核心重新本地化所有媒体
                            try:
                                if fallback_chain is None:
                                    # 用展开后的链：filtered_chain 里还留着源会话的 Forward，
                                    # 媒体本地化对它无效
                                    prepared = await _prepare_chain_for_forward(await _filtered_chain())
                                    fallback_chain = prepared if not target_header else [Plain(text=target_header)] + prepared
                                await self.context.send_message(target, event.chain_result(fallback_chain))
                                logger.warning(f"⚠️ 转发首次失败（{e}），已重新本地化媒体后重试成功")
                                if cooldown_sec > 0:
                                    self._cooldowns[cd_key] = now + cooldown_sec
                            except Exception as e2:
                                # 第二层降级：远程 URL 媒体
                                if await _has_media():
                                    try:
                                        localized = await _prepare_chain_fallback(await _filtered_chain(), use_proxy=use_proxy, proxy_url=proxy_url)
                                        fb_chain = localized if not target_header else [Plain(text=target_header)] + localized
                                        await self.context.send_message(target, event.chain_result(fb_chain))
                                        logger.warning("⚠️ 转发二次降级，已通过远程 URL 本地化后重试成功")
                                        if cooldown_sec > 0:
                                            self._cooldowns[cd_key] = now + cooldown_sec
                                    except Exception as e3:
                                        logger.error(f"❌ 转发失败（本地化重试后仍失败）: {e3}")
                                else:
                                    logger.error(f"❌ 转发失败: {e2}")

        except Exception as e:
            logger.error(f"❌ 转发逻辑异常: {e}")

    async def terminate(self):
        if self._queue_worker_task is not None:
            self._queue_worker_task.cancel()
        # 各规则桶的在途发送任务由 worker 派生，worker 取消后需单独收尾
        for tasks in list(getattr(self, "_queue_tasks", {}).values()):
            for task in list(tasks):
                task.cancel()
        self._queue_tasks.clear()
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
        logger.info("MsgForward plugin terminated")
