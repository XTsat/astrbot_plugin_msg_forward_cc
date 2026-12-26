"""定时队列池（定时汇总）：把一段时间内收到的消息攒起来，按周期合并成一条聊天记录发出。

与「发送队列」（`core/queue.py`，逐条限速）互补：队列关心「一条一条慢慢发」，
定时汇总关心「攒一批一起发」。规则把 `digest_interval_minutes` 设成 > 0（按周期滚动）
或 `digest_daily_at` 设成 `HH:MM`（每天固定在几点汇总，两者都设时以每日定点为准）后，
这段时间内到达的消息不再立即转发、也不进队列，而是先落进按「规则 + 目标会话」归集的
池子；到点时：

- 池内条数 ≥ `digest_merge_min_count`（默认 2）→ 合并成一条合并转发（聊天记录）发出；
- 条数更少 → 默认也合并成一条记录（汇总提示 + 这一条内容，例如「顶部提示 + 一张图」），
  避免一条消息也刷屏；开了「汇总的同时照常转发」时才按原样逐条单独发；
- 「汇总的同时照常转发」（`digest_also_send`）关闭时（默认），进了池的内容不会在
  发送失败时被拆成单条甩出去：合并失败整批留在池里等下一轮。只有开了共存才会出现
  「正常转发 + 汇总」以及失败时逐条兜底；
- 目标平台不支持合并转发（非 QQ 系 / satori）→ 一律逐条单独发，跨平台目标不会因为
  Nodes 降级成 `[聊天记录]` 占位而丢内容；
- `digest_preserve_forward`（全局默认，规则可单独覆盖）开启时，本身是聊天记录的
  条目（展开后的 `Nodes`）原样单独发、不塞进汇总记录，其余普通消息仍合并成一条；
  关闭（默认）则作为嵌套记录放进汇总记录里。

汇总提示（「📦 定时汇总 · …」）默认作为记录内部的第一个节点，不额外发一条消息；
配置 `digest_summary_mode` 可改成单独先发一条（separate）或完全不发（off）。

池子随时间窗滚动：本轮发完后同一目标的下一个周期从发送时刻重新计时；池子随
`digest.json` 落盘，重启 / 重载不丢已攒下的消息，错过的周期在启动后立即补发。
规则目标在面板里改过时（规则标识随之变化），旧标识下的池子会按新目标并入
（`_digest_reconcile_pools`），不会继续发往已删除的目标。
"""

import asyncio
import copy
import hashlib
import secrets
import time

from astrbot.api import logger
from astrbot.core.message.components import File, Forward, Node, Nodes, Plain
from astrbot.core.message.message_event_result import MessageEventResult

from ..domain.constants import (
    _DIGEST_MAX_NODES,
    _DIGEST_MAX_POOL_ITEMS,
    _DIGEST_RETRY_DELAY,
    _DIGEST_RETRY_MAX,
    _DIGEST_SAVE_MIN_INTERVAL,
    _FORWARD_NUMERIC_UIN_RE,
    _NODES_TARGET_PLATFORMS,
)
from ..utils.jsonio import load_json, save_json
from ..utils.media import _prepare_chain_for_media_urls, _prepare_chain_for_queue
from .forward import _ForwardNodes
from .serialize import _deserialize_chain, _serialize_chain
from .tracker import _chain_media, _chain_summary, _forward_record_preview, _track_forward, _track_mark


def _digest_pool_key(rule_key: str, target: str) -> str:
    """汇总池标识：一条规则的一个目标会话一个池（不同目标各自成袋、各自发送）。"""
    return f"{rule_key}=>{target}"


def _digest_pools(self) -> dict:
    """取汇总池容器（懒创建）：pool_key → {target, items, due_at, interval_minutes, …}。"""
    pools = getattr(self, "_digest_pool_store", None)
    if not isinstance(pools, dict):
        pools = {}
        self._digest_pool_store = pools
    return pools


def _digest_wake_event(self) -> asyncio.Event:
    """取唤醒汇总 worker 的事件（懒创建，供未跑 __init__ 的测试实例使用）。"""
    wake = getattr(self, "_digest_wake", None)
    if wake is None:
        wake = asyncio.Event()
        self._digest_wake = wake
    return wake


def _digest_total_count(self) -> int:
    """全部汇总池当前攒下的消息条数合计。"""
    return sum(len(p.get("items") or ()) for p in _digest_pools(self).values())


def _digest_node_uin(sender_id: str) -> str:
    """合并转发节点里的发送者 QQ 号：非数字（平台 UID、昵称型 ID）一律用 0。

    QQ 的合并转发节点要求 uin 是数字，填昵称类 ID 会被协议端拒绝；
    填 0 时客户端只显示 nickname，消息本身照常送达。"""
    raw = str(sender_id or "").strip()
    return raw if _FORWARD_NUMERIC_UIN_RE.fullmatch(raw) else "0"


def _digest_is_forward_item(chain: list) -> bool:
    """条目本身是否是一条合并转发（聊天记录）。

    展开后的记录是 `_ForwardNodes` / `Nodes` / `Node`；`Forward` 只在前置展开失败等
    异常路径残留，同样按「记录」对待。开启保留开关后这类条目不再塞进汇总记录——
    记录套记录在部分协议端展开 / 显示都更差，原样单独发更好读。"""
    return any(isinstance(comp, Nodes | Node | Forward) for comp in chain or ())


def _digest_source_label(umo: str) -> str:
    """把来源 UMO 压成一句人话（如「群 111」），供汇总头与状态行使用。"""
    parts = str(umo or "").split(":")
    if len(parts) < 3:
        return str(umo or "?")
    kind = "群" if parts[1] == "GroupMessage" else "私聊"
    return f"{kind} {parts[2]}"


def _digest_window_text(interval_minutes: int) -> str:
    """周期的人话展示：小于 2 小时按分钟，否则按小时。"""
    minutes = max(int(interval_minutes or 0), 1)
    if minutes < 120:
        return f"近 {minutes} 分钟"
    return f"近 {minutes // 60} 小时"


def _digest_sources_text(items: list) -> str:
    """汇总头里的来源会话串；规则开了「隐藏来源头」时返回空串（不绕过该开关）。"""
    if not any(it.get("show_source", True) for it in items):
        return ""
    sources: list[str] = []
    for it in items:
        label = _digest_source_label(it.get("source_umo", ""))
        if label not in sources:
            sources.append(label)
    return "、".join(sources)


def _digest_identity_label(self) -> str:
    """「记录内统一身份」的中文展示（/mf digest status 用）。"""
    nick, uin = self._digest_forward_identity()
    if not nick and not uin:
        return "保留原发送者"
    parts = []
    if nick:
        parts.append(f"昵称「{nick}」")
    if uin:
        parts.append(f"QQ {uin}（头像取该号）")
    return " + ".join(parts)


def _digest_summary_text(self, items: list, interval_minutes: int, rule_label: str = "",
                         part: tuple[int, int] | None = None, daily_at: str = "") -> str:
    """汇总头：周期 + 条数（+ 来源会话 / 分批序号）。

    默认文案不带规则名 / 规则编号：那是管理员视角的东西，目标群看不懂；想带上时
    在自定义模板（`digest_header_template`）里写 `{rule}` 即可。

    `daily_at` 非空时按「每日 HH:MM」展示；来源会话只在规则没隐藏来源头时列出——
    隐藏来源头是「不想让目标看到来源」，汇总头里写来源等于绕过该开关。

    配置 `digest_header_template` 后改用自定义文案（支持 `{window}` / `{count}` /
    `{rule}` / `{sources}` / `{part}` 占位符）；模板填 off / - 时返回空串，
    表示这一行不加（调用方据此跳过汇总头节点）。"""
    window = f"每日 {daily_at}" if daily_at else _digest_window_text(interval_minutes)
    part_text = f"第 {part[0]}/{part[1]} 部分" if part and part[1] > 1 else ""
    sources_text = _digest_sources_text(items)
    template = self._digest_header_template()
    if template:
        if self._digest_header_disabled():
            return ""
        text = template.replace("\\n", "\n")
        for key, value in (
            ("{window}", window),
            ("{count}", str(len(items))),
            ("{rule}", str(rule_label or "")),
            ("{sources}", sources_text),
            ("{part}", part_text),
        ):
            text = text.replace(key, value)
        return text
    head = f"📦 定时汇总 · {window} · {len(items)} 条消息"
    if part_text:
        head += f"（{part_text}）"
    lines = [head]
    if sources_text:
        lines.append("来源：" + sources_text)
    return "\n".join(lines)


def _digest_enqueue(self, target: str, chain: list, header_text: str, *,
                    rule_key: str = "", rule_label: str = "", rule_name: str = "",
                    source_umo: str = "",
                    sender_name: str = "", sender_id: str = "",
                    interval_minutes: int = 60, daily_at: str = "",
                    has_media: bool = False,
                    show_source: bool = True,
                    use_proxy: bool = False, proxy_url: str | None = None,
                    msg_id: str = "",
                    preserve_forward: bool | None = None,
                    also_send: bool | None = None) -> bool:
    """把一条消息放进定时汇总池（不发送），到点由 worker 合并发出。

    入池前检查两级上限：全局 `queue_max_size`（与发送队列共用同一个总上限，
    用户只需管一个数）与单池硬上限 `_DIGEST_MAX_POOL_ITEMS`；任一达到即丢弃并记错误。
    池子的第一轮发送时刻在首次入池时定下来：每日定点取「下一次到达 HH:MM」，
    否则取「入池时刻 + 周期」；之后每轮发完再顺延。"""
    pools = _digest_pools(self)
    total = _digest_total_count(self)
    global_max = self._queue_global_max()
    if global_max > 0 and total >= global_max:
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 定时汇总池已满（总上限 {global_max} 条），"
            f"本条消息被丢弃 → {target}。请调大 queue_max_size 或缩短汇总间隔。"
        )
        _track_forward(
            self, status="failed", via="digest", summary=_chain_summary(chain), media=_chain_media(chain),
            chat_preview=_forward_record_preview(self, chain),
            source=source_umo, target=target, trace_id=msg_id, rule_key=rule_key, rule_label=rule_label, rule_name=rule_name,
            detail="定时汇总池已满（总上限），消息被丢弃",
        )
        return False
    key = _digest_pool_key(rule_key, target)
    pool = pools.get(key)
    if not isinstance(pool, dict):
        pool = {
            "rule_key": rule_key,
            "rule_label": rule_label,
            "rule_name": rule_name,
            "target": target,
            "items": [],
            # 单调时钟重启即失效，这里统一用 wall clock（epoch 秒），重启后仍能算到点
            "due_at": 0.0,
            "interval_minutes": max(int(interval_minutes or 0), 1),
            "daily_at": daily_at,
        }
        pools[key] = pool
    if isinstance(preserve_forward, bool):
        # 规则级「保留原有聊天记录」：池子按规则+目标独立，入池时记下当前规则的值，
        # 之后规则改了也会在下一条消息入池时更新
        pool["preserve_forward"] = preserve_forward
    if isinstance(also_send, bool):
        # 共存开关（汇总的同时照常转发）决定这个池子「能不能单发」：关闭时池内任何内容
        # 都只能按周期发出，失败也不拆单条（见 _digest_flush）
        pool["also_send"] = also_send
    items = pool.setdefault("items", [])
    if len(items) >= _DIGEST_MAX_POOL_ITEMS:
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 定时汇总池单池已达上限"
            f"（{_DIGEST_MAX_POOL_ITEMS} 条），本条消息被丢弃 → {target}。请缩短汇总间隔。"
        )
        _track_forward(
            self, status="failed", via="digest", summary=_chain_summary(chain), media=_chain_media(chain),
            chat_preview=_forward_record_preview(self, chain),
            source=source_umo, target=target, trace_id=msg_id, rule_key=rule_key, rule_label=rule_label, rule_name=rule_name,
            detail="该汇总池已满，消息被丢弃",
        )
        return False
    now = time.time()
    minutes = max(int(interval_minutes or 0), 1)
    pool["interval_minutes"] = minutes
    pool["daily_at"] = daily_at
    if not pool.get("due_at"):
        pool["due_at"] = (
            self._digest_next_daily_ts(daily_at, now)
            if daily_at else now + minutes * 60
        )
    uid = secrets.token_hex(8)
    items.append({
        "uid": uid,
        "ts": now,
        # 同一条源消息发往多个目标时共享同一个 id（由事件层生成），
        # 规则目标变更校对时据此识别副本、避免同一内容重复进池
        "msg_id": msg_id,
        "source_umo": source_umo,
        "sender_name": sender_name,
        "sender_id": sender_id,
        "header_text": header_text,
        # 该条是否允许在汇总头里展示来源会话（规则开了「隐藏来源头」时为 False）
        "show_source": bool(show_source),
        "chain": chain,
        "has_media": bool(has_media),
        "use_proxy": bool(use_proxy),
        "proxy_url": proxy_url,
    })
    _track_forward(
        self, status="pooled", via="digest", summary=_chain_summary(chain), media=_chain_media(chain),
        chat_preview=_forward_record_preview(self, chain),
        source=source_umo, target=target, trace_id=msg_id, rule_key=rule_key, rule_label=rule_label, rule_name=rule_name,
        key=f"d:{uid}",
    )
    _digest_save(self)
    _digest_wake_event(self).set()
    return True


def _digest_save(self, *, force: bool = False) -> None:
    """把汇总池写盘（digest.json）：链组件序列化，重启后仍能还原内容。

    默认按 `_DIGEST_SAVE_MIN_INTERVAL` 节流：入池是每条消息一次，整池重写是 O(n)，
    高峰期每条都写会变成 O(n²) 白白拖慢事件循环。被节流掉的那次只置脏标记，
    由 worker 下一轮补写（`force=True` 的调用点——flush / 清空 / 恢复——总是立即落盘）。"""
    path = getattr(self, "digest_file", None)
    if path is None:
        return
    if not force:
        last = float(getattr(self, "_digest_saved_at", 0.0) or 0.0)
        if time.monotonic() - last < _DIGEST_SAVE_MIN_INTERVAL:
            self._digest_dirty = True
            return
    pools = _digest_pools(self)
    data: dict = {"pools": {}}
    for key, pool in pools.items():
        if not isinstance(pool, dict):
            continue
        items = []
        for it in pool.get("items") or ():
            if not isinstance(it, dict):
                continue
            record = {k: v for k, v in it.items() if k != "chain"}
            record["chain"] = _serialize_chain(it.get("chain") or [])
            items.append(record)
        data["pools"][key] = {
            "rule_key": pool.get("rule_key", ""),
            "rule_label": pool.get("rule_label", ""),
            "target": pool.get("target", ""),
            "due_at": float(pool.get("due_at") or 0.0),
            "interval_minutes": max(int(pool.get("interval_minutes") or 0), 1),
            "daily_at": str(pool.get("daily_at") or ""),
            "preserve_forward": pool.get("preserve_forward"),
            "also_send": pool.get("also_send"),
            "items": items,
        }
    try:
        save_json(path, data)
        self._digest_saved_at = time.monotonic()
        self._digest_dirty = False
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总池持久化失败（不影响本次入池）：{e}")


def _digest_load(self) -> dict:
    """读磁盘上的汇总池（digest.json），不可用时返回空结构。"""
    path = getattr(self, "digest_file", None)
    if path is None:
        return {}
    try:
        if not path.exists():
            return {}
        data = load_json(path)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取定时汇总池失败：{e}")
        return {}
    if isinstance(data, dict) and isinstance(data.get("pools"), dict):
        return data["pools"]
    return {}


def _digest_restore(self) -> None:
    """重启 / 重载后把磁盘上的汇总池恢复进内存。

    已过期的池子保留原 due_at（早于现在），worker 启动后第一个轮询就会把它发出去，
    相当于「补发停机期间攒下的消息」，不会把一小时的积压永久压住。
    恢复完还会跑一次 `_digest_reconcile_pools`：停机 / 重载期间规则目标若被改过，
    旧规则标识下的池子会按新目标并入，不会继续发往已删除的目标。"""
    stored = _digest_load(self)
    if not stored:
        return
    pools = _digest_pools(self)
    restored = 0
    dropped = 0
    for key, raw in stored.items():
        if not isinstance(raw, dict):
            continue
        items = []
        for it in raw.get("items") or ():
            if not isinstance(it, dict):
                continue
            chain = _deserialize_chain(it.get("chain") or [])
            if not chain:
                dropped += 1
                continue
            record = dict(it)
            record["chain"] = chain
            items.append(record)
        if not items:
            continue
        target = str(raw.get("target") or "")
        pools[key] = {
            "rule_key": raw.get("rule_key", ""),
            "rule_label": raw.get("rule_label", ""),
            "target": target,
            "due_at": float(raw.get("due_at") or 0.0),
            "interval_minutes": max(int(raw.get("interval_minutes") or 0), 1),
            "daily_at": str(raw.get("daily_at") or ""),
            "items": items,
        }
        if isinstance(raw.get("preserve_forward"), bool):
            pools[key]["preserve_forward"] = raw["preserve_forward"]
        if isinstance(raw.get("also_send"), bool):
            pools[key]["also_send"] = raw["also_send"]
        restored += len(items)
    if dropped:
        logger.warning(
            f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总池有 {dropped} 条消息无法还原"
            f"（内容为空或已损坏），已丢弃"
        )
    if restored:
        logger.info(
            f"✅ [astrbot_plugin_msg_forward_cc] 已从磁盘恢复 {restored} 条待汇总消息"
            f"（{len(pools)} 个汇总池）"
        )
    # 规则目标可能在停机 / 重载期间被改过：把挂在旧规则标识下的池子并回现行规则
    _digest_reconcile_pools(self)
    # 规则周期 / 每日定点 / 保留记录等也可能被改过：让恢复出来的池子按现行规则生效
    for rule in self.config.get("rules", []):
        if isinstance(rule, dict):
            _digest_sync_rule_pools(self, rule)


def _digest_rule_index(self) -> list[tuple[str, list[str], str, dict]]:
    """当前配置里每条规则的四元组：(规则标识, 目标列表, 展示标签, 规则本身)。

    只读 `self.config`，不依赖运行时状态，供汇总池校对（`_digest_reconcile_pools`）用。
    停用的规则也列进来——规则只是暂时关掉时，其待汇总消息不该被当成孤儿丢掉。"""
    index: list[tuple[str, list[str], str, dict]] = []
    for idx, rule in enumerate(self.config.get("rules", []), start=1):
        if not isinstance(rule, dict):
            continue
        index.append((
            self._rule_key(rule),
            self._umo_list(rule, "target_umo"),
            f"#{idx}",
            rule,
        ))
    return index


def _digest_sync_rule_pools(self, rule: dict) -> int:
    """规则改了汇总周期 / 每日定点 / 保留记录 / 同时照常转发后，让已有池子立刻跟上。

    池子的 `interval_minutes` / `daily_at` / `due_at` 原本只在入池时刷新，改规则后
    现有池子会继续沿用旧值（面板显示「每 60 分钟」但规则已是 30 分钟）。这里按规则
    当前生效值更新该规则所有池子的字段；周期或定点发生变化时按池内最早一条消息的
    时间重算 due_at，并唤醒 worker。返回更新的池子数量。"""
    minutes = self._digest_interval_for(rule)
    daily_at = self._digest_daily_at_for(rule)
    if minutes <= 0 and not daily_at:
        return 0
    rule_key = self._rule_key(rule)
    pools = _digest_pools(self)
    inflight = getattr(self, "_digest_inflight", None)
    if not isinstance(inflight, set):
        inflight = set()
    updated = 0
    for key, pool in pools.items():
        if not isinstance(pool, dict) or key in inflight:
            continue
        if str(pool.get("rule_key") or "") != rule_key:
            continue
        new_minutes = max(int(minutes or 0), 1)
        old_minutes = int(pool.get("interval_minutes") or 0)
        old_daily = str(pool.get("daily_at") or "")
        new_daily = str(daily_at or "")
        pool["interval_minutes"] = new_minutes
        pool["daily_at"] = new_daily
        pool["preserve_forward"] = self._rule_digest_preserve_forward(rule)
        pool["also_send"] = self._digest_also_send_for(rule)
        if new_minutes != old_minutes or new_daily != old_daily:
            items = [it for it in (pool.get("items") or ()) if isinstance(it, dict)]
            first_ts = min((float(it.get("ts") or 0.0) for it in items), default=0.0)
            if first_ts > 0:
                if new_daily:
                    pool["due_at"] = self._digest_next_daily_ts(new_daily, first_ts)
                else:
                    pool["due_at"] = first_ts + new_minutes * 60
                _digest_wake_event(self).set()
        updated += 1
    if updated:
        _digest_save(self, force=True)
    return updated


def _digest_reconcile_pools(self) -> tuple[int, int]:
    """把「规则标识已失效」的汇总池并回现行规则的同目标池，返回 (并入条数, 丢弃条数)。

    规则标识 `_rule_key` 由「来源=>目标列表」派生：在面板里给规则增删目标后标识就变了，
    改动前攒下的池子仍挂在旧标识下。若不管它，这些消息会继续按**旧目标**发出（哪怕该
    目标已被删掉），`/mf digest status` 里也会多出一个同样标 `#1` 的池子，看起来像重复。

    处理规则：
    - 按来源找到对应的现行规则（来源也改了就退一步按目标是否仍被某条规则使用来找）；
    - 把消息分摊进该规则每个目标的池子：目标还在 → 并进去、不丢；目标已删 → 不再往它发，
      改由新目标接收（与「这条消息现在才到」的结果一致）；
    - 找不到任何现行规则（规则整条被删）→ 丢弃这些消息并记警告，不再发给已删除的目标。
    已在发送中（`_digest_inflight`）的池子跳过，留到下次重载再校对，避免与 flush 抢同一批消息。
    """
    pools = _digest_pools(self)
    if not pools:
        return 0, 0
    # 配置里没有 rules 键说明配置还没读进来（不是「规则全删了」），无从校对，原样保留
    if "rules" not in self.config:
        return 0, 0
    rules = _digest_rule_index(self)
    valid_keys = {key for key, _targets, _label, _rule in rules}
    inflight = getattr(self, "_digest_inflight", None)
    if not isinstance(inflight, set):
        inflight = set()
    merged_total = 0
    dropped_total = 0
    changed = False
    for key in list(pools.keys()):
        pool = pools.get(key)
        if not isinstance(pool, dict) or key in inflight:
            continue
        old_key = str(pool.get("rule_key") or "")
        if old_key in valid_keys:
            continue
        items = [
            it for it in (pool.get("items") or ())
            if isinstance(it, dict) and it.get("chain")
        ]
        target = str(pool.get("target") or "")
        pools.pop(key, None)
        changed = True
        if not items:
            continue
        # 规则标识 = 来源=>目标列表#rule_id：先剥掉 rule_id 后缀再拆目标，否则最后
        # 一个目标会带着「#rule_id」，与规则的目标列表永远对不上，重合计数全落空
        old_base, _hash, old_rule_id = old_key.partition("#")
        old_sources, _sep, old_targets_text = old_base.partition("=>")
        old_targets = [t for t in old_targets_text.split("|") if t]
        # 标识里带着 rule_id：改过来源 / 目标的同一条规则能凭它认回来。只按来源挑
        # 候选时，同来源的另一条规则会被当成目标——改目标反而把消息发到别的群
        candidates = [
            r for r in rules
            if old_rule_id and str(r[3].get("rule_id") or "").strip() == old_rule_id
        ]
        if not candidates:
            candidates = [r for r in rules if r[0].partition("=>")[0] == old_sources]
        if not candidates:
            # 来源也改了 / 规则被删：退一步按「目标是否仍被某条规则使用」来猜
            candidates = [r for r in rules if target in r[1]]
        if not candidates:
            dropped_total += len(items)
            for it in items:
                if it.get("uid"):
                    _track_mark(
                        self, f"d:{it['uid']}", status="failed",
                        detail="所属规则已删除，待汇总消息被丢弃",
                    )
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 汇总池所属规则已不存在"
                f"（{old_key or '?'} → {target or '?'}），丢弃其 {len(items)} 条待汇总消息"
            )
            continue
        # 同一来源的规则可能不止一条：优先目标重合最多的，其次配置顺序靠前的
        best = candidates[0]
        best_overlap = -1
        for cand in candidates:
            overlap = len(set(old_targets) & set(cand[1]))
            if overlap > best_overlap:
                best, best_overlap = cand, overlap
        new_key, new_targets, new_label, new_rule = best
        if not new_targets:
            dropped_total += len(items)
            for it in items:
                if it.get("uid"):
                    _track_mark(
                        self, f"d:{it['uid']}", status="failed",
                        detail="规则已没有目标会话，待汇总消息被丢弃",
                    )
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 规则 {new_label} 已没有目标会话，"
                f"丢弃其旧汇总池的 {len(items)} 条待汇总消息（{target or '?'}）"
            )
            continue
        minutes = max(
            int(self._digest_interval_for(new_rule) or 0)
            or int(pool.get("interval_minutes") or 0),
            1,
        )
        daily_at = str(self._digest_daily_at_for(new_rule) or pool.get("daily_at") or "")
        # 每个新目标都要收到这批消息（目标还在=继续收、已删=改由新目标接收），
        # 但同一目标池内按「消息身份」去重：入池按目标循环，同一条源消息在每个目标池
        # 里是不同 uid 的副本，只按 uid 判重会让内容在新池子里出现两份、到点重复发送。
        dest_targets = list(new_targets)
        for new_target in dest_targets:
            dest_key = _digest_pool_key(new_key, new_target)
            dest = pools.get(dest_key)
            if not isinstance(dest, dict):
                dest = {
                    "rule_key": new_key,
                    "rule_label": new_label,
                    "target": new_target,
                    "items": [],
                    "due_at": float(pool.get("due_at") or 0.0),
                    "interval_minutes": minutes,
                    "daily_at": daily_at,
                    "preserve_forward": self._rule_digest_preserve_forward(new_rule),
                    "also_send": self._digest_also_send_for(new_rule),
                }
                pools[dest_key] = dest
            elif not dest.get("rule_label"):
                dest["rule_label"] = new_label
            dest_items = dest.setdefault("items", [])
            # 跨池去重：按「消息身份」识别（新数据用入池时记下的 msg_id，旧数据退化
            # 为来源 + 发送者 + 时刻 + 内容指纹）。副本 uid 各不相同，只按 uid 判重
            # 会把同一条消息当成两条，到点重复发送。
            seen = {_digest_item_sig(it) for it in dest_items if isinstance(it, dict)}
            for it in items:
                uid = it.get("uid")
                sig = _digest_item_sig(it)
                if uid in seen or sig in seen:
                    continue
                seen.add(uid)
                seen.add(sig)
                clone = dict(it)
                # 同一批消息可能并进多个目标的池子，链必须各存一份：
                # 发送前 `_prepare_chain_for_media_urls` 会就地改组件，共享会互相污染
                clone["chain"] = copy.deepcopy(it.get("chain") or [])
                dest_items.append(clone)
                merged_total += 1
            # 旧池若原本更早到点，按更早的时刻排，别把已到期的内容往后压一个周期
            old_due = float(pool.get("due_at") or 0.0)
            dest_due = float(dest.get("due_at") or 0.0)
            if old_due and (not dest_due or old_due < dest_due):
                dest["due_at"] = old_due
        removed = [t for t in old_targets if t not in new_targets]
        tail = "，不再发往已删除的目标" if removed else ""
        logger.info(
            f"✅ [astrbot_plugin_msg_forward_cc] 规则目标已调整：把旧汇总池"
            f"（{old_key or '?'} → {target or '?'}）的 {len(items)} 条待汇总消息并入"
            f" {new_label} 的 {len(dest_targets)} 个目标池{tail}"
        )
    if changed:
        _digest_save(self, force=True)
    return merged_total, dropped_total


def _digest_chain_sig(chain) -> str:
    """消息链的内容指纹（用于识别「同一条源消息」的多个目标副本）。"""
    parts: list[str] = []

    def _walk(items) -> None:
        for comp in items or ():
            name = type(comp).__name__
            detail = ""
            if isinstance(comp, Plain):
                detail = comp.text or ""
            elif isinstance(comp, File):
                # File.file 是 property（异步上下文读取会触发同步下载），只读字段
                detail = f"{comp.file_ or ''}|{comp.url or ''}"
            elif isinstance(comp, Node):
                detail = f"{comp.uin or ''}|{comp.name or ''}"
                _walk(comp.content or [])
            elif isinstance(comp, Nodes):
                for node in comp.nodes:
                    _walk([node])
            else:
                detail = str(
                    getattr(comp, "url", "")
                    or getattr(comp, "file_", "")
                    or getattr(comp, "id", "")
                    or ""
                )
            parts.append(f"{name}:{detail}")

    _walk(chain)
    raw = "\x1f".join(parts)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


def _digest_item_sig(item: dict) -> str:
    """汇总池条目的跨池识别签名。

    入池按目标循环，同一条源消息在每个目标池里是分别入池的（uid 各不相同），
    规则目标变更校对时只按 uid 判重看不出「这是同一条消息」。
    优先用入池时记下的 `msg_id`（同一条事件的所有目标共享），旧数据没有时
    退化为「来源 + 发送者 + 入池时刻 + 内容指纹」——只看时刻会因为同一毫秒内的
    两条消息被误判成一条，加上内容指纹才能区分。"""
    msg_id = str(item.get("msg_id") or "")
    if msg_id:
        return f"m:{msg_id}"
    return "l:" + "|".join((
        str(item.get("source_umo") or ""),
        str(item.get("sender_id") or ""),
        f"{float(item.get('ts') or 0.0):.3f}",
        _digest_chain_sig(item.get("chain") or []),
    ))


def _digest_clear(self) -> int:
    """清空全部汇总池（丢弃攒下的消息），返回丢弃条数。

    正在发送的池（`_digest_inflight`）也一并登记到 `_digest_cleared`：flush 开头
    就取了 items 快照，清空只 `pools.clear()` 拦不住它，会继续把整批发完，用户
    看到「已丢弃 N 条」却仍然收到消息。"""
    pools = _digest_pools(self)
    n = _digest_total_count(self)
    inflight = getattr(self, "_digest_inflight", None)
    cleared = getattr(self, "_digest_cleared", None)
    if not isinstance(cleared, set):
        cleared = self._digest_cleared = set()
    if isinstance(inflight, set):
        cleared.update(inflight)
    for pool in pools.values():
        if not isinstance(pool, dict):
            continue
        for it in pool.get("items") or ():
            if isinstance(it, dict) and it.get("uid"):
                _track_mark(
                    self, f"d:{it['uid']}", status="failed",
                    detail="汇总池已清空，消息被丢弃",
                )
    pools.clear()
    _digest_save(self, force=True)
    _digest_wake_event(self).set()
    return n


def _digest_pool_for_edit(self, pool_key: str) -> dict | None:
    """取一个可编辑的汇总池（不存在返回 None，正在发送中抛 ValueError）。"""
    pool = _digest_pools(self).get(pool_key)
    if not isinstance(pool, dict):
        return None
    inflight = getattr(self, "_digest_inflight", None)
    if isinstance(inflight, set) and pool_key in inflight:
        raise ValueError("该汇总池正在发送中，请稍后再试")
    return pool


def _digest_pool_item_delete(self, pool_key: str, uid: str) -> bool:
    """从汇总池删除一条待发消息（面板操作）；池空了连池一起去掉。"""
    pools = _digest_pools(self)
    pool = _digest_pool_for_edit(self, pool_key)
    if pool is None:
        return False
    items = pool.get("items") or []
    for idx, it in enumerate(items):
        if isinstance(it, dict) and str(it.get("uid") or "") == uid:
            items.pop(idx)
            if not items:
                pools.pop(pool_key, None)
            _digest_save(self, force=True)
            _track_mark(self, f"d:{uid}", status="failed", detail="从面板删除，未发送")
            return True
    return False


def _digest_pool_item_reorder(self, pool_key: str, order: list[str]) -> bool:
    """按拖动后的顺序重排某个汇总池里的待发消息。

    `order` 必须是该池当前条目 uid 的完整排列。`_digest_flush` 会按条目 `ts`
    排序发送，所以这里把原有时间戳按新顺序重新分配（时间戳只用于排序，不展示），
    从而让拖动后的顺序在真正发送时保持。"""
    pool = _digest_pool_for_edit(self, pool_key)
    if pool is None:
        return False
    items = [it for it in (pool.get("items") or ()) if isinstance(it, dict)]
    uids = [str(it.get("uid") or "") for it in items]
    if sorted(order) != sorted(uids):
        raise ValueError("顺序与汇总池内消息不匹配，请刷新后重试")
    by_uid = {str(it.get("uid") or ""): it for it in items}
    new_items = [by_uid[uid] for uid in order]
    timestamps = sorted(float(it.get("ts") or 0.0) for it in new_items)
    for it, ts in zip(new_items, timestamps):
        it["ts"] = ts
    pool["items"] = new_items
    _digest_save(self, force=True)
    return True


def _digest_pool_lines(self) -> list:
    """生成「各汇总池」状态行：规则 / 目标 / 条数 / 距下一轮还有多久。"""
    pools = _digest_pools(self)
    if not pools:
        return ["  （暂无汇总池，规则设置汇总间隔后自动创建）"]
    lines = []
    now = time.time()
    for pool in pools.values():
        if not isinstance(pool, dict):
            continue
        count = len(pool.get("items") or ())
        minutes = max(int(pool.get("interval_minutes") or 0), 1)
        daily_at = str(pool.get("daily_at") or "")
        schedule = f"每天 {daily_at}" if daily_at else f"每 {minutes} 分钟一轮"
        due = float(pool.get("due_at") or 0.0)
        wait = max(due - now, 0.0)
        if wait <= 0:
            wait_txt = "即将发送"
        elif wait < 60:
            wait_txt = f"{int(wait)} 秒后"
        else:
            wait_txt = f"{int(wait // 60)} 分钟后"
        label = pool.get("rule_label") or pool.get("rule_key") or "?"
        target = pool.get("target") or "?"
        keep = pool.get("preserve_forward")
        if not isinstance(keep, bool):
            keep = self._digest_preserve_forward()
        suffix = " | 记录单独发" if keep else ""
        lines.append(f"  {label} → {target} | 攒 {count} 条 | {schedule} | {wait_txt}{suffix}")
    return lines


def _digest_status_text(self) -> str:
    """生成定时汇总完整状态文本（含总开关/默认周期/门槛/提示 + 各汇总池）。

    供 /mf digest status 命令与 LLM 工具复用，避免两处文案漂移。"""
    enabled = bool(self._conf_get("digest_enabled", True))
    default_minutes = int(self._conf_get("default_digest_interval_minutes", 0) or 0)
    total = self._digest_total_count()
    lines = [
        "📋 定时队列池（定时汇总）状态：",
        f"  总开关：{'🟢 已启用' if enabled else '⛔ 已停用'}",
        f"  默认周期：{'⏱' + str(default_minutes) + ' 分钟' if default_minutes > 0 else '关闭'}",
        f"  合并门槛：{self._digest_merge_min_label()}",
        f"  汇总提示：{self._digest_summary_mode_label()}",
        f"  汇总文案：{self._digest_header_template() or '内置「📦 定时汇总 · …」'}",
        f"  记录顶部标题：{self._digest_forward_source() or '协议端默认（群聊的聊天记录）'}",
        f"  记录外部文案：{self._digest_forward_prompt() or '协议端默认（[聊天记录]）'}",
        f"  记录内统一身份：{_digest_identity_label(self)}",
        f"  保留原有聊天记录（全局默认）：{'🟢 开启（记录单独发）' if self._digest_preserve_forward() else '⛔ 关闭（全部合并）'}"
        f"（规则可在面板单独覆盖）",
        f"  待发消息：{total} 条",
    ]
    if not enabled:
        lines.append("  ⛔ 总开关已停用，所有规则按普通流程转发（/mf digest on 恢复）")
    lines.append("\n📋 各汇总池（规则 / 目标 / 攒下的条数 / 下一轮）：")
    lines.extend(self._digest_pool_lines())
    lines.append(
        "\n说明：周期内到达的消息先攒着不发送，到点把攒下的合并成一条聊天记录发出；"
        "规则可设「周期分钟」或「每天 HH:MM」二选一（同时设置以每日定点为准）；"
        "条数少于合并门槛时改为逐条单独发；目标平台不支持合并转发时同样逐条发；"
        "开启「保留原有聊天记录」（全局 digest_preserve_forward，规则可单独覆盖）后，"
        "聊天记录原样单独发，否则作为嵌套记录放进汇总记录里；"
        "开启「汇总同时照常转发」（/mf digest also）后消息会正常转发、汇总到点再发一遍。"
    )
    lines.append(
        "用法：/mf digest interval <分钟> 设全局默认；"
        "/mf digest set <编号> <分钟|inherit> 设规则级周期（0=关闭该规则汇总）；"
        "/mf digest at <编号> <HH:MM|off> 设每天几点汇总；"
        "/mf digest also <编号> <on|off> 汇总同时是否照常转发；"
        "/mf digest types <编号> <类型...|all> 设哪些类型进池（其余直接发）；"
        "/mf digest summary <inside|separate|off> 设汇总提示位置"
    )
    return "\n".join(lines)


async def _digest_worker(self) -> None:
    """后台汇总 worker：到点把池子发出去。

    每轮扫一遍全部池子，把到点的交给 `_digest_flush` 异步执行（一个池子慢不拖住其他池子）；
    一个池子同一时刻只允许一个 flush 在跑，避免同一批消息被并发发两遍。"""
    while True:
        try:
            if getattr(self, "_digest_paused", False):
                await asyncio.sleep(0.5)
                continue
            if getattr(self, "_digest_dirty", False):
                # 入池时被节流掉的落盘，趁这一轮补上（写盘失败已在 _digest_save 里记日志）
                _digest_save(self, force=True)
            now = time.time()
            dispatched = False
            next_due: float | None = None
            inflight = getattr(self, "_digest_inflight", None)
            if not isinstance(inflight, set):
                inflight = set()
                self._digest_inflight = inflight
            for key in list(_digest_pools(self).keys()):
                pool = _digest_pools(self).get(key)
                if not isinstance(pool, dict):
                    continue
                if not pool.get("items"):
                    _digest_pools(self).pop(key, None)
                    continue
                if key in inflight:
                    continue
                due = float(pool.get("due_at") or 0.0)
                if due > now:
                    next_due = due if next_due is None else min(next_due, due)
                    continue
                inflight.add(key)
                task = asyncio.create_task(_digest_flush_guarded(self, key))
                # 完成后必须唤醒：flush 常把 due_at 推到下一个周期（或失败留了重试），
                # 而本轮 scan 已经跳过 in-flight 池、睡眠 deadline 里也不含它，
                # 不唤醒的话下一轮要么等新消息、要么一直睡到旧 deadline
                task.add_done_callback(lambda t, k=key: _digest_on_flush_done(self, k))
                dispatched = True
            if dispatched:
                await asyncio.sleep(0)
                continue
            wake = _digest_wake_event(self)
            wake.clear()
            if next_due is None:
                await wake.wait()
            else:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=max(0.0, next_due - time.time()))
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 定时汇总 worker 异常，已恢复继续运行: {e!r}")
            await asyncio.sleep(1)


def _digest_on_flush_done(self, key: str) -> None:
    """某个池子的后台 flush 结束：移出在途集合并立刻唤醒 worker 重算到期时刻。"""
    inflight = getattr(self, "_digest_inflight", None)
    if isinstance(inflight, set):
        inflight.discard(key)
    _digest_wake_event(self).set()


async def _digest_flush_guarded(self, key: str) -> bool:
    """flush 的兜底包装：任何异常都只记日志，不让 worker 或事件循环崩掉。"""
    try:
        return await _digest_flush(self, key)
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 定时汇总发送异常: {e}")
        return False


async def _digest_flush(self, key: str) -> bool:
    """到点发送一个汇总池：够门槛就合并成一条聊天记录，不够就逐条单独发。

    单独发只发生在「共存」模式下（池子记录了规则的 `digest_also_send`）：没开共存时
    池内内容只以汇总记录形式出现——合并失败整批留池重试，不够门槛也照样合并成记录。
    开启 `digest_preserve_forward` 时，本身是聊天记录的条目原样单独发、不塞进汇总
    记录，其余普通消息仍按门槛合并（记录套记录在部分协议端显示 / 展开都更差）。
    每日定点池（`daily_at` 非空）本轮发完后把 `due_at` 顺延到下一次该时刻，
    周期池则从发送时刻起再等一个周期。
    返回是否把本轮攒下的消息全部发出去（失败的消息留在池里，下一轮重试）。"""
    pools = _digest_pools(self)
    pool = pools.get(key)
    if not isinstance(pool, dict):
        return True
    cleared = getattr(self, "_digest_cleared", None)
    if isinstance(cleared, set) and key in cleared:
        # 本轮期间用户执行了 /mf digest clear：这批已被丢弃，一条都不再发
        cleared.discard(key)
        return True
    raw_items = [it for it in (pool.get("items") or ()) if isinstance(it, dict)]
    items = [it for it in raw_items if it.get("chain")]
    stale = len(raw_items) - len(items)
    if stale:
        # 内容为空的条目发不出去也删不掉，会永久占着池子（且永远不计入 sent）
        logger.warning(
            f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总池有 {stale} 条内容为空，已丢弃"
        )
        pool["items"] = items
    if not items:
        pools.pop(key, None)
        _digest_save(self, force=True)
        return True
    items.sort(key=lambda it: it.get("ts") or 0.0)
    target = str(pool.get("target") or "")
    minutes = max(int(pool.get("interval_minutes") or 0), 1)
    daily_at = str(pool.get("daily_at") or "")
    min_count = self._digest_merge_min_count()
    merge_supported = self._target_platform_type(target) in _NODES_TARGET_PLATFORMS
    sent: set[str] = set()
    preserved: list = []
    merge_items = items
    # 这个池子的内容「能不能单发」：只有开了「汇总的同时照常转发」才可以。
    # 关闭（默认）时池里攒下的消息按规则只该以汇总形式出现，失败就整批留在池里等
    # 下一轮，绝不拆成一条条发进群里（用户看到的就是单图/单条刷屏）。
    allow_single = bool(pool.get("also_send"))
    preserve = pool.get("preserve_forward")
    if not isinstance(preserve, bool):
        preserve = self._digest_preserve_forward()
    if preserve and merge_supported and allow_single:
        preserved = [it for it in items if _digest_is_forward_item(it.get("chain") or ())]
        if preserved:
            kept = {it.get("uid") for it in preserved}
            merge_items = [it for it in items if it.get("uid") not in kept]
    if preserved:
        logger.info(
            f"ℹ️ [astrbot_plugin_msg_forward_cc] 定时汇总保留 {len(preserved)} 条原有聊天记录"
            f"（原样单独发送），其余 {len(merge_items)} 条照常合并 → {target}"
        )
        # 记录先发：合并把剩余消息聚成一条，本来就还原不了它们与记录的真实交错顺序
        sent |= await _digest_send_individually(
            self, pool, preserved, note="定时汇总（保留原有聊天记录）",
        )
    if merge_items and merge_supported and len(merge_items) >= min_count:
        merged = await _digest_send_merged(
            self, pool, merge_items, minutes,
            rule_label=pool.get("rule_name") or pool.get("rule_label", ""),
            daily_at=daily_at,
        )
        sent |= merged
        rest = [it for it in merge_items if it.get("uid") not in merged]
        if rest:
            if allow_single:
                # 共存模式：用户本来就允许这些内容单独出现，失败时退回逐条补发
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总合并发送未完成，"
                    f"剩余 {len(rest)} 条改为逐条单独发送（共存模式）→ {target}"
                )
                sent |= await _digest_send_individually(self, pool, rest)
            else:
                # 未开共存：整批留在池里等下一轮，绝不拆成单条发
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总合并发送未完成，剩余 "
                    f"{len(rest)} 条留在池里下一轮重试（未开「汇总同时照常转发」，不拆单发）→ {target}"
                )
    elif merge_items:
        if allow_single:
            if not merge_supported and len(items) >= min_count:
                logger.info(
                    f"ℹ️ [astrbot_plugin_msg_forward_cc] 目标平台不支持合并转发，"
                    f"{len(items)} 条按时逐条单独发送 → {target}"
                )
            sent |= await _digest_send_individually(self, pool, merge_items)
        elif merge_supported:
            # 未开共存、条数不够合并门槛：也合并成一条记录发出（汇总提示 + 这一条内容），
            # 只有一张图时效果就是「顶部提示 + 一张图」，既不单发刷屏也不丢内容
            logger.info(
                f"ℹ️ [astrbot_plugin_msg_forward_cc] 未达合并门槛（{len(merge_items)} 条），"
                f"按汇总记录发出（汇总提示 + 原内容）→ {target}"
            )
            sent |= await _digest_send_merged(
                self, pool, list(merge_items), minutes,
                rule_label=pool.get("rule_name") or pool.get("rule_label", ""),
                daily_at=daily_at,
            )
        else:
            # 目标平台不支持合并转发且未开共存：只能逐条发，至少保证内容送达
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 目标平台不支持合并转发，未开「汇总同时"
                f"照常转发」无法打包，{len(merge_items)} 条按原样逐条发出 → {target}"
            )
            sent |= await _digest_send_individually(self, pool, merge_items)
    ok = len(sent) >= len(items)
    remaining = [it for it in (pool.get("items") or ())
                 if isinstance(it, dict) and it.get("uid") not in sent]
    pool["items"] = remaining
    if remaining:
        # 有消息没发出去：短间隔重试（最多 _DIGEST_RETRY_MAX 轮，之后回到正常周期），
        # 否则每日定点池一次失败就要等一整天
        retry = int(pool.get("retry_count") or 0) + 1
        pool["retry_count"] = retry
        if retry <= _DIGEST_RETRY_MAX:
            pool["due_at"] = time.time() + _DIGEST_RETRY_DELAY
    if not remaining:
        pools.pop(key, None)
    if not ok:
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 定时汇总有 {len(items) - len(sent)} 条消息发送失败，"
            f"已保留到下一轮重试 → {target}"
        )
    if remaining:
        # 短重试期间 due_at 已按重试间隔排好，不用（也不能）覆盖成周期时刻
        if int(pool.get("retry_count") or 0) <= _DIGEST_RETRY_MAX:
            _digest_save(self, force=True)
            return ok
    pool["retry_count"] = 0
    # 新一轮周期：汇总头重新计一次
    pool.pop("summary_sent", None)
    next_due = self._digest_next_daily_ts(daily_at) if daily_at else 0.0
    pool["due_at"] = next_due or time.time() + minutes * 60
    _digest_save(self, force=True)
    return ok


async def _digest_send_merged(self, pool: dict, items: list, interval_minutes: int,
                              rule_label: str = "", daily_at: str = "") -> set[str]:
    """把一批消息合并成合并转发（聊天记录）发出去，返回成功发出的消息 uid 集合。

    节点数超过 `_DIGEST_MAX_NODES` 时拆成多条记录依次发（协议端对单条记录条数有限制），
    拆出来的每一批都带同样的汇总头与「第 i/n 部分」。

    记录用 `_ForwardNodes` 而不是 AstrBot 内置的 `Nodes`：内置序列化把节点内的嵌套
    聊天记录写成 `{"messages": [...]}`（没有 `type` 的消息段），协议端会拒收整条记录，
    这条路径也就永远合并不成功。

    汇总提示的位置由 `digest_summary_mode` 决定（`_digest_summary_mode`）：
    inside（默认）= 作为记录内部的第一个节点，不额外占一条消息；separate = 单独先发
    一条（此时头与记录分开发，记录重试不会重复发头）；off = 不发提示。文案可用
    `digest_header_template` 完全自定义，模板填 off 时等同不发这一行。

    卡片内部顶部标题（`digest_forward_source`）、气泡外部文案（`digest_forward_prompt`）
    与所有节点的统一昵称 / QQ 号（`digest_forward_nickname` / `digest_forward_uin`）
    也只在此处生效（即只影响定时汇总的合并记录）。"""
    target = str(pool.get("target") or "")
    sent: set[str] = set()
    summary_mode = self._digest_summary_mode()
    # 同一轮重试（失败后 5 分钟再试）不再重发「单独一条」的汇总头：
    # 记录本身重试时用户已经看到过头，重复发只会刷屏
    summary_already_sent = bool(pool.get("summary_sent"))
    # 模板显式关掉（off / -）时等同「不显示汇总提示」，既不占节点位也不单独发
    header_enabled = summary_mode != "off" and not self._digest_header_disabled()
    # 统一身份：昵称 / QQ 号任一非空即覆盖，空的那项沿用原发送者（QQ 号决定头像）
    nick_override, uin_override = self._digest_forward_identity()
    override_uin = _digest_node_uin(uin_override) if uin_override else ""
    # 汇总提示内部化时占一个节点位，单条记录的节点数上限相应减一
    max_items = (
        _DIGEST_MAX_NODES - 1
        if summary_mode == "inside" and header_enabled
        else _DIGEST_MAX_NODES
    )
    chunks = [items[i:i + max(max_items, 1)] for i in range(0, len(items), max(max_items, 1))]
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        nodes = []
        for it in chunk:
            chain = it.get("chain") or []
            if not chain:
                continue
            nodes.append(Node(
                content=chain,
                name=nick_override or str(it.get("sender_name") or ""),
                uin=override_uin or _digest_node_uin(str(it.get("sender_id") or "")),
            ))
        if not nodes:
            sent.update(it.get("uid") for it in chunk)
            continue
        summary = (
            _digest_summary_text(
                self, chunk, interval_minutes, rule_label=rule_label,
                part=(index, total) if total > 1 else None, daily_at=daily_at,
            )
            if header_enabled
            else ""
        )
        if summary and summary_mode == "inside":
            # 提示作为记录内部第一个节点：不多发一条消息，但点开记录能看到汇总范围
            nodes = [Node(
                content=[Plain(text=summary)],
                name=nick_override or "定时汇总",
                uin=override_uin or "0",
            )] + nodes
        elif summary and summary_mode == "separate":
            if summary_already_sent:
                summary = ""
            elif await _digest_send_chain(
                self, target, [Plain(text=summary)],
                note=f"定时汇总（{len(chunk)} 条合并记录的汇总头）",
            ):
                pool["summary_sent"] = True
            else:
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总头发送失败，"
                    f"继续发送合并记录 → {target}"
                )
        record = _ForwardNodes(
            nodes,
            card_preview_mode=self._card_preview_mode(),
            forward_source=self._digest_forward_source(),
            forward_prompt=self._digest_forward_prompt(),
        )
        ok = await _digest_send_chain(
            self, target, [record],
            note=f"定时汇总（{len(chunk)} 条合并记录）",
        )
        pool_label = str(pool.get("rule_label") or "")
        pool_name = str(pool.get("rule_name") or "")
        digest_batch = f"db-{secrets.token_hex(6)}"
        for it in chunk:
            item_uid = str(it.get("uid") or "")
            _track_forward(
                self, key=f"d:{item_uid}" if item_uid else "",
                status="sent" if ok else "failed", via="digest",
                summary=_chain_summary(it.get("chain") or []), media=_chain_media(it.get("chain") or []),
                chat_preview=_forward_record_preview(self, it.get("chain") or []),
                source=str(it.get("source_umo") or ""), target=target,
                trace_id=str(it.get("msg_id") or ""),
                rule_key=str(pool.get("rule_key") or ""),
                rule_label=pool_label, rule_name=pool_name,
                digest_batch=digest_batch,
                detail=(
                    f"随定时汇总记录发出（本批 {len(chunk)} 条）"
                    if ok else "合并记录发送失败（保留在池中重试）"
                ),
            )
        if not ok:
            break
        sent.update(it.get("uid") for it in chunk)
    return sent


async def _digest_send_individually(self, pool: dict, items: list, *,
                                    note: str = "定时汇总（逐条）") -> set[str]:
    """把一批消息按原样逐条单独发出去（各自带自己的来源信息头），返回成功集合。

    `note` 只用于发送失败的日志，区分「逐条兜底」与「保留原有聊天记录」两条路径。"""
    target = str(pool.get("target") or "")
    sent: set[str] = set()
    for it in items:
        chain = list(it.get("chain") or [])
        header = str(it.get("header_text") or "")
        if header and _digest_is_forward_item(chain):
            # 来源头与记录分开发：协议端对含记录的链逐段发送，头先发出去、记录再失败时，
            # 重试整条链会把同一个头再发一遍；头单独发失败就丢掉（记录本身更重要）
            if not await _digest_send_chain(
                self, target, [Plain(text=header)], note=f"{note}（来源头）",
            ):
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总来源头发送失败，"
                    f"继续发送聊天记录 → {target}"
                )
            header = ""
        if header:
            chain = [Plain(text=header)] + chain
        if not chain:
            sent.add(it.get("uid"))
            continue
        ok = await _digest_send_chain(self, target, chain, note=note)
        item_uid = str(it.get("uid") or "")
        _track_forward(
            self, key=f"d:{item_uid}" if item_uid else "",
            status="sent" if ok else "failed", via="digest",
            summary=_chain_summary(it.get("chain") or []), media=_chain_media(it.get("chain") or []),
            chat_preview=_forward_record_preview(self, it.get("chain") or []),
            source=str(it.get("source_umo") or ""), target=target,
            trace_id=str(it.get("msg_id") or ""),
            rule_key=str(pool.get("rule_key") or ""),
            rule_label=str(pool.get("rule_label") or ""),
            rule_name=str(pool.get("rule_name") or ""),
            detail="" if ok else "发送失败（保留在池中重试）",
        )
        if ok:
            sent.add(it.get("uid"))
        # 逐条发送之间让出事件循环，避免一次性灌满协议端
        await asyncio.sleep(0)
    return sent


async def _digest_send_chain(self, target: str, chain: list, *, note: str = "") -> bool:
    """发送一条消息链：先注册文件服务 URL 直接发，失败后重新本地化媒体再重试一次。

    与队列发送相比少了「远程 URL 兜底」那层：池子里的媒体在入池时已按策略本地化，
    真发不出去（协议端拒绝 / 会话失效）时重试一次即可，留到下一轮也不会更好。"""
    if not chain:
        return True
    try:
        outgoing = await _prepare_chain_for_media_urls(chain)
        await self.context.send_message(target, MessageEventResult(chain=outgoing))
        return True
    except ValueError as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 不合法的 session 字符串，{note}发送失败: {e}")
        return False
    except Exception as e:
        logger.warning(
            f"⚠️ [astrbot_plugin_msg_forward_cc] {note}首次发送失败（{e}），重新本地化媒体后重试"
        )
    try:
        localized = await _prepare_chain_for_queue(chain)
        localized = await _prepare_chain_for_media_urls(localized)
        await self.context.send_message(target, MessageEventResult(chain=localized))
        return True
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] {note}发送失败: {e}")
        return False


async def _digest_flush_all(self) -> tuple[int, int]:
    """立刻发送全部汇总池（/mf digest flush），返回 (已发送的池数, 因正在发送而跳过的池数)。

    与后台 worker 共用同一个「在途」集合：某个池子正在发时命令侧跳过它，
    避免同一批消息被 worker 与命令各发一遍。"""
    inflight = getattr(self, "_digest_inflight", None)
    if not isinstance(inflight, set):
        inflight = set()
        self._digest_inflight = inflight
    keys = list(_digest_pools(self).keys())
    done = 0
    skipped = 0
    for key in keys:
        if key in inflight:
            skipped += 1
            continue
        inflight.add(key)
        try:
            await _digest_flush(self, key)
            done += 1
        finally:
            inflight.discard(key)
    return done, skipped
