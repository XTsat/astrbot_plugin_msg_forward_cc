import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from astrbot.api import logger
from astrbot.core.message.components import Node, Nodes, Plain
from astrbot.core.message.message_event_result import MessageEventResult

from ..domain.constants import (
    _QUEUE_FLUSH_CONFIRM_WINDOW,
    _SEND_TIMEOUT_MAX_RETRIES,
    _SEND_TIMEOUT_RETRY_DELAY,
)
from .serialize import _deserialize_chain, _serialize_chain
from .tracker import (
    _chain_media,
    _chain_summary,
    _forward_record_preview,
    _rule_label_for_key,
    _track_forward,
    _track_mark,
)
from .forward import _expand_forward_components, _native_forward_message_id, _onebot_bot_of
from ..utils.media import _get_media_cache_dir, _local_media_path_of, _prepare_chain_fallback, _prepare_chain_for_forward, _prepare_chain_for_media_urls
from .chain import _sanitize_at_chain_for_target, _textify_at_chain
from ..utils.jsonio import load_json, save_json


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


class _PacedQueue(asyncio.Queue):
    """发送队列桶：普通 asyncio.Queue，额外提供队首条目的计划发送时刻。

    per_message 节奏模式给每条消息记一个「计划发送时刻」：队列空闲满一个间隔时取到达
    时刻（直接发），否则取「上一条的计划时刻 + 间隔」。worker 需要在不取走条目的前提下
    知道队首什么时候到点，故提供只读的 head_due()。时刻入队时定下来，之后重建 / 发送
    耗时多久都不改它；重启恢复的条目记 0（立即可发）。
    """

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        # 本桶最后一批的计划发送时刻（per_message 累加用；0 = 还没排过）
        self.last_due: float = 0.0
        # 最后一批的批次标识（同一条源消息的多个目标共享同一个计划时刻）
        self.last_batch: str = ""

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

    def head_batch(self) -> str:
        """队首条目的批次标识（空串表示这条自己单独成批）。"""
        items = getattr(self, "_queue", None)
        if not items:
            return ""
        try:
            return str((items[0] or {}).get("batch") or "")
        except AttributeError:
            return ""

    def pop_batch(self) -> list[dict]:
        """取出队首所属批次的全部条目（同一条源消息的全部目标），按入队顺序返回。

        批次标识为空时只取队首一条（旧行为：每条各自限速）。同批条目之间可能被
        其他消息的入队插进来（目标循环里有 await），因此按标识筛选而不是只看队首；
        取出顺序仍保持队列顺序，保证目标发送顺序与规则里的配置顺序一致。"""
        items = getattr(self, "_queue", None)
        if not items:
            return []
        batch = self.head_batch()
        if not batch:
            try:
                return [self.get_nowait()]
            except asyncio.QueueEmpty:
                return []
        picked: list[dict] = []
        for idx in range(len(items) - 1, -1, -1):
            item = items[idx] or {}
            if str(item.get("batch") or "") == batch:
                picked.append(item)
                del items[idx]
        picked.reverse()
        # 与 put_nowait 的计数配平（本模块不使用 join()，仅为保持内部计数一致）
        for _ in picked:
            self.task_done()
        return picked


def _remove_media_files(paths) -> int:
    """删除给定的媒体缓存文件，返回实际删除数（不存在的跳过）。

    只允许删媒体缓存目录内的文件：调用方传进来的路径可能来自旧配置或
    外部拼装，越界路径一律跳过，避免误删。"""
    if not paths:
        return 0
    try:
        cache_root = _get_media_cache_dir().resolve()
    except OSError:
        return 0
    deleted = 0
    for raw in set(paths):
        try:
            path = Path(raw).resolve()
            path.relative_to(cache_root)
        except (OSError, ValueError):
            continue
        try:
            if path.is_file():
                path.unlink()
                deleted += 1
        except OSError:
            continue
    return deleted


def _clear_media_cache(self) -> int | None:
    """清空媒体缓存目录（AstrBot data 目录下 media/）下的所有文件。

    返回删除的文件数；目录不存在时返回 None（表示无缓存可清理）。
    注意：该目录**与定时汇总池共用**，`/mf queue clear` 不能调它——那边只删
    队列条目自己引用的文件（`_remove_media_files`）。这里只供启动清理使用。"""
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


def _queue_global_max(self) -> int:
    """全局发送队列总上限（所有规则合计积压条数），0=不限制。"""
    try:
        return max(int(self._conf_get("queue_max_size", 0) or 0), 0)
    except (TypeError, ValueError):
        return 0


def _queue_due_at(self, bucket_key: str, q) -> float:
    """某队列桶队首条目的可发送时刻（单调时钟，0 表示立即可发）。

    per_message 只看条目自身的计划时刻（到达 + 间隔；重启恢复的条目记 0＝立即可发），
    不跟上一条是否发完 / 是否过了间隔挂钩；其余模式用桶级 _rule_next_send
    （上一条开始 / 完成时间 + 间隔），没有记录就是 0＝立即可发。"""
    if getattr(self, "_queue_flush_force", False):
        # 「立即排空」期间忽略一切间隔节流：flush 就是要绕过节奏模式一次发完积压
        return 0.0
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


def _queue_status_text(self) -> str:
    """生成发送队列完整状态文本（含总开关/发送状态/配置 + 各规则队列表格）。

    供 /mf queue status 命令与 LLM 工具 msg_forward 复用，避免两处文案漂移。"""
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
        f"  发送状态：{'⏸️ 已暂停（积压暂不发出，/mf queue resume 恢复）' if self._queue_paused else '▶️ 正常发送'}",
        f"  默认间隔：{'⏳' + str(default_qi) + 's' if default_qi > 0 else '关闭'}",
        f"  队列总上限：{'无限制' if max_size <= 0 else str(max_size) + ' 条'}",
        f"  媒体本地化：{self._queue_localize_label()}",
        f"  节奏模式：{self._queue_pacing_label()}",
        f"  多目标同批发送：{self._queue_batch_label()}",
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
    return "\n".join(lines)


def _queue_flush_needs_confirm(self) -> bool:
    """发送队列「立即排空」是否需要二次确认：定时汇总（队列池）已启用时为 True。

    「发送队列」与「定时汇总池」都常被口语称作「队列」，开启汇总后直接排空发送队列
    容易误把普通积压一次性刷出去，因此要求先确认一次再发。"""
    try:
        return self._conf_bool("digest_enabled", True)
    except Exception:
        return True


def _queue_flush_should_execute(self) -> bool:
    """发送队列立即排空的「二次发送确认」闸。

    返回 True 表示本次可以执行；False 表示这是第一遍，已登记待确认，调用方应提示
    用户再发一次（或再调用一次）。是否需要确认由 _queue_flush_needs_confirm 决定
    （定时汇总/队列池已开启时）。待确认状态在 _QUEUE_FLUSH_CONFIRM_WINDOW 秒内有效，
    超时后按第一遍重新计。"""
    if not self._queue_flush_needs_confirm():
        return True
    pending_at = getattr(self, "_queue_flush_pending_at", None)
    if (
        pending_at is not None
        and (time.monotonic() - pending_at) <= _QUEUE_FLUSH_CONFIRM_WINDOW
    ):
        self._queue_flush_pending_at = None
        return True
    self._queue_flush_pending_at = time.monotonic()
    return False


def _start_queue_flush(self) -> int:
    """触发「立即排空」：绕过队列间隔节流，让 worker 尽快把当前积压逐条全部发出。

    只负责点火与返回当前积压条数，不阻塞等待发送完成（媒体下载/发送可能较慢，
    LLM 工具有 30s 调用超时，不能同步等）。真正排空由 _queue_flush_guard 收尾：
    队列空了就把 _queue_flush_force 复位，恢复正常节奏模式。
    返回触发时的积压条数（0 表示无需排空）。"""
    n = self._queue_total_size()
    if n <= 0:
        return 0
    # 一旦真正执行，待确认状态即作废（避免下次误沿用）
    self._queue_flush_pending_at = None
    # flush 的语义是「现在就把这些发出去」，暂停中则顺带解除暂停
    if self._queue_paused:
        self._queue_paused = False
    self._queue_flush_force = True
    # 只对「触发时已在队列里的条目」放行、也只等这些发完：否则持续流量下队列永远不空，
    # 释放条件永远不成立，所有新消息会一直绕过间隔（最长拖到 10 分钟兜底）
    snapshot = set(getattr(self, "_queue_flush_uids", set()) or set())
    for q in self._rule_queues.values():
        for item in list(getattr(q, "_queue", []) or []):
            if isinstance(item, dict) and item.get("uid"):
                snapshot.add(item["uid"])
    self._queue_flush_uids = snapshot
    # 清掉已有的桶级下次发送时刻，避免首次派发仍被旧时刻挡住
    for k in list(self._rule_next_send.keys()):
        self._rule_next_send[k] = 0.0
    self._queue_wake.set()
    # 上一次 guard 若还在跑（还没排空完就又 flush），让它继续跑即可，不重复起任务
    task = getattr(self, "_queue_flush_guard_task", None)
    if task is None or task.done():
        self._queue_flush_guard_task = asyncio.create_task(self._queue_flush_guard())
    return n


async def _queue_send_head_now(self, rule_key: str = "") -> int:
    """手动发送队列里的第一条消息（按规则桶或全局队首），返回发送后剩余积压条数。

    与「全部发送 / 立即排空」不同：只取走一条消息并立即发送（不受队列间隔与暂停限制），
    连续点击会逐条发出；该规则桶还有在途发送时，新取出的这条会等前一批结束再发以保序。
    队列为空返回 -1。"""
    queues = getattr(self, "_rule_queues", {}) or {}
    bucket_key = ""
    item = None
    if rule_key:
        q = queues.get(rule_key)
        if q is not None and not q.empty():
            try:
                candidate = q.get_nowait()
            except asyncio.QueueEmpty:
                candidate = None
            if isinstance(candidate, dict):
                bucket_key, item = rule_key, candidate
    else:
        for key, q in queues.items():
            if q is None or q.empty():
                continue
            try:
                candidate = q.get_nowait()
            except asyncio.QueueEmpty:
                continue
            if isinstance(candidate, dict):
                bucket_key, item = key, candidate
                break
    if item is None:
        return -1
    self._dec_queue_count(item.get("rule_key") or bucket_key)
    remaining = self._queue_total_size()
    task = asyncio.create_task(self._send_queue_single_item(bucket_key, item))
    self._queue_tasks.setdefault(bucket_key, set()).add(task)
    task.add_done_callback(lambda t, k=bucket_key: self._forget_queue_task(k, t))
    self._queue_wake.set()
    return remaining


async def _send_queue_single_item(self, bucket_key: str, item: dict) -> None:
    """发送手动取出的一条队列消息；等待同桶在途批次结束后再发，保证桶内顺序。"""
    current = asyncio.current_task()
    try:
        while any(
            t is not current and not t.done()
            for t in self._queue_tasks.get(bucket_key, ())
        ):
            await asyncio.sleep(0.05)
        await self._send_queue_batch(
            bucket_key, [item], time.monotonic(),
            epoch=int(getattr(self, "_queue_epoch", 0) or 0),
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列单条发送异常: {e!r}")


async def _queue_flush_guard(self) -> None:
    """等发送队列彻底排空后复位 _queue_flush_force，让队列恢复正常间隔节奏。

    最长等待 10 分钟：万一某条消息卡死，不能让它把 force 永久挂着（否则之后
    所有新消息都会绕过间隔节流）。"""
    deadline = time.monotonic() + 600
    try:
        while self._flush_snapshot_pending() or any(
            self._has_live_queue_task(k) for k in list(self._rule_queues.keys())
        ):
            if time.monotonic() > deadline:
                logger.warning(
                    "[astrbot_plugin_msg_forward_cc] 发送队列立即排空超时（10 分钟），"
                    "提前恢复间隔节奏"
                )
                break
            await asyncio.sleep(0.2)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 队列立即排空收尾异常: {e!r}"
        )
    finally:
        self._queue_flush_force = False
        self._queue_flush_uids = set()
        self._queue_wake.set()
        logger.info("✅ [astrbot_plugin_msg_forward_cc] 发送队列立即排空已完成")


def _media_files_of_chain(chain, out: set) -> None:
    """收集链中媒体组件引用的本地缓存文件（含合并转发节点内媒体）。"""
    for comp in chain or ():
        path = _local_media_path_of(comp)
        if path:
            out.add(path)
        if isinstance(comp, (Node, Nodes)):
            if isinstance(comp, Node):
                _media_files_of_chain(comp.content or [], out)
            else:
                for node in comp.nodes:
                    _media_files_of_chain(node.content or [], out)


def _queue_media_files(self, *, exclude_uid: str = "") -> set[str]:
    """收集发送队列条目引用的本地媒体缓存文件（可排除某一条待删条目）。"""
    files: set[str] = set()
    for q in getattr(self, "_rule_queues", {}).values():
        for item in list(getattr(q, "_queue", []) or []):
            if not isinstance(item, dict):
                continue
            if exclude_uid and str(item.get("uid") or "") == exclude_uid:
                continue
            _media_files_of_chain(item.get("sanitized_chain") or [], files)
            _media_files_of_chain(item.get("card_rebuilt_chain") or [], files)
            result = item.get("result")
            _media_files_of_chain(getattr(result, "chain", None) or [], files)
    return files


def _digest_pool_media_files(self) -> set[str]:
    """收集定时汇总池仍在引用的本地媒体缓存文件。

    「汇总的同时照常转发」时队列条目与汇总池共用同一份本地化链（避免同一批媒体
    下载两遍），队列条目被删除 / 清空时这些文件仍归池子所有，不能一起删掉——否则
    池子到点发送时只剩「源文件不可达」占位，且每轮重试都会失败。"""
    files: set[str] = set()
    pools = getattr(self, "_digest_pool_store", None)
    if isinstance(pools, dict):
        for pool in pools.values():
            if not isinstance(pool, dict):
                continue
            for item in pool.get("items") or ():
                if isinstance(item, dict):
                    _media_files_of_chain(item.get("chain") or [], files)
    return files


def _flush_snapshot_pending(self) -> bool:
    """「立即排空」触发时快照的条目是否还有没发出去的。

    只看快照而不是「队列是否空」：flush 期间新入队的消息不该延长不限速窗口。"""
    uids = getattr(self, "_queue_flush_uids", None)
    if not uids:
        return False
    alive = set()
    for q in self._rule_queues.values():
        for item in list(getattr(q, "_queue", []) or []):
            if isinstance(item, dict):
                alive.add(item.get("uid"))
    return bool(set(uids) & alive)


def _clear_queue_now(self) -> tuple[int, int | None]:
    """清空发送队列全部积压并清理媒体缓存。

    返回 (丢弃条数, 删除的缓存文件数或 None)。供 /mf queue clear 与 LLM 工具复用。
    先取消在途发送，避免清空后旧条目又被发出。

    媒体缓存目录与**定时汇总池**共用，所以这里只删除**队列条目自己引用**的文件，
    不能整目录清空——否则清一次发送队列会把汇总池里攒着的媒体一起删掉，
    池子到点时全部变成「源文件不可达」占位。"""
    n = self._queue_total_size()
    queued_files: set[str] = set()
    for q in self._rule_queues.values():
        for item in list(getattr(q, "_queue", []) or []):
            if not isinstance(item, dict):
                continue
            if item.get("uid"):
                _track_mark(
                    self, f"q:{item['uid']}", status="failed",
                    detail="发送队列已清空，消息被丢弃",
                )
            _media_files_of_chain(item.get("sanitized_chain") or [], queued_files)
            _media_files_of_chain(item.get("card_rebuilt_chain") or [], queued_files)
            result = item.get("result")
            _media_files_of_chain(getattr(result, "chain", None) or [], queued_files)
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
    # （epoch 自增：被 cancel 的批次 finally 之后才跑，靠它判断自己属于上一代、不要回写）
    self._queue_epoch = int(getattr(self, "_queue_epoch", 0) or 0) + 1
    self._queue_rule_counts = {}
    self._rule_next_send.clear()
    # 唤醒 worker 及时重算（它可能正睡在某规则的等待时刻上）
    self._queue_wake.set()
    # 同步清空磁盘持久化队列（用户显式清空，连损坏文件也一并覆盖掉）
    try:
        self._queue_persist_blocked = False
        self._save_persisted_queue([])
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 清空持久化队列失败：{e}")
    # 汇总池与队列可能共用同一批本地化媒体（「汇总的同时照常转发」时直接复用那条
    # 链），这些文件还归池子所有，清队列时不能跟着删掉
    shared_with_pool = _digest_pool_media_files(self)
    cache_deleted = _remove_media_files(queued_files - shared_with_pool)
    return n, cache_deleted


def _enqueue_send(self, target: str, result: MessageEventResult, interval: int,
                  sanitized_chain, header_text: str, has_media: bool,
                  use_proxy: bool, proxy_url, rule_key: str = "", rule_label: str = "",
                  rule_name: str = "", source_umo: str = "", trace_id: str = "",
                  native_forward: dict | None = None,
                  card_rebuilt_chain: list | None = None,
                  arrived_at: float | None = None, batch: str = ""):
    """把一次转发任务加入发送队列，交由后台 worker 按间隔依次发送。

    同时保存兜底所需的信息，供发送失败时在 worker 内本地化媒体后重试。
    入队前依次检查两级上限，任一达到即拒绝入队并记录错误：
      1. 全局 queue_max_size —— 所有规则合计的队列总上限；
      2. 规则级 queue_max_size —— 本规则在队列中的独立积压上限（按 rule_key 归集）。

    `batch` 是同一条源消息发往多个目标时共用的批次标识（`queue_batch_targets` 关闭
    时忽略）：同批条目算一次发送节拍——worker 到点后把整批连续发出，间隔只在批与批
    （下一条源消息）之间生效，3 个目标不再分别等 90s / 180s / 270s。

    per_message 节奏模式下每批的「计划发送时刻」：队列空闲满一个间隔时取到达时刻
    （直接发），否则 = max(到达时刻, 上一批计划时刻 + 间隔)；同批各目标共用这一时刻。
    计划时刻入队时算好，之后重建 / 发送耗时多久都不改。arrived_at 缺省时退回入队时刻。
    入队后同步持久化到磁盘（queue.json），重启/重载后由 initialize 恢复。"""
    global_max = self._queue_global_max()
    if global_max > 0 and self._queue_total_size() >= global_max:
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 发送队列已满（总上限 {global_max} 条），本条消息被丢弃 → {target}。"
            f"请调大 queue_max_size 或降低发送频率。"
        )
        _track_forward(
            self, status="failed", via="queue",
            summary=_chain_summary(getattr(result, "chain", None) or sanitized_chain), media=_chain_media(getattr(result, "chain", None) or sanitized_chain),
            chat_preview=_forward_record_preview(self, getattr(result, "chain", None) or sanitized_chain),
            source=source_umo, target=target, trace_id=trace_id, rule_key=rule_key, rule_label=rule_label, rule_name=rule_name,
            detail="发送队列已满（总上限），消息被丢弃",
        )
        return
    rule_max = self._rule_queue_max_size_for_key(rule_key)
    if rule_max > 0:
        used = self._queued_count_for_rule(rule_key)
        if used >= rule_max:
            label = f"（{rule_label}）" if rule_label else ""
            logger.error(
                f"❌ [astrbot_plugin_msg_forward_cc] 规则队列已满{label}（上限 {rule_max} 条，已积压 {used} 条），"
                f"本条消息被丢弃 → {target}。请调大该规则的 queue_max_size 或降低发送频率。"
            )
            _track_forward(
                self, status="failed", via="queue",
                summary=_chain_summary(getattr(result, "chain", None) or sanitized_chain), media=_chain_media(getattr(result, "chain", None) or sanitized_chain),
                chat_preview=_forward_record_preview(self, getattr(result, "chain", None) or sanitized_chain),
                source=source_umo, target=target, rule_label=rule_label,
                rule_name=rule_name, detail="该规则队列已满，消息被丢弃",
            )
            return
    batch = str(batch or "") if self._queue_batch_targets() else ""
    # per_message：队列空闲满一个间隔（距上一批够久 / 还没发过）时这一批直接发；
    # 否则等到「上一批计划时刻 + 间隔」。同批（同一条源消息的多个目标）共用同一时刻，
    # 计划时刻入队时定死，连发时就是 0s、90s、180s…；本地重建 / 发送慢只影响实际发出，
    # 不会把已排好的时刻继续推后
    due_at = 0.0
    if self._queue_pacing_mode() == "per_message":
        anchor = arrived_at if arrived_at is not None else time.monotonic()
        q = self._rule_queue(rule_key)
        prev = q.last_due
        if batch and q.last_batch == batch and prev > 0.0:
            # 同一条源消息的后续目标：沿用这一批已排好的时刻，不再各加一个间隔
            due_at = prev
        else:
            due_at = (
                anchor
                if prev <= 0.0
                else max(anchor, prev + max(0, interval))
            )
            q.last_due = due_at
            q.last_batch = batch
    uid = secrets.token_hex(8)
    # 规则展示信息：调用方没给备注名时按规则标识反查（队列恢复 / 旧调用方）
    label, name = rule_label, rule_name
    if not label:
        label, fallback_name = _rule_label_for_key(self, rule_key)
        name = name or fallback_name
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
        "rule_label": label,
        "rule_name": name,
        "source_umo": source_umo,
        "trace_id": trace_id,
        # 所属批次（同一条源消息的多个目标相同；空=单独成批）
        "batch": batch,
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
    # 入队即记一条「已入队」：面板据此看到消息在排队，worker 发出后再记「已发送」
    _track_forward(
        self, status="queued", via="queue",
        summary=_chain_summary(getattr(result, "chain", None) or sanitized_chain), media=_chain_media(getattr(result, "chain", None) or sanitized_chain),
        chat_preview=_forward_record_preview(self, getattr(result, "chain", None) or sanitized_chain),
        source=source_umo, target=target, trace_id=trace_id, rule_key=rule_key, rule_label=label, rule_name=name,
        key=f"q:{uid}",
    )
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
            "rule_label": label,
            "rule_name": name,
            "source_umo": source_umo,
            "trace_id": trace_id,
            "batch": batch,
            "native_forward": native_forward or {},
            "card_rebuilt_chain": _serialize_chain(card_rebuilt_chain)
            if card_rebuilt_chain
            else [],
        })
        self._save_persisted_queue(persisted)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列持久化失败（不影响本次入队）：{e}")


def _load_persisted_queue(self) -> list:
    """读取磁盘上未发送完的队列条目（queue.json）。

    文件损坏（写到一半被杀 / 磁盘抖动）时**不能**当作空队列：后续任何一次入队
    都会把「空 + 本条」写回磁盘，历史积压 100% 丢失。这里把坏文件改名留证，
    并置上 `_queue_persist_blocked` 让本次运行不再自动写盘（内存队列照常工作）。"""
    queue_file = getattr(self, "queue_file", None)
    if queue_file is None:
        return []
    try:
        if not queue_file.exists():
            return []
        data = load_json(queue_file)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"]
        raise ValueError(f"无法识别的队列文件结构：{type(data).__name__}")
    except (FileNotFoundError, AttributeError):
        return []
    except Exception as e:
        backup = None
        try:
            backup = queue_file.with_suffix(f".bad.{int(time.time())}")
            queue_file.replace(backup)
        except OSError:
            backup = None
        self._queue_persist_blocked = True
        logger.error(
            f"❌ [astrbot_plugin_msg_forward_cc] 读取持久化队列失败（{e}），"
            f"已把损坏文件另存为 {backup.name if backup else '（备份失败）'}；"
            f"本次运行不再自动写回 queue.json，避免覆盖旧积压"
        )
        return []


def _save_persisted_queue(self, items: list):
    """把未发送完的队列条目写回磁盘（queue.json）。

    读到损坏文件时 `_queue_persist_blocked` 会阻止自动写盘（见 `_load_persisted_queue`），
    只有用户显式 `queue clear` 才允许覆盖。"""
    if getattr(self, "_queue_persist_blocked", False) and items:
        return
    if getattr(self, "queue_file", None) is None:
        # 测试夹具 / 未走 __init__ 的实例没有数据目录，持久化直接跳过
        return
    try:
        save_json(self.queue_file, {"items": items})
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 写入持久化队列失败：{e}")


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
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 更新持久化队列失败：{e}")


def _queue_find_item(self, uid: str) -> tuple[str, _PacedQueue, int, dict] | None:
    """按 uid 在队列桶里找待发条目，返回 (rule_key, 队列, 下标, 条目)；找不到返回 None。"""
    buckets = getattr(self, "_rule_queues", None)
    if not isinstance(buckets, dict):
        return None
    for rule_key, q in list(buckets.items()):
        items = getattr(q, "_queue", None)
        if not items:
            continue
        for idx, item in enumerate(items):
            if isinstance(item, dict) and str(item.get("uid") or "") == uid:
                return str(rule_key), q, idx, item
    return None


def _queue_item_delete(self, uid: str) -> bool:
    """从发送队列删除一条待发消息（面板操作）；该条已发出/不在队列时返回 False。

    同步清理按规则归集的积压计数与磁盘队列（queue.json），并删掉这条消息自己
    引用的队列媒体缓存（只删缓存目录内的文件，共享的源文件不会被动）。"""
    found = _queue_find_item(self, uid)
    if found is None:
        return False
    _rule_key, q, idx, item = found
    items = getattr(q, "_queue", None)
    if items is None:
        return False
    del items[idx]
    try:
        q.task_done()
    except ValueError:
        pass
    self._dec_queue_count(str(item.get("rule_key") or ""))
    self._remove_persisted_item(uid)
    files: set[str] = set()
    _media_files_of_chain(item.get("sanitized_chain") or [], files)
    _media_files_of_chain(item.get("card_rebuilt_chain") or [], files)
    result = item.get("result")
    _media_files_of_chain(getattr(result, "chain", None) or [], files)
    if files:
        # 别的队列条目或定时汇总池还在引用的文件不能删（汇总共存时共用同一条链）
        files -= _digest_pool_media_files(self)
        files -= _queue_media_files(self)
        _remove_media_files(files)
    self._queue_wake.set()
    return True


def _reorder_persisted_queue(self, bucket_items: list[dict]) -> None:
    """把磁盘队列里同一桶的条目按新顺序写回（只重排同桶条目，其它桶位置不动）。"""
    try:
        persisted = self._load_persisted_queue()
        if not persisted:
            return
        rank = {str(it.get("uid") or ""): idx for idx, it in enumerate(bucket_items)}
        positions = [
            pos for pos, it in enumerate(persisted)
            if isinstance(it, dict) and str(it.get("uid") or "") in rank
        ]
        if not positions:
            return
        ordered = sorted(
            (it for it in persisted if isinstance(it, dict) and str(it.get("uid") or "") in rank),
            key=lambda it: rank[str(it.get("uid") or "")],
        )
        for pos, it in zip(positions, ordered):
            persisted[pos] = it
        self._save_persisted_queue(persisted)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列重排持久化失败：{e}")


def _queue_reorder_bucket(self, rule_key: str, order: list[str]) -> bool:
    """重排某个规则队列桶里的待发条目（面板拖动排序）。

    `order` 必须是该桶当前待发 uid 的一个完整排列——少了/多了都拒绝，避免面板
    状态过期时把新来的消息挤掉。per_message 模式下计划时刻跟着条目走，这里把
    同一组时刻按新顺序重新分配，保证拖动后的顺序在发送时仍然成立。"""
    buckets = getattr(self, "_rule_queues", None)
    if not isinstance(buckets, dict):
        return False
    q = buckets.get(rule_key)
    if q is None:
        return False
    items = getattr(q, "_queue", None)
    if not items:
        return False
    current = [it for it in items if isinstance(it, dict)]
    uids = [str(it.get("uid") or "") for it in current]
    requested = [str(uid or "") for uid in order]
    uid_set = set(uids)
    if len(set(requested)) != len(requested) or any(u not in uid_set for u in requested):
        raise ValueError("队列顺序与当前待发消息不匹配，请刷新后重试")
    # 面板只回前一部分待发条目（预览上限）时会提交可见条目的顺序：允许传子集，
    # 把这些条目按给定顺序放回它们原来占的位置，没显示出来的条目保持原位
    by_uid = {str(it.get("uid") or ""): it for it in current}
    wanted = set(requested)
    slots = [i for i, uid in enumerate(uids) if uid in wanted]
    new_items = list(current)
    for slot, uid in zip(slots, requested):
        new_items[slot] = by_uid[uid]
    if self._queue_pacing_mode() == "per_message":
        dues = sorted(float(new_items[slot].get("due_at") or 0.0) for slot in slots)
        for slot, due in zip(slots, dues):
            new_items[slot]["due_at"] = due
        all_dues = [float(it.get("due_at") or 0.0) for it in new_items]
        if all_dues:
            q.last_due = max(all_dues)
    extras = [it for it in items if not isinstance(it, dict)]
    items.clear()
    items.extend(new_items + extras)
    _reorder_persisted_queue(self, new_items)
    self._queue_wake.set()
    return True


def _queue_rule_index(self) -> list[tuple[str, list[str], str, dict]]:
    """当前配置里每条规则的四元组：(规则标识, 目标列表, 展示标签, 规则本身)。

    与 `core/digest.py` 的 `_digest_rule_index` 同形，供队列桶校对按现行规则找归属。"""
    index: list[tuple[str, list[str], str, dict]] = []
    for idx, rule in enumerate(self.config.get("rules", []), start=1):
        if not isinstance(rule, dict):
            continue
        index.append((self._rule_key(rule), self._umo_list(rule, "target_umo"), f"#{idx}", rule))
    return index


def _queue_apply_persisted_reconcile(self, claims: dict[str, dict],
                                     clones: list[tuple[str, str, dict]],
                                     removed: set[str]) -> None:
    """把队列桶校对的结果同步进 queue.json：改目标 / 换规则键 / 新增副本 / 丢弃。"""
    try:
        persisted = self._load_persisted_queue()
        if not persisted:
            return
        by_uid = {str(e.get("uid") or ""): e for e in persisted if isinstance(e, dict)}
        out: list = []
        for e in persisted:
            if not isinstance(e, dict):
                out.append(e)
                continue
            uid = str(e.get("uid") or "")
            if uid in removed:
                continue
            if uid in claims:
                updated = dict(e)
                updated.update(claims[uid])
                out.append(updated)
            else:
                out.append(e)
        for src_uid, _new_uid, fields in clones:
            src = by_uid.get(src_uid)
            if not isinstance(src, dict):
                continue
            cloned = dict(src)
            cloned.update(fields)
            out.append(cloned)
        if out != persisted:
            self._save_persisted_queue(out)
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列校对写盘失败（不影响本次入队）：{e}")


def _queue_reconcile_buckets(self) -> tuple[int, int]:
    """规则改了来源 / 目标后，把旧规则标识下的发送队列积压并入现行规则的新目标。

    队列桶按稳定规则标识（`来源=>目标列表#rule_id`）分桶：改来源 / 目标后标识就变了，
    旧桶里的积压若不校对会继续按**旧目标**发出（目标可能已被删掉），面板里这条规则
    的积压也会显示为 0。处理与汇总池校对（`_digest_reconcile_pools`）同一套：按规则
    标识里的 rule_id 认回同一条规则（认不到再按来源 / 目标找），把旧条目按「同一条
    源消息」去重后改投它每个新目标的桶；规则整条被删则丢弃并记失败。正在发送中的
    桶跳过（避免与 worker 抢同一批条目），留到下次校对。返回 (并入条数, 丢弃条数)。"""
    buckets = getattr(self, "_rule_queues", None)
    if not isinstance(buckets, dict) or not buckets:
        return 0, 0
    if "rules" not in self.config:
        return 0, 0
    rules = _queue_rule_index(self)
    valid_keys = {r[0] for r in rules}
    moved_total = 0
    dropped_total = 0
    changed = False
    claims: dict[str, dict] = {}
    clones: list[tuple[str, str, dict]] = []
    removed_uids: set[str] = set()
    seen: set[tuple[str, str, str]] = set()
    for key in list(buckets.keys()):
        if key in valid_keys:
            continue
        q = buckets.get(key)
        items = [it for it in (getattr(q, "_queue", []) or []) if isinstance(it, dict)]
        if not items:
            buckets.pop(key, None)
            self._queue_rule_counts.pop(key, None)
            changed = True
            continue
        if self._has_live_queue_task(key):
            continue
        old_base, _hash, old_rule_id = key.partition("#")
        old_sources, _sep, old_targets_text = old_base.partition("=>")
        old_targets = [t for t in old_targets_text.split("|") if t]
        candidates = [
            r for r in rules
            if old_rule_id and str(r[3].get("rule_id") or "").strip() == old_rule_id
        ]
        if not candidates:
            candidates = [r for r in rules if r[0].partition("=>")[0] == old_sources]
        if not candidates:
            candidates = [r for r in rules if any(t in r[1] for t in old_targets)]
        buckets.pop(key, None)
        self._queue_rule_counts.pop(key, None)
        changed = True
        if not candidates:
            dropped_total += len(items)
            for it in items:
                uid = str(it.get("uid") or "")
                if uid:
                    removed_uids.add(uid)
                    _track_mark(
                        self, f"q:{uid}", status="failed",
                        detail="所属规则已删除，待发消息被丢弃",
                    )
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 发送队列所属规则已不存在"
                f"（{key or '?'}），丢弃其 {len(items)} 条待发消息"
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
                uid = str(it.get("uid") or "")
                if uid:
                    removed_uids.add(uid)
                    _track_mark(
                        self, f"q:{uid}", status="failed",
                        detail="规则已没有目标会话，待发消息被丢弃",
                    )
            logger.warning(
                f"⚠️ [astrbot_plugin_msg_forward_cc] 规则 {new_label} 已没有目标会话，"
                f"丢弃其旧队列的 {len(items)} 条待发消息"
            )
            continue
        new_rule_name = str(new_rule.get("remark") or "").strip()
        # 同一条源消息在多个旧目标桶里各有一条副本（trace_id 相同）；按它去重
        groups: dict[str, list[dict]] = {}
        for it in items:
            tid = str(it.get("trace_id") or "")
            ident = f"t:{tid}" if tid else f"u:{it.get('uid') or id(it)}"
            groups.setdefault(ident, []).append(it)
        new_q = self._rule_queue(new_key)
        batch_enabled = self._queue_batch_targets()
        moved_dues: list[float] = []
        added = 0
        for ident, group in groups.items():
            # 代表条目：优先原本就发往现存目标的副本（沿用它的链、头文本与计划时刻）
            rep = next((it for it in group if it.get("target") in new_targets), group[0])
            rep_uid = str(rep.get("uid") or "")
            group_batch = f"{new_key}#{secrets.token_hex(4)}" if batch_enabled else ""
            used_rep_uids: set[str] = set()
            for idx_t, target in enumerate(new_targets):
                if (new_key, target, ident) in seen:
                    continue
                seen.add((new_key, target, ident))
                if idx_t == 0 and rep_uid:
                    uid = rep_uid
                else:
                    uid = secrets.token_hex(8)
                new_item = dict(rep)
                new_item["uid"] = uid
                new_item["target"] = target
                new_item["rule_key"] = new_key
                new_item["rule_label"] = new_label
                new_item["rule_name"] = new_rule_name
                new_item["batch"] = group_batch
                new_q.put_nowait(new_item)
                moved_dues.append(float(new_item.get("due_at") or 0.0))
                added += 1
                fields = {
                    "uid": uid,
                    "target": target,
                    "rule_key": new_key,
                    "rule_label": new_label,
                    "rule_name": new_rule_name,
                    "batch": group_batch,
                }
                if uid == rep_uid:
                    claims[uid] = fields
                    used_rep_uids.add(uid)
                else:
                    clones.append((rep_uid, uid, fields))
                # 转发记录跟着改到新目标：复用旧 uid 的原地更新，新 uid 另记一条
                chain = (
                    getattr(new_item.get("result"), "chain", None)
                    or new_item.get("sanitized_chain")
                    or []
                )
                _track_forward(
                    self, key=f"q:{uid}", status="queued", via="queue",
                    summary=_chain_summary(chain), media=_chain_media(chain),
                    chat_preview=_forward_record_preview(self, chain),
                    source=str(new_item.get("source_umo") or ""), target=target,
                    trace_id=str(new_item.get("trace_id") or ""),
                    rule_key=new_key, rule_label=new_label, rule_name=new_rule_name,
                )
            for it in group:
                other_uid = str(it.get("uid") or "")
                if other_uid and other_uid not in used_rep_uids:
                    removed_uids.add(other_uid)
                    _track_mark(
                        self, f"q:{other_uid}", status="failed",
                        detail="规则目标已变更，该副本已并入新目标，不再单独发送",
                    )
        if moved_dues:
            new_q.last_due = max(new_q.last_due, max(moved_dues))
        if added:
            self._queue_rule_counts[new_key] = self._queue_rule_counts.get(new_key, 0) + added
            moved_total += added
    if changed:
        _queue_apply_persisted_reconcile(self, claims, clones, removed_uids)
        self._queue_wake.set()
    return moved_total, dropped_total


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
    # per_message 的调度完全依赖条目自带的 due_at：重启后单调时钟归零，
    # 一律置 0 会让积压批次之间的间隔全部失效、一口气连发（正是该模式要规避的风控）
    per_message = self._queue_pacing_mode() == "per_message"
    now = time.monotonic()
    seen_in_bucket: dict[str, int] = {}
    seen_batches: dict[str, int] = {}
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
            interval = max(int(it.get("interval", 0) or 0), 0)
            due_at = 0.0
            if per_message:
                batch = str(it.get("batch") or "") if self._queue_batch_targets() else ""
                if batch and batch in seen_batches:
                    # 同一条源消息的多个目标沿用第一批的时刻，重启后仍然一起发
                    due_at = seen_batches[batch]
                else:
                    k = seen_in_bucket.get(rk, 0)
                    due_at = now + k * interval
                    seen_in_bucket[rk] = k + 1
                    if batch:
                        seen_batches[batch] = due_at
            self._rule_queue(rk).put_nowait({
                "uid": it.get("uid", ""),
                "target": it.get("target", ""),
                "result": result,
                "interval": interval,
                "due_at": due_at,
                "sanitized_chain": chain,
                "header_text": header_text,
                "has_media": bool(it.get("has_media", False)),
                "use_proxy": bool(it.get("use_proxy", False)),
                "proxy_url": it.get("proxy_url", None),
                "rule_key": rk,
                "rule_label": str(it.get("rule_label") or ""),
                "rule_name": str(it.get("rule_name") or ""),
                "source_umo": str(it.get("source_umo") or ""),
                "trace_id": str(it.get("trace_id") or ""),
                # 恢复批次：同一条源消息的多个目标重启后仍然一起发出
                "batch": str(it.get("batch") or "") if self._queue_batch_targets() else "",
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
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 恢复队列条目失败：{e}")
    if per_message:
        # 让恢复后的桶知道「上一批计划时刻」，避免紧接着的新消息被当成空闲直接插队
        for bucket_key, q in self._rule_queues.items():
            items_in_q = list(getattr(q, "_queue", []) or [])
            dues = [
                float(item.get("due_at") or 0.0)
                for item in items_in_q
                if isinstance(item, dict)
            ]
            if dues:
                q.last_due = max(dues)
                last = items_in_q[-1]
                q.last_batch = str(last.get("batch") or "") if isinstance(last, dict) else ""
    if dropped:
        self._save_persisted_queue(kept)
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 已清理 {dropped} 条无法恢复的队列条目（内容为空或已损坏）")
    if restored:
        logger.info(f"✅ [astrbot_plugin_msg_forward_cc] 已从磁盘恢复 {restored} 条未发送完的队列消息")


async def _queue_worker(self):
    """后台发送队列消费者：按规则（rule_key）分桶，各桶独立调度。

    每条规则一个 FIFO 桶，各自维护「下一次可发送时刻」（_rule_next_send），
    到点才发送该桶的下一批——不同规则的间隔互不拖累：60s 的规则不会因
    300s 的规则刚发过一条而被迫多等（旧版单一全局队列 + 统一 sleep 的
    头阻塞问题，见 __init__ 中 _rule_queues 注释）。桶内串行保序，
    不同规则之间并行发送、互不阻塞。

    一批 = 同一条源消息的全部目标（`_PacedQueue.pop_batch`）：同批各目标连续发出，
    队列间隔只在批与批之间生效。`queue_batch_targets` 关闭时条目没有批次标识，
    一批只有一条，即旧版「每个目标各等一次间隔」。

    per_message 节奏模式按批次自带的计划时刻（入队时算好：空闲满一个间隔则立即发，
    否则 = 上一批计划时刻 + 间隔）调度，到点就派发；桶内仍逐批串行，顺序不变。

    单条消息发送失败（含异常）只记录日志、不影响后续消息；整体用外层兜底，
    确保 worker 永不因单条消息或意外异常而退出，避免队列永久卡住。"""
    while True:
        try:
            # 暂停时阻塞等待，直到 resume 唤醒；不消费队列中的消息
            while self._queue_paused:
                await asyncio.sleep(0.5)
            now = time.monotonic()
            # 逐规则桶派发：到点才取一批。桶内串行（有一批在途就等它），保证顺序；
            # per_message 的累加排期因此也不会被打乱。一批 = 同一条源消息的全部目标
            # （`queue_batch_targets` 关闭或条目没有批次标识时，一批就只有一条）。
            dispatched = False
            next_at: float | None = None
            for bucket_key, q in list(self._rule_queues.items()):
                if q.empty():
                    continue
                if self._has_live_queue_task(bucket_key):
                    # 这个桶还有一批在发：等它结束（结束时 set 唤醒）再取下一批
                    continue
                due = self._queue_due_at(bucket_key, q)
                if due > now:
                    next_at = due if next_at is None else min(next_at, due)
                    continue
                pop_batch = getattr(q, "pop_batch", None)
                items = pop_batch() if callable(pop_batch) else [q.get_nowait()]
                if not items:
                    continue
                for item in items:
                    self._dec_queue_count(item.get("rule_key", ""))
                task = asyncio.create_task(
                    self._send_queue_batch(
                        bucket_key, items, now,
                        epoch=int(getattr(self, "_queue_epoch", 0) or 0),
                    )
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
            logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列 worker 异常，已恢复继续运行: {e!r}")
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


async def _send_queue_batch(self, bucket_key: str, items: list[dict], send_started: float,
                            epoch: int | None = None) -> None:
    """发送某个规则桶里的一批消息（同一条源消息的全部目标），结束后更新下一次可发送时刻。

    批内各目标**连续发出**、彼此不再各等一个间隔（这就是「多目标同批发送」），顺序与
    入队顺序一致；批与批之间才按 `queue_pacing_mode` 限速。每条的失败只记录日志
    （`_send_queued_item` 内部已兜底），一条失败不影响批内其余目标。
    结束时唤醒 worker，让它立刻取该桶的下一批（或重算最近的到期时刻）。
    per_message 模式下时刻记在条目自身的 due_at 上（入队时累加算好），桶级时刻
    不参与调度。"""
    try:
        for item in items:
            try:
                await self._send_queued_item(item)
            except Exception as e:
                logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列发送异常: {e}")
    finally:
        # 被 `queue clear` 取消的批次不能回写：清空已经把时刻表清零，这里再写回
        # 一条未来时刻会让新消息白等一个间隔
        if epoch is not None and epoch != int(getattr(self, "_queue_epoch", 0) or 0):
            self._queue_wake.set()
            return
        if self._queue_pacing_mode() != "per_message":
            self._rule_next_send[bucket_key] = self._queue_next_send_at(
                bucket_key, send_started, items[0].get("interval", 0) if items else 0
            )
        self._queue_wake.set()


async def _card_rebuilt_chain_for_queue(
    self, event, sanitized_chain, target: str, at_lookup: bool,
    at_passthrough: set,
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
    # 只返回链本体：来源头由 `_send_queued_item` 统一前置一次，这里再拼就重复了
    return chain


async def _send_queued_native(self, item: dict) -> bool:
    """队列条目优先尝试协议端原生转发；成功返回 True。

    只发记录本体：来源头已在 `result` 链里（`_send_queued_item` 统一前置），
    成功时由调用方再发这条链——**不能**在这里单独发头，否则会重复。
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
    # 来源头不在这里发：条目里的 result 链已经前置过头（`_send_queued_item` 负责），
    # 原生转发只搬记录本体，两者拼在一起才是「头 + 记录」
    if await self._forward_by_message_id(bot, message_id, target):
        return True
    if self._native_card_blocked:
        # 记录里含卡片：重建时必须连带把卡片还原成真正的嵌套记录，否则发出去
        # 仍是 `[XML消息]`。入队时若已备好「卡片已还原」的链就换用它——由
        # `_send_queued_item` 统一换（它已绑定局部 result，这里改 item 不会生效）
        item["_native_card_blocked"] = bool(item.get("card_rebuilt_chain"))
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
    header_text = item.get("header_text", "") or ""
    rule_label = str(item.get("rule_label") or "")
    rule_name = str(item.get("rule_name") or "")
    if not rule_label:
        rule_label, fallback_name = _rule_label_for_key(self, str(item.get("rule_key") or ""))
        rule_name = rule_name or fallback_name
    source_umo = str(item.get("source_umo") or "")
    track_trace_id = str(item.get("trace_id") or "")
    track_rule_key = str(item.get("rule_key") or "")
    track_chain = item.get("sanitized_chain") or getattr(result, "chain", None) or []
    summary = _chain_summary(track_chain)
    media_items = _chain_media(track_chain)
    track_key = f"q:{uid}" if uid else ""

    def _track(status: str, detail: str = "", via: str = "queue") -> None:
        _track_forward(
            self, status=status, via=via, summary=summary, source=source_umo,
            target=target, trace_id=track_trace_id, rule_key=track_rule_key,
            rule_label=rule_label, rule_name=rule_name, detail=detail,
            key=track_key, media=media_items,
            chat_preview=_forward_record_preview(self, track_chain),
        )

    # 原生转发快路径（配置 forward_native_relay）：入队时若记下了协议端实例与源
    # 消息 ID，就先让协议端搬这条记录。记录可能已被撤回或 message_id 已失效，
    # 失败按预期处理——直接落到下面的重建链，不额外告警。
    if await self._send_queued_native(item):
        # 原生只搬记录本体，来源头由这里补发；头失败不影响记录（记录内容更重要）
        if header_text:
            try:
                await self.context.send_message(
                    target, MessageEventResult(chain=[Plain(text=header_text)])
                )
            except ValueError as e:
                logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 不合法的 session 字符串，来源头发送失败: {e}")
            except Exception as e:
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 队列来源头发送失败（记录已发出）：{e}"
                )
        self._remove_persisted_item(uid)
        _track("sent", via="native")
        return
    # 原生失败且因「记录含可还原卡片」回退时换用入队时备好的卡片链
    # （必须在读取 result 之前取，否则首发送仍用旧链）
    if item.get("_native_card_blocked") and item.get("card_rebuilt_chain"):
        item["result"] = MessageEventResult(chain=item["card_rebuilt_chain"])
        item["sanitized_chain"] = item["card_rebuilt_chain"]
        result = item["result"]
    # 来源头已并进 result 链（入队时与 `_restore_persisted_queue` 的做法一致）。
    # 发送失败后的兜底链由 sanitized_chain 重建，同样需要单独补一次头。
    try:
        # 发送前：为 Video/File 注册文件服务 URL（Image/Record 由 aiocqhttp 转 base64）
        outgoing = await _prepare_chain_for_media_urls(result.chain)
        await self.context.send_message(target, MessageEventResult(chain=outgoing))
        self._remove_persisted_item(uid)
        _track("sent")
    except ValueError as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 不合法的 session 字符串，转发失败: {e}")
        _track("failed", f"不合法的 session 字符串: {e}")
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
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列转发超时（{first_err}），延迟后重试成功")
                _track("sent")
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
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列转发首次失败（{e}），已重新本地化媒体后重试成功")
            _track("sent")
        except asyncio.TimeoutError:
            logger.warning("⚠️ [astrbot_plugin_msg_forward_cc] 队列转发：媒体本地化超时（45s），进入远程 URL 兜底")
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
                    logger.warning("⚠️ [astrbot_plugin_msg_forward_cc] 队列转发二次降级，已通过远程 URL 本地化后重试成功")
                    _track("sent")
                except Exception as e3:
                    logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列转发失败（本地化重试后仍失败）: {e3}")
                    _track("failed", f"发送失败: {e3}")
            else:
                logger.error("❌ [astrbot_plugin_msg_forward_cc] 队列转发失败: 媒体本地化超时且无媒体可兜底")
                _track("failed", "媒体本地化超时且无媒体可兜底")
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
                    logger.warning("⚠️ [astrbot_plugin_msg_forward_cc] 队列转发二次降级，已通过远程 URL 本地化后重试成功")
                    _track("sent")
                except Exception as e3:
                    logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列转发失败（本地化重试后仍失败）: {e3}")
                    _track("failed", f"发送失败: {e3}")
            else:
                logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 队列转发失败: {e2}")
                _track("failed", f"发送失败: {e2}")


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
        logger.info(f"[astrbot_plugin_msg_forward_cc] 🧹 已清理 {deleted} 个过期队列媒体缓存文件")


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
