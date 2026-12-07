import json
import unicodedata
from collections.abc import Awaitable, Callable
from html import unescape

from astrbot.api import logger
from astrbot.core.message.components import At, BaseMessageComponent, ComponentType, Plain, Image, Record, Video, File, Face, Forward, Json, Node, Nodes

from ..domain.constants import _CARD_PREVIEW_OFF, _CARD_PREVIEW_SOURCE, _CARD_PREVIEW_TITLE, _CARD_PROMPT_BRACKETS, _FORWARD_CARD_COUNT_RE, _FORWARD_CARD_FILE_RE, _FORWARD_CARD_MARKERS, _FORWARD_CARD_PREVIEW_MAX_CHARS, _FORWARD_CARD_PREVIEW_MAX_LINES, _FORWARD_CARD_RESID_RE, _FORWARD_CARD_TAG_RE, _FORWARD_CARD_TITLE_RE, _FORWARD_MAX_DEPTH, _FORWARD_NUMERIC_UIN_RE, _FORWARD_PLACEHOLDER, _FORWARD_PREVIEW_MAX_CHARS, _FORWARD_PREVIEW_MAX_LINES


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
    # 卡片内部顶部标题（OneBot source）与气泡外部文案（OneBot prompt），
    # 仅定时汇总合并记录会设置；留空表示不带这两个键、由协议端用默认值。
    forward_source: str = ""
    forward_prompt: str = ""

    async def to_dict(self) -> dict:
        payload = {
            "messages": [
                await _node_to_onebot_dict(node, self.card_preview_mode) for node in self.nodes
            ],
        }
        news = _forward_preview_news(self.nodes, self.card_preview_mode)
        if news:
            payload["news"] = news
        # source = 卡片内部顶部标题；prompt = 会话里「外面」那行文案。
        # SnowLuma / NapCat 支持这两个扩展键，不支持的实现会忽略。
        if self.forward_source:
            payload["source"] = self.forward_source
        if self.forward_prompt:
            payload["prompt"] = self.forward_prompt
        return payload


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
    因此只有「链里恰好一个 Forward」时才允许走原生转发。部分协议端会在记录前后
    补一个空/纯空白的 Plain，那不影响「整条消息就是一条记录」，判据里先剔掉。"""
    meaningful = [
        comp for comp in chain or ()
        if not (isinstance(comp, Plain) and not (getattr(comp, "text", "") or "").strip())
    ]
    return len(meaningful) == 1 and isinstance(meaningful[0], Forward)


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
                # `forward_source` / `forward_prompt` 必须一起复制：定时汇总的
                # 「记录顶部标题 / 外部文案」只存在这两个属性上，漏掉的话配置了
                # callback_api_base 或发送重试（都会经过本函数）时会被静默清空
                mapped.append(_ForwardNodes(
                    nodes,
                    card_preview_mode=comp.card_preview_mode,
                    forward_source=comp.forward_source,
                    forward_prompt=comp.forward_prompt,
                ))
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
