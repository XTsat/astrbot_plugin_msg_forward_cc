import asyncio
import time

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from astrbot.core.message.components import At, Plain, File, Node, Nodes

from ..domain.constants import _FORWARD_PLACEHOLDER, _NATIVE_FORWARD_PLATFORMS, _NODES_TARGET_PLATFORMS, _QQ_TARGET_PLATFORMS
from .forward import _forward_card_raws, _forward_card_ref, _forward_messages_of, _is_single_forward_chain, _native_forward_message_id, _onebot_bot_of, _unwrap_onebot_data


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
                parts = umo.split(":")
                group_id = parts[2] if len(parts) >= 3 and parts[1] == "GroupMessage" else None
                if not group_id:
                    continue
                # 只问事件所属协议端：多机器人实例时逐个试会拿到别人实例的结果
                bot = _onebot_bot_of(event)
                if bot is None:
                    continue
                ret = _unwrap_onebot_data(
                    await bot.call_action(
                        action="get_group_file_url",
                        file_id=data["file_id"],
                        group_id=group_id,
                    )
                )
                url = str((ret or {}).get("url") or "") if isinstance(ret, dict) else ""
                if url:
                    file_url_map[file_path] = url
                    logger.info("ℹ️ [astrbot_plugin_msg_forward_cc] 通过 get_group_file_url 获取到文件下载 URL")
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 调用 get_group_file_url 失败: {e}")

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
        # 与 `_fetch_forward_nodes` 一致：先按 id 试，再回退 message_id
        # （部分协议端只认后者，只试 id 会恒判「不可还原」而保留原生转发，
        # 结果 QQ 端显示 `[XML消息]` 且点不开）
        for key in ("id", "message_id"):
            try:
                payload = _unwrap_onebot_data(
                    await bot.call_action("get_forward_msg", **{key: handle})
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
        resp = await bot.call_action(action, message_id=message_id, **params)
    except Exception as e:
        logger.debug(
            f"[astrbot_plugin_msg_forward_cc] 原生转发失败（{action} → {target}），"
            f"回退重建链路：{e}"
        )
        return False
    # 部分实现失败时不抛异常，只返回 status=failed —— 不检查会打「已原生转发」
    # 日志并 continue，消息其实没发出去，也不会落到重建链路
    if isinstance(resp, dict):
        status = str(resp.get("status") or "").lower()
        retcode = resp.get("retcode")
        if status in ("failed", "error") or (retcode not in (None, 0, "0")):
            logger.debug(
                f"[astrbot_plugin_msg_forward_cc] 原生转发返回失败（{action} → {target}，"
                f"status={status or '?'} retcode={retcode}），回退重建链路"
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
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 无法加载 aiocqhttp 适配器，群成员反查不可用：{e}")
        return []
    try:
        return [p for p in self.context.platform_manager.get_insts()
                if isinstance(p, AiocqhttpAdapter)]
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 获取平台实例失败，群成员反查降级：{e}")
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
                logger.debug(f"ℹ️ [astrbot_plugin_msg_forward_cc] 无法获取群 {group_id} 成员列表（聊天记录头像反查跳过）：{e}")
            else:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 拉取群成员列表失败（群 {group_id}），@ 昵称反查降级为文本：{e}")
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
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 拉取群成员列表失败（群 {group_id}），@ 昵称反查降级为文本：{e}")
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
        logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 已拉取群 {group_id} 成员列表：{len(id_map)} 人（缓存 {self._at_lookup_ttl()}s）")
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
        task.add_done_callback(lambda _t: setattr(self, "_forward_book_inflight", None))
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
            logger.debug(f"ℹ️ [astrbot_plugin_msg_forward_cc] 获取机器人群列表失败（聊天记录头像反查跳过）：{e}")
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
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 目标群 {group_id} 中存在多个昵称 {name!r}，@ 反查跳过（避免 @ 错人）")
            cleaned.append(comp)
            continue
        found = name_map.get(name)
        if found:
            cleaned.append(At(qq=found, name=name))
            logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 已将昵称 {name!r} 反查为目标群成员 {found}（原目标 {qq or '空'}）")
        else:
            cleaned.append(comp)
    return cleaned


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
