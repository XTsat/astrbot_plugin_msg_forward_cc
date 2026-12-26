import asyncio
import time

import astrbot.api.star as star
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context
from astrbot.api import logger
from astrbot.api import AstrBotConfig
from astrbot.core.message.message_event_result import MessageEventResult

from .domain.constants import CONTENT_TYPES, _CONTENT_TYPE_ALIASES, _SENDER_FILTER_MODE_ALIASES, _SENDER_FILTER_MODE_TEXT
from .core.store import MsgForwardStore
from .core.content import _content_types_for
from .core.commands import _global_wake_prefixes
from .core.filters import _sender_filter_for, _sender_filter_mode, _unwrap_sender_entries
from .utils.jsonio import gen_code
from .utils import media as media_mod
from .core import config as _config
from .core import digest as _digest
from .core import event_flow as _event_flow
from .core import filters as _filters
from .core import forward_flow as _forward_flow
from .core import panel as _panel
from .core import queue as _queue
from .core import rules as _rules
from .core import tracker as _tracker


class MsgForward(star.Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}

        self.data_dir = star.StarTools.get_data_dir("msg_forward_cc")
        self.pending_file = self.data_dir / "pending.json"
        self.queue_file = self.data_dir / "queue.json"
        # 定时汇总池：攒着的消息与各池的下次发送时刻（重启/重载后恢复）
        self.digest_file = self.data_dir / "digest.json"
        # 转发记录（面板用）：落盘保存，重启/重载后仍能查看
        self.records_file = self.data_dir / "records.json"
        # 面板界面偏好（如拖动后的页面宽度）：重启/刷新后仍保留
        self.panel_ui_file = self.data_dir / "panel_ui.json"

        # 队列媒体缓存目录：AstrBot data 目录下持久化子目录（重启/重载不丢文件）
        media_mod._MEDIA_CACHE_DIR = self.data_dir / "media"
        media_mod._MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)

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
        # 每个队列桶在途的发送任务集合：三种模式桶内都逐条串行（集合里最多 1 个在途），
        # 不同规则之间始终并行
        self._queue_tasks: dict[str, set[asyncio.Task]] = {}
        self._queue_worker_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        # 定时汇总池：pool_key（规则 + 目标会话）→ 攒着的消息与下次发送时刻。
        # 到点后由后台 worker 合并成一条聊天记录发出（条数不够门槛则逐条单独发）。
        self._digest_pool_store: dict = {}
        # 唤醒汇总 worker 的事件：新消息入池 / 手动 flush / 清空时 set
        self._digest_wake: asyncio.Event = asyncio.Event()
        # 正在发送的汇总池（避免同一个池被并发发两遍）
        self._digest_inflight: set = set()
        self._digest_worker_task: asyncio.Task | None = None
        # 汇总与队列/冷却同时设置时的告警去重（按 rule_key 只告警一次）
        self._digest_warned: set = set()
        # 队列暂停标志：pause 后 worker 停止消费（积压消息暂不发送），resume 恢复
        self._queue_paused: bool = False
        # 定时汇总暂停标志：pause 后 worker 不把到期的池子发出去（消息照常入池），resume 恢复
        self._digest_paused: bool = False
        # 「立即排空」标志：flush 期间置 True，让 worker 忽略间隔节流把积压一次发完；
        # 由后台 _queue_flush_guard 在队列排空后复位
        self._queue_flush_force: bool = False
        self._queue_flush_guard_task: asyncio.Task | None = None
        # 「二次发送确认」时间戳：汇总池启用时，第一次 flush 只登记待确认，
        # 窗口内再发一次才真排空；None 表示没有待确认
        self._queue_flush_pending_at: float | None = None
        # 同一来源会话的转发顺序锁（见 forward_message）：AstrBot 为每条事件单独起
        # task 并发处理，聊天记录展开 / 媒体本地化较慢，后到的消息会先入队、先发送。
        # 引用计数归零时回收锁对象，避免长期运行下按来源无限增长。
        self._forward_order_locks: dict[str, asyncio.Lock] = {}
        self._forward_order_lock_refs: dict[str, int] = {}

        # 迁移旧版 list 存储的 UMO 字段 → 每行一条的文本（修复 WebUI 校验失败）
        self._migrate_legacy_umo_lists()
        # 迁移旧分组：media / at / platform 已合并进 enhance
        self._migrate_config_groups()
        # 迁移旧位置：定时汇总设置已收进 queue.digest_settings 子组
        self._migrate_digest_subgroup()
        self._migrate_forward_mode()
        self._migrate_forward_layers()
        self._migrate_queue_pacing_mode()
        self._migrate_forward_content_type()
        # 给缺标识的旧规则补稳定 rule_id（同来源/目标的多条规则不再共用汇总池）
        self._ensure_rule_ids()
        # 恢复上次保存的转发记录（重启/重载后仍能在面板里看到）
        _tracker._track_load(self)
        # 注册 WebUI 转发面板接口（旧版 AstrBot 没有 register_web_api 时自动跳过）
        _panel._register_view_apis(self)

    def _migrate_legacy_umo_lists(self):
        return _config._migrate_legacy_umo_lists(self)

    def _ensure_rule_ids(self) -> bool:
        return _config._ensure_rule_ids(self)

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
        return _config._migrate_config_groups(self)

    def _migrate_digest_subgroup(self):
        return _config._migrate_digest_subgroup(self)

    def _migrate_forward_mode(self) -> None:
        return _config._migrate_forward_mode(self)

    def _migrate_forward_layers(self) -> None:
        return _config._migrate_forward_layers(self)

    def _migrate_queue_pacing_mode(self) -> None:
        return _config._migrate_queue_pacing_mode(self)

    def _migrate_forward_content_type(self) -> None:
        return _config._migrate_forward_content_type(self)

    def _format_origin_header(self, event: AstrMessageEvent, umo: str) -> str:
        return _rules._format_origin_header(self, event, umo)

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
        """规则的稳定标识（队列桶 / 汇总池 / 记录归属）。

        由「来源=>目标」加规则的 rule_id 派生；rule_id 随配置保存，规则增删 / 排序后
        不变，同时避免两条来源、目标相同但配置不同的规则撞成同一个键。旧规则没补
        rule_id 时退回纯「来源=>目标」形态（兼容旧数据与测试夹具）。"""
        srcs = "|".join(MsgForward._umo_list(rule, "source_umo"))
        dsts = "|".join(MsgForward._umo_list(rule, "target_umo"))
        uid = str(rule.get("rule_id") or "").strip()
        base = f"{srcs}=>{dsts}"
        return f"{base}#{uid}" if uid else base

    def _add_rule(self, source_umo: str, target_umo: str, hide_header: bool) -> int:
        return _rules._add_rule(self, source_umo, target_umo, hide_header)

    async def initialize(self):
        # 恢复上次未发送完的持久化队列（重启/重载不丢消息）
        self._restore_persisted_queue()
        # 停机 / 重载期间规则若改过来源 / 目标：旧标识下的积压按现行规则并入新目标
        self._queue_reconcile_buckets()
        self._queue_worker_task = asyncio.create_task(self._queue_worker())
        # 恢复上次未发送的定时汇总池，并启动汇总 worker（过期的池子会立刻补发）
        self._digest_restore()
        self._digest_worker_task = asyncio.create_task(self._digest_worker())
        # 启动时清理所有队列媒体缓存
        self._cleanup_old_media()
        # 启动定期清理任务
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("[astrbot_plugin_msg_forward_cc] MsgForward plugin init OK")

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

            "├── ⏱ 定时汇总\n"
            "│   ├── digest status: 查看定时汇总状态与配置\n"
            "│   ├── digest on / digest off: 启用/停用定时汇总总开关\n"
            "│   ├── digest interval <分钟>: 设置全局默认汇总周期（0=关闭）\n"
            "│   ├── digest set <编号> <分钟>: 设置某条规则汇总周期（0=关闭该规则）\n"
            "│   ├── digest set <编号> inherit: 重置为继承全局默认\n"
            "│   ├── digest at <编号> <HH:MM>: 每天几点汇总一次（off=关闭，优先于周期）\n"
            "│   ├── digest also <编号> <on|off>: 汇总的同时是否照常转发（默认关）\n"
            "│   ├── digest types <编号> <类型...|all>: 哪些内容类型进汇总池（其余直接发）\n"
            "│   ├── digest summary <inside|separate|off>: 汇总提示放记录内部 / 单独发 / 不显示\n"
            "│   ├── digest min <条数>: 少于该条数就不合并，逐条单独发（1=总是合并）\n"
            "│   ├── digest flush: 立即把攒下的消息发出去（不等周期到点）\n"
            "│   └── digest clear: 丢弃攒下还没发的消息\n"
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
            "│   ├── queue flush: 立即把发送队列积压全部发出（绕过间隔；开启汇总池时需连发两次确认）\n"
            "│   ├── queue clear: 清空积压队列与媒体缓存\n"
            "│   └── queue pause / queue resume: 暂停/恢复队列消费\n"
            "└── help: 显示此帮助\n\n"
            "冷却：转发一次后在该时间内不会再次转发，避免刷屏。\n"
            "定时汇总：规则设置 digest_interval_minutes > 0（按周期）或 digest_daily_at\n"
            "（每天 HH:MM，优先于周期）时，这段时间的消息先攒着不发，到点把攒下的合并成\n"
            "一条聊天记录（合并转发）发出；可用 /mf digest also 让消息照常转发、汇总再发一遍。\n"
            "攒下的条数少于「合并门槛」（digest min）时改为逐条单独发；目标平台不支持合并\n"
            "转发时同样逐条发。汇总优先于队列间隔与冷却（汇总本身就在按时限流）。\n"
            "队列：规则设置 queue_interval_seconds > 0 时进入队列，\n"
            "每隔该秒数转发一条；queue_max_size 控制该规则队列长度，\n"
            "达上限后新消息丢弃（总上限同理）。\n"
            "冷却与队列同时开启时冷却失效（队列间隔已在限流），\n"
            "list 中以 ❄失效(队列中) 标记，日志会告警一次。\n"
            "@ 转发：默认 At 一律转为文本 @昵称（不发送真实 At，稳妥）；开启「按昵称反查\n"
            "@ 对象」后按目标群成员列表把 @昵称 换成真实 qq 再精确 @（默认关闭，WebUI 配置）。\n"
            "指令消息：以唤醒词开头的消息（如 /help）整条归入内容类型「指令」，默认不勾选=不转发；\n"
            "要转发就 /mf content default 指令 或 /mf content <编号> 指令 勾上（/mf content list 看类型）。\n"
            "自然语言：开启 AstrBot 的 LLM 函数调用后，可直接说「把发送队列的消息立即发出来」\n"
            "「看看队列积压多少」「把汇总池攒的消息现在发出去」「停用第 2 条规则」等，无需记指令。\n"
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
        # 规则没了，它的待汇总池不该再发给已删除的目标：按现行规则校对一次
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
        yield event.plain_result(
            f"🗑️ 已删除规则 #{rid}（{self._rule_name(removed)}）{tail}"
        )

    def _get_rule(self, rid: str):
        return _rules._get_rule(self, rid)

    def _toggle_rule_field(self, rid: str, field: str, on_text: str, off_text: str) -> str | None:
        return _rules._toggle_rule_field(self, rid, field, on_text, off_text)

    def _format_rules(self, items) -> list:
        return _rules._format_rules(self, items)

    def _rules_view_text(self, current_umo: str, show_all: bool = False) -> str:
        return _rules._rules_view_text(self, current_umo, show_all)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mf.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        """列出与当前会话相关的所有转发规则"""
        source_umo = str(event.unified_msg_origin)
        yield event.plain_result(self._rules_view_text(source_umo, show_all=False))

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
                "类型：plain=文字 command=指令 image=图片 face=表情 record=语音 video=视频 file=文件 at=@提及 forward=聊天记录 other=其他\n"
                "      指令=以唤醒词开头的整条消息，默认不勾选（即指令消息默认不转发）\n"
                "      聊天记录=合并转发（含展开后的记录），从「其他」里独立出来\n"
                "别名：text=文字 cmd/指令=指令 img=图片 sticker/emoji=表情 voice=语音 mention=@提及\n"
                "      聊天记录/合并转发/转发记录=forward all=全部\n"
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
        yield event.plain_result(self._rules_view_text("", show_all=True))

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
        return _rules._sender_view_text(self)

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
            # 全局名单存在 filter 分组下（schema 里没有顶层扁平键，直接写顶层会被
            # AstrBot 下次加载裁掉），故用 _conf_get / _conf_set 这一对分组感知的入口
            holder: dict = {
                "sender_filter_list": self._conf_get("sender_filter_list"),
                "sender_filter_mode": self._conf_get("sender_filter_mode", "off"),
            }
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
            if rule is not None:
                if entries:
                    holder["sender_filter_list"] = "\n".join(entries)
                else:
                    # 清空后删除字段：规则级回到继承全局名单
                    holder.pop("sender_filter_list", None)
                self.config["rules"] = rules
            elif entries:
                self._conf_set("sender_filter_list", "\n".join(entries))
            else:
                # 全局清空：写空串（分组键必须存在，删键会被 schema 重建回默认值）
                self._conf_set("sender_filter_list", "")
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
        if rule is not None:
            holder["sender_filter_mode"] = mode
            self.config["rules"] = rules
        else:
            self._conf_set("sender_filter_mode", mode)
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
        yield event.plain_result(self._queue_status_text())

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
        n, cache_deleted = self._clear_queue_now()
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

    @filter.permission_type(filter.PermissionType.ADMIN)
    @queue.command("flush")
    async def cmd_queue_flush(self, event: AstrMessageEvent):
        """立即把发送队列积压全部发出（绕过队列间隔节流，一次排空）

        与 digest flush 不同：digest flush 发的是定时汇总池，这里发的是发送队列。
        采用后台异步排空，命令立即返回受理结果，不必等发送完成。

        当「定时汇总（队列池）」已启用时，为防止把普通队列误当成汇总池一次刷爆，
        第一次发送只提示，需在 60 秒内再发送一次 `/mf queue flush` 才真正排空。"""
        n = self._queue_total_size()
        if n <= 0:
            self._queue_flush_pending_at = None
            yield event.plain_result("📭 发送队列当前没有积压，无需发送")
            return
        if not self._queue_flush_should_execute():
            m = self._digest_total_count()
            yield event.plain_result(
                "⚠️ 已开启定时汇总（队列池），请先区分要发哪个：\n"
                f"  · 发送队列积压 {n} 条 —— 立即全部发出会把它们一次性刷出去\n"
                f"  · 定时汇总池攒了 {m} 条 —— 想提前发它请用 /mf digest flush\n"
                f"如确认要发【发送队列】的 {n} 条，请在 60 秒内再发送一次 /mf queue flush"
            )
            return
        was_paused = self._queue_paused
        self._start_queue_flush()
        pause_note = "（已自动解除暂停）" if was_paused else ""
        yield event.plain_result(
            f"📤 已触发立即排空：共 {n} 条积压消息将绕过间隔节流逐条发出{pause_note}"
        )

    @mf.group("digest")
    def digest(self):
        """digest 命令组：定时队列池（定时汇总）配置"""
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("status")
    async def cmd_digest_status(self, event: AstrMessageEvent):
        """查看定时汇总（定时队列池）状态与配置"""
        yield event.plain_result(self._digest_status_text())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("on")
    async def cmd_digest_on(self, event: AstrMessageEvent):
        """启用定时汇总总开关"""
        self._conf_set("digest_enabled", True)
        self.config.save_config()
        yield event.plain_result("✅ 定时汇总已启用（设置了汇总周期的规则开始攒消息）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("off")
    async def cmd_digest_off(self, event: AstrMessageEvent):
        """停用定时汇总总开关（已攒下的消息仍会按周期发出）"""
        self._conf_set("digest_enabled", False)
        self.config.save_config()
        yield event.plain_result(
            f"✅ 定时汇总已停用（新消息立即转发；已攒下的 {self._digest_total_count()} 条仍会按周期发出，"
            f"想直接丢掉用 /mf digest clear）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("interval")
    async def cmd_digest_interval(self, event: AstrMessageEvent, minutes: str):
        """设置全局默认汇总周期（分钟），0=关闭"""
        try:
            val = int(minutes)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 周期必须是非负整数（分钟），如 /mf digest interval 60")
            return
        self._conf_set("default_digest_interval_minutes", val)
        self.config.save_config()
        desc = f"⏱{val} 分钟" if val > 0 else "关闭"
        yield event.plain_result(f"✅ 全局默认汇总周期已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("at")
    async def cmd_digest_at(self, event: AstrMessageEvent, rid: str = "", time_text: str = ""):
        """设置某条规则的每日定点汇总时刻（HH:MM），off=关闭"""
        if not rid:
            yield event.plain_result(
                "用法：/mf digest at <编号> <HH:MM|off>\n"
                "例：/mf digest at 1 23:00 —— 这条规则每天 23:00 把攒下的消息汇总一次\n"
                "与汇总周期同时设置时以每日定点为准。"
            )
            return
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        arg = (time_text or "").strip()
        if not arg:
            cur = self._digest_daily_at_for(rule)
            yield event.plain_result(
                f"📋 规则 #{rid}（{self._rule_name(rule)}）每日定点："
                f"{'📅每天 ' + cur if cur else '关闭'}\n"
                f"用法：/mf digest at {rid} <HH:MM|off>"
            )
            return
        if arg.lower() in ("off", "0", "none"):
            rules[idx].pop("digest_daily_at", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(
                f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）每日定点汇总已关闭"
            )
            return
        norm = _config._normalize_daily_at(arg)
        if not norm:
            yield event.plain_result(
                f"❌ 时刻格式不对：{arg}，请用 24 小时制 HH:MM（如 23:00 / 08:30），off=关闭"
            )
            return
        rules[idx]["digest_daily_at"] = norm
        self.config["rules"] = rules
        self.config.save_config()
        yield event.plain_result(
            f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）每日定点已设为 📅每天 {norm}\n"
            f"  到点把攒下的消息合并发一次（与汇总周期同时设置时以本项为准）"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("also")
    async def cmd_digest_also(self, event: AstrMessageEvent, rid: str = "", state: str = ""):
        """设置某条规则：汇总的同时是否照常转发（on/off）"""
        if not rid:
            yield event.plain_result(
                "用法：/mf digest also <编号> <on|off>\n"
                "开=消息照常立即/按队列转发，同时再攒一份到汇总池，到点再合并发一遍；\n"
                "关（默认）=汇总期间不单独转发。"
            )
            return
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        arg = (state or "").strip().lower()
        if not arg:
            cur = self._digest_also_send(rule)
            yield event.plain_result(
                f"📋 规则 #{rid}（{self._rule_name(rule)}）汇总同时照常转发："
                f"{'🟢 开启' if cur else '⛔ 关闭'}\n"
                f"用法：/mf digest also {rid} <on|off>"
            )
            return
        if arg not in ("on", "off", "true", "false", "1", "0"):
            yield event.plain_result(f"❌ 用法：/mf digest also {rid} <on|off>")
            return
        enabled = arg in ("on", "true", "1")
        rules[idx]["digest_also_send"] = enabled
        self.config["rules"] = rules
        self.config.save_config()
        yield event.plain_result(
            f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）汇总同时照常转发已"
            f"{'开启 🟢（消息会正常转发，汇总记录到点再发一遍）' if enabled else '关闭 ⛔（汇总期间不单独转发）'}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("summary")
    async def cmd_digest_summary(self, event: AstrMessageEvent, mode: str = ""):
        """设置汇总提示位置：inside=放进聊天记录内部 / separate=单独一条 / off=不显示"""
        arg = (mode or "").strip().lower()
        if not arg:
            yield event.plain_result(
                f"📋 汇总提示当前：{self._digest_summary_mode_label()}\n"
                "用法：/mf digest summary <inside|separate|off>\n"
                "  inside（默认）=「📦 定时汇总 · …」作为聊天记录里的第一个节点，不多发一条消息\n"
                "  separate = 先单独发一条提示，再发聊天记录\n"
                "  off = 不发提示，只发聊天记录"
            )
            return
        aliases = {
            "inside": "inside", "in": "inside", "内部": "inside", "记录内": "inside",
            "separate": "separate", "split": "separate", "单独": "separate", "分开": "separate",
            "off": "off", "none": "off", "关闭": "off", "不显示": "off",
        }
        key = aliases.get(arg)
        if not key:
            yield event.plain_result(
                "❌ 用法：/mf digest summary <inside|separate|off>（也可写 内部 / 单独 / 关闭）"
            )
            return
        self._conf_set("digest_summary_mode", key)
        self.config.save_config()
        yield event.plain_result(f"✅ 汇总提示已设为：{self._digest_summary_mode_label()}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("types")
    async def cmd_digest_types(self, event: AstrMessageEvent, args: str = ""):
        """设置某条规则里哪些内容类型进汇总池（其余类型照常直接发出）"""
        args = (args or "").strip()
        if not args or args.lower() == "list":
            rules = self.config.get("rules", [])
            lines = [
                "📦 进汇总池的内容类型（留空=规则转发的内容全部进池）：",
            ]
            has = False
            for idx, r in enumerate(rules, start=1):
                keys = self._rule_content_types_raw({"content_types": r.get("digest_content_types")})
                if not keys:
                    continue
                has = True
                lines.append(f"  #{idx} | {self._rule_name(r)} | {self._content_types_text(keys)}")
            if not has:
                lines.append("（所有规则都是「全部进池」）")
            lines.append(
                "用法：/mf digest types <编号> <类型...>（如 /mf digest types 1 文字 图片）\n"
                "      /mf digest types <编号> all（全部进池）\n"
                "      /mf digest types <编号> inherit（同 all，重置为默认）\n"
                "类型与 /mf content list 一致：plain/command/image/face/record/video/file/at/other"
            )
            yield event.plain_result("\n".join(lines))
            return

        parts = args.split()
        rid = parts[0]
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        if len(parts) == 1:
            keys = self._rule_content_types_raw({"content_types": rule.get("digest_content_types")})
            yield event.plain_result(
                f"📋 规则 #{rid}（{self._rule_name(rule)}）进池类型："
                f"{self._content_types_text(keys) if keys else '全部（规则转发的内容都进池）'}\n"
                f"用法：/mf digest types {rid} <类型...|all|inherit>"
            )
            return
        arg = parts[1].strip().lower()
        if arg == "inherit" or arg == "all":
            rule.pop("digest_content_types", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(
                f"✅ 规则 #{rid}（{self._rule_name(rule)}）进池类型已重置为「全部进池」"
            )
            return
        types, err = self._parse_content_type_args(parts[1:])
        if types is None:
            yield event.plain_result(err)
            return
        rule["digest_content_types"] = [k for k in CONTENT_TYPES if k in types]
        self.config["rules"] = rules
        self.config.save_config()
        yield event.plain_result(
            f"✅ 规则 #{rid}（{self._rule_name(rule)}）进池类型已设为：{self._content_types_text(types)}\n"
            f"  只有这些类型会攒进汇总池，其余类型照常立即 / 按队列发出"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("min")
    async def cmd_digest_min(self, event: AstrMessageEvent, count: str = ""):
        """设置合并门槛：攒够多少条才合并成一条记录（少于此数逐条单独发）"""
        args = (count or "").strip()
        if not args:
            yield event.plain_result(
                f"📋 当前合并门槛：{self._digest_merge_min_label()}\n"
                f"用法：/mf digest min <条数>（1=总是合并；0 与 1 等价）"
            )
            return
        try:
            val = int(args)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result("❌ 合并门槛必须是非负整数（条），如 /mf digest min 3")
            return
        self._conf_set("digest_merge_min_count", val)
        self.config.save_config()
        yield event.plain_result(f"✅ 合并门槛已设为：{self._digest_merge_min_label()}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("set")
    async def cmd_digest_set(self, event: AstrMessageEvent, rid: str, minutes: str = ""):
        """设置某条规则的汇总周期（分钟），0=关闭该规则汇总，inherit=重置为继承全局"""
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            yield event.plain_result(f"❌ 规则 #{rid} 不存在")
            return
        arg = (minutes or "").strip().lower()
        if not arg:
            cur = self._digest_interval_for(rule)
            yield event.plain_result(
                f"📋 规则 #{rid}（{self._rule_name(rule)}）汇总周期："
                f"{'⏱' + str(cur) + ' 分钟' if cur > 0 else '关闭'}\n"
                f"用法：/mf digest set {rid} <分钟|inherit>"
            )
            return
        if arg == "inherit":
            rules[idx].pop("digest_interval_minutes", None)
            self.config["rules"] = rules
            self.config.save_config()
            yield event.plain_result(
                f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）汇总周期已重置为继承全局默认"
            )
            return
        try:
            val = int(arg)
            if val < 0:
                raise ValueError
        except ValueError:
            yield event.plain_result(
                f"❌ 用法：/mf digest set <编号> <分钟|inherit>，如 /mf digest set {rid} 60"
            )
            return
        rules[idx]["digest_interval_minutes"] = val
        self.config["rules"] = rules
        self.config.save_config()
        desc = f"⏱{val} 分钟" if val > 0 else "关闭（该规则恢复普通转发）"
        yield event.plain_result(f"✅ 规则 #{rid}（{self._rule_name(rules[idx])}）汇总周期已设为 {desc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("flush")
    async def cmd_digest_flush(self, event: AstrMessageEvent):
        """立即把各汇总池攒下的消息发出去（不等周期到点）"""
        total = self._digest_total_count()
        if total <= 0:
            yield event.plain_result("📭 当前没有攒下的消息，无需发送")
            return
        done, skipped = await _digest._digest_flush_all(self)
        rest = self._digest_total_count()
        lines = [f"📤 已立即发送 {done} 个汇总池（共 {total} 条消息入队发送）"]
        if skipped:
            lines.append(f"  ⏳ {skipped} 个池子正在发送中，已跳过（稍后自动完成）")
        if rest:
            lines.append(f"  ⚠️ 仍有 {rest} 条未发出（发送失败，保留到下一轮重试）")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @digest.command("clear")
    async def cmd_digest_clear(self, event: AstrMessageEvent):
        """清空汇总池：丢弃所有攒下但还没发的消息"""
        n = self._digest_clear()
        yield event.plain_result(f"🗑️ 已清空定时汇总池（丢弃 {n} 条待发消息）")

    def _clear_media_cache(self) -> int | None:
        return _queue._clear_media_cache(self)

    async def _resolve_file_urls(self, event: AstrMessageEvent, chain):
        return await _forward_flow._resolve_file_urls(self, event, chain)

    def _target_platform_type(self, target: str) -> str:
        return _forward_flow._target_platform_type(self, target)

    def _degrade_forward_for_target(self, chain: list, target: str) -> list:
        return _forward_flow._degrade_forward_for_target(self, chain, target)

    # ----- 合并转发：协议端原生转发（默认启用，同协议端时优先） -----

    def _conf_bool(self, key: str, default: bool) -> bool:
        return _config._conf_bool(self, key, default)

    def _forward_send_mode(self) -> str:
        return _config._forward_send_mode(self)

    def _native_forward_enabled(self) -> bool:
        return _config._native_forward_enabled(self)

    def _forward_card_auto_rebuild(self) -> bool:
        return _config._forward_card_auto_rebuild(self)

    def _same_platform_instance(self, event: AstrMessageEvent, target: str) -> bool:
        return _forward_flow._same_platform_instance(self, event, target)

    def _native_forward_ready(self, event: AstrMessageEvent, chain, target: str) -> bool:
        return _forward_flow._native_forward_ready(self, event, chain, target)

    def _bot_of_platform(self, platform_id: str):
        return _forward_flow._bot_of_platform(self, platform_id)

    async def _probe_card_restorable(self, bot, raw: str) -> bool:
        return await _forward_flow._probe_card_restorable(self, bot, raw)

    async def _record_card_state(self, bot, message_id: str) -> str:
        return await _forward_flow._record_card_state(self, bot, message_id)

    # 上一次原生转发放弃是否因为「记录里含聊天记录卡片」。
    # 队列路径据此在回退时换用入队时备好的「卡片已还原」链；
    # 卡片是否还原本身由 forward_card_auto_rebuild 决定，这里不做强制。
    _native_card_blocked: bool = False

    async def _forward_by_message_id(self, bot, message_id: str, target: str) -> bool:
        return await _forward_flow._forward_by_message_id(self, bot, message_id, target)

    async def _send_native_forward(self, event: AstrMessageEvent, target: str) -> bool:
        return await _forward_flow._send_native_forward(self, event, target)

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
        return _config._should_at_lookup(self, rule)

    def _at_lookup_ttl(self) -> int:
        return _config._at_lookup_ttl(self)

    def _member_cache_get(self, group_id: str):
        return _forward_flow._member_cache_get(self, group_id)

    def _member_cache_put(self, group_id: str, name_map: dict, id_map: dict, unique_map: dict | None=None):
        return _forward_flow._member_cache_put(self, group_id, name_map, id_map, unique_map)

    def _aiocqhttp_adapters(self) -> list:
        return _forward_flow._aiocqhttp_adapters(self)

    async def _fetch_group_member_list(self, group_id: str, quiet: bool=False):
        return await _forward_flow._fetch_group_member_list(self, group_id, quiet)

    async def _get_group_member_name_map(self, group_id: str, quiet: bool=False):
        return await _forward_flow._get_group_member_name_map(self, group_id, quiet)

    async def _group_unique_name_map(self, group_id: str) -> dict:
        return await _forward_flow._group_unique_name_map(self, group_id)

    async def _forward_name_book(self) -> dict:
        return await _forward_flow._forward_name_book(self)

    async def _build_forward_name_book(self) -> dict:
        return await _forward_flow._build_forward_name_book(self)

    async def _forward_node_name_map(self, group_id: str) -> dict:
        return await _forward_flow._forward_node_name_map(self, group_id)

    async def _resolve_at_mentions(self, chain, target: str) -> list:
        return await _forward_flow._resolve_at_mentions(self, chain, target)

    def _command_name(self, event: AstrMessageEvent) -> str | None:
        return _filters._command_name(self, event)

    def _should_forward(self, event: AstrMessageEvent, rule: dict=None) -> bool:
        return _filters._should_forward(self, event, rule)

    def _should_forward_by_sender(self, event: AstrMessageEvent, rule: dict) -> bool:
        return _filters._should_forward_by_sender(self, event, rule)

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
        return _config._should_download_media(self, rule)

    # 配置分组：扁平 key → (分组名, 组内 key)。schema 改为 object 分组后配置变成
    # 嵌套结构，读写必须走分组路径；此处集中映射，避免散落的 config 访问各写一遍。
    _CONFIG_GROUPS: dict[str, tuple[str, ...]] = {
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
        "queue_batch_targets": ("queue", "queue_batch_targets"),
        "queue_media_retention_hours": ("queue", "queue_media_retention_hours"),
        "digest_enabled": ("queue", "digest_settings", "digest_enabled"),
        "default_digest_interval_minutes": ("queue", "digest_settings", "default_digest_interval_minutes"),
        "digest_merge_min_count": ("queue", "digest_settings", "digest_merge_min_count"),
        "digest_summary_mode": ("queue", "digest_settings", "digest_summary_mode"),
        "digest_header_template": ("queue", "digest_settings", "digest_appearance", "digest_header_template"),
        "digest_forward_source": ("queue", "digest_settings", "digest_appearance", "digest_forward_source"),
        "digest_forward_prompt": ("queue", "digest_settings", "digest_appearance", "digest_forward_prompt"),
        "digest_forward_nickname": ("queue", "digest_settings", "digest_appearance", "digest_forward_nickname"),
        "digest_forward_uin": ("queue", "digest_settings", "digest_appearance", "digest_forward_uin"),
        "digest_preserve_forward": ("queue", "digest_settings", "digest_preserve_forward"),
        "record_chat_preview": ("enhance", "record_chat_preview"),
        "download_media_before_send": ("enhance", "download_media_before_send"),
        "at_nickname_lookup": ("enhance", "at_nickname_lookup"),
        "at_nickname_lookup_cache_ttl": ("enhance", "at_nickname_lookup_cache_ttl"),
        "at_passthrough_extra_platforms": ("enhance", "at_passthrough_extra_platforms"),
        "platform_names": ("enhance", "platform_names"),
    }

    def _conf_get(self, key: str, default=None):
        return _config._conf_get(self, key, default)

    def _conf_set(self, key: str, value) -> None:
        return _config._conf_set(self, key, value)

    def _card_preview_mode(self) -> str:
        return _config._card_preview_mode(self)

    def _forward_total_depth(self) -> int:
        return _config._forward_total_depth(self)

    def _forward_max_depth(self) -> int:
        return _config._forward_max_depth(self)

    def _forward_avatar_enabled(self) -> bool:
        return _config._forward_avatar_enabled(self)

    def _queue_interval_for(self, rule: dict) -> int:
        return _config._queue_interval_for(self, rule)

    def _cooldown_for(self, rule: dict) -> int:
        return _config._cooldown_for(self, rule)

    def _cooldown_ignored(self, rule: dict) -> bool:
        return _config._cooldown_ignored(self, rule)

    def _queue_global_max(self) -> int:
        return _queue._queue_global_max(self)

    def _queue_localize_mode(self) -> str:
        return _config._queue_localize_mode(self)

    def _queue_localize_label(self) -> str:
        return _config._queue_localize_label(self)

    def _queue_pacing_mode(self) -> str:
        return _config._queue_pacing_mode(self)

    def _queue_pacing_label(self) -> str:
        return _config._queue_pacing_label(self)

    def _queue_batch_targets(self) -> bool:
        return _config._queue_batch_targets(self)

    def _queue_batch_label(self) -> str:
        return _config._queue_batch_label(self)

    def _queue_due_at(self, bucket_key: str, q) -> float:
        return _queue._queue_due_at(self, bucket_key, q)

    def _queue_next_send_at(self, bucket_key: str, send_started: float, interval: float) -> float:
        return _queue._queue_next_send_at(self, bucket_key, send_started, interval)

    def _rule_queue_max_size(self, rule: dict) -> int:
        return _config._rule_queue_max_size(self, rule)

    def _queue_total_size(self) -> int:
        return _queue._queue_total_size(self)

    def _rule_queue(self, rule_key: str) -> asyncio.Queue:
        return _queue._rule_queue(self, rule_key)

    def _queued_count_for_rule(self, rule_key: str) -> int:
        return _queue._queued_count_for_rule(self, rule_key)

    def _dec_queue_count(self, rule_key: str):
        return _queue._dec_queue_count(self, rule_key)

    def _rule_queue_max_size_for_key(self, rule_key: str) -> int:
        return _queue._rule_queue_max_size_for_key(self, rule_key)

    def _queue_rule_table_lines(self) -> list:
        return _queue._queue_rule_table_lines(self)

    def _queue_status_text(self) -> str:
        return _queue._queue_status_text(self)

    def _start_queue_flush(self) -> int:
        return _queue._start_queue_flush(self)

    def _queue_flush_needs_confirm(self) -> bool:
        return _queue._queue_flush_needs_confirm(self)

    def _queue_flush_should_execute(self) -> bool:
        return _queue._queue_flush_should_execute(self)

    def _flush_snapshot_pending(self) -> bool:
        return _queue._flush_snapshot_pending(self)

    def _clear_queue_now(self) -> tuple[int, int | None]:
        return _queue._clear_queue_now(self)

    def _queue_reconcile_buckets(self) -> tuple[int, int]:
        return _queue._queue_reconcile_buckets(self)

    async def _queue_flush_guard(self) -> None:
        return await _queue._queue_flush_guard(self)

    def _enqueue_send(self, target: str, result: MessageEventResult, interval: int, sanitized_chain, header_text: str, has_media: bool, use_proxy: bool, proxy_url, rule_key: str='', rule_label: str='', rule_name: str='', source_umo: str='', trace_id: str='', native_forward: dict | None=None, card_rebuilt_chain: list | None=None, arrived_at: float | None=None, batch: str=''):
        return _queue._enqueue_send(self, target, result, interval, sanitized_chain, header_text, has_media, use_proxy, proxy_url, rule_key, rule_label, rule_name, source_umo, trace_id, native_forward, card_rebuilt_chain, arrived_at, batch)

    def _load_persisted_queue(self) -> list:
        return _queue._load_persisted_queue(self)

    def _save_persisted_queue(self, items: list):
        return _queue._save_persisted_queue(self, items)

    def _remove_persisted_item(self, uid: str):
        return _queue._remove_persisted_item(self, uid)

    def _restore_persisted_queue(self):
        return _queue._restore_persisted_queue(self)

    async def _queue_worker(self):
        return await _queue._queue_worker(self)

    def _has_live_queue_task(self, bucket_key: str) -> bool:
        return _queue._has_live_queue_task(self, bucket_key)

    def _forget_queue_task(self, bucket_key: str, task: asyncio.Task) -> None:
        return _queue._forget_queue_task(self, bucket_key, task)

    async def _send_queue_batch(self, bucket_key: str, items: list[dict], send_started: float,
                                epoch: int | None = None) -> None:
        return await _queue._send_queue_batch(self, bucket_key, items, send_started, epoch=epoch)

    async def _card_rebuilt_chain_for_queue(self, event, sanitized_chain, target: str, at_lookup: bool, at_passthrough: set) -> list | None:
        return await _queue._card_rebuilt_chain_for_queue(self, event, sanitized_chain, target, at_lookup, at_passthrough)

    async def _send_queued_native(self, item: dict) -> bool:
        return await _queue._send_queued_native(self, item)

    async def _send_queued_item(self, item: dict):
        return await _queue._send_queued_item(self, item)

    # ----- 定时队列池（定时汇总）：攒一批消息按周期合并成一条聊天记录发出 -----

    def _digest_interval_for(self, rule: dict) -> int:
        return _config._digest_interval_for(self, rule)

    def _digest_interval_configured(self, rule: dict) -> int:
        return _config._digest_interval_configured(self, rule)

    def _digest_merge_min_count(self) -> int:
        return _config._digest_merge_min_count(self)

    def _digest_merge_min_label(self) -> str:
        return _config._digest_merge_min_label(self)

    def _digest_preserve_forward(self) -> bool:
        return _config._digest_preserve_forward(self)

    def _rule_digest_preserve_forward(self, rule: dict) -> bool:
        return _config._rule_digest_preserve_forward(self, rule)

    def _digest_unpooled_interval_for(self, rule: dict) -> int:
        return _config._digest_unpooled_interval_for(self, rule)

    def _digest_also_send_for(self, rule: dict) -> bool:
        return _config._digest_also_send_for(self, rule)

    def _digest_summary_mode(self) -> str:
        return _config._digest_summary_mode(self)

    def _digest_summary_mode_label(self) -> str:
        return _config._digest_summary_mode_label(self)

    def _digest_header_template(self) -> str:
        return _config._digest_header_template(self)

    def _digest_header_disabled(self) -> bool:
        return _config._digest_header_disabled(self)

    def _digest_forward_source(self) -> str:
        return _config._digest_forward_source(self)

    def _digest_forward_prompt(self) -> str:
        return _config._digest_forward_prompt(self)

    def _digest_forward_identity(self) -> tuple[str, str]:
        return _config._digest_forward_identity(self)

    def _digest_daily_at_for(self, rule: dict) -> str:
        return _config._digest_daily_at_for(self, rule)

    def _digest_daily_at_configured(self, rule: dict) -> str:
        return _config._digest_daily_at_configured(self, rule)

    def _digest_next_daily_ts(self, hhmm: str, now: float | None = None) -> float:
        return _config._digest_next_daily_ts(self, hhmm, now)

    def _digest_also_send(self, rule: dict) -> bool:
        return _config._digest_also_send(self, rule)

    def _digest_enqueue(self, target: str, chain: list, header_text: str, **kwargs) -> bool:
        return _digest._digest_enqueue(self, target, chain, header_text, **kwargs)

    def _digest_restore(self) -> None:
        return _digest._digest_restore(self)

    def _digest_reconcile_pools(self) -> tuple[int, int]:
        return _digest._digest_reconcile_pools(self)

    async def _digest_worker(self):
        return await _digest._digest_worker(self)

    async def _digest_flush(self, key: str) -> bool:
        return await _digest._digest_flush(self, key)

    def _digest_total_count(self) -> int:
        return _digest._digest_total_count(self)

    def _digest_pool_lines(self) -> list:
        return _digest._digest_pool_lines(self)

    def _digest_status_text(self) -> str:
        return _digest._digest_status_text(self)

    def _digest_clear(self) -> int:
        return _digest._digest_clear(self)

    def _cleanup_old_media(self):
        return _queue._cleanup_old_media(self)

    async def _periodic_cleanup(self):
        return await _queue._periodic_cleanup(self)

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
            logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 转发逻辑异常: {e}")

    def _forward_order_lock(self, source_umo: str) -> asyncio.Lock:
        return _forward_flow._forward_order_lock(self, source_umo)

    def _release_forward_order_lock(self, source_umo: str) -> None:
        return _forward_flow._release_forward_order_lock(self, source_umo)

    async def _forward_event(self, event: AstrMessageEvent, source_umo: str, rules: list[tuple[int, dict]], command_name: str | None, is_command: bool, arrived_at: float | None=None) -> None:
        return await _event_flow._forward_event(self, event, source_umo, rules, command_name, is_command, arrived_at)

    # ---- LLM 自然语言工具（function calling）----
    # 只读工具对所有成员开放；写操作工具在工具内再校验一次管理员——AstrBot 插件工具
    # 默认对 member 开放，命令层的 @filter.permission_type(ADMIN) 不会作用到 LLM 工具。
    def _llm_require_admin(self, event: AstrMessageEvent, action: str) -> str | None:
        """写操作工具的权限闸：管理员返回 None，非管理员返回权限不足提示。"""
        if bool(event.is_admin()):
            return None
        return (
            f"[权限不足]「{action}」属于管理员操作，仅管理员可执行。"
            "可让管理员来操作，或改用只读查询（查看队列 / 汇总 / 规则状态）。"
        )

    @filter.llm_tool("mf_help")
    async def llm_mf_help(self, event: AstrMessageEvent) -> str:
        """查看本消息转发插件（MsgForward）能用自然语言完成哪些操作。

        当用户询问这个转发插件能做什么、有什么功能、怎么用，或不清楚如何表达诉求时调用。
        只返回能力概览与口语示例，不做任何修改。
        """
        return (
            "MsgForward 消息转发插件：在不同聊天平台/会话之间同步转发消息。"
            "可用自然语言完成的操作：\n"
            "1) 发送队列：查看队列状态与积压、把积压消息立即发出、暂停/恢复队列、清空队列。\n"
            "2) 定时汇总池：查看汇总状态、把攒下的消息立即发出、清空汇总池。\n"
            "3) 转发规则：查看规则列表、启用/停用某条规则、删除某条规则。\n"
            "口语示例：“把发送队列里的消息立即发出来”“队列积压多少了”“暂停一下队列”"
            "“把汇总池里攒的消息现在发出去”“看看有哪些转发规则”“把第 2 条规则停用”。\n"
            "更复杂的配置（新增绑定、冷却、过滤、内容类型、汇总周期等）请用 /mf 指令或 WebUI。"
        )

    @filter.llm_tool("mf_queue_status")
    async def llm_mf_queue_status(self, event: AstrMessageEvent) -> str:
        """查看发送队列状态：总开关、是否暂停、默认间隔、上限、当前积压条数与各规则队列情况。

        当用户询问队列积压了多少、队列是否在运行/被暂停、队列配置时调用。只读，不修改状态。
        """
        return self._queue_status_text()

    @filter.llm_tool("mf_queue_flush")
    async def llm_mf_queue_flush(self, event: AstrMessageEvent) -> str:
        """立即把发送队列里积压的消息全部发出去（绕过队列间隔节流，一次排空）。

        当用户明确要求把【发送队列】的积压“现在/立即发出来、别再等了”时调用。
        【重要】这是“发送队列”，不是“定时汇总池”。若用户只说“把队列/攒的消息发出来”
        且已开启定时汇总，应优先调用 mf_digest_control（action=flush）发汇总池；
        只有用户明确指发送队列、且要一次性全部刷出时才用本工具。
        当定时汇总（队列池）已启用时，第一次调用不会发送，只返回确认提示；等用户再次
        表示要发同一件事时，再调用一次本工具（60 秒内有效）才会真正排空。不要自行重复调用。
        """
        denied = self._llm_require_admin(event, "立即排空发送队列")
        if denied:
            return denied
        n = self._queue_total_size()
        if n <= 0:
            self._queue_flush_pending_at = None
            return "发送队列当前没有积压，无需发送。"
        if not self._queue_flush_should_execute():
            m = self._digest_total_count()
            return (
                "⚠️ 已开启定时汇总（队列池），需要先区分要发哪个：\n"
                f"· 发送队列积压 {n} 条（立即全部发出会一次性刷出这些消息）\n"
                f"· 定时汇总池攒了 {m} 条（若用户想提前发攒下的消息，应调用 mf_digest_control，action=flush）\n"
                "请把以上区分转达给用户并询问要发哪个。若用户确认要发【发送队列】的全部积压，"
                "请让用户再明确回复一次，收到后再调用本工具（60 秒内有效）；不要自行重复调用。"
            )
        was_paused = self._queue_paused
        self._start_queue_flush()
        tail = "（已自动解除暂停）" if was_paused else ""
        return f"已触发立即排空：共 {n} 条积压消息将绕过间隔节流逐条发出{tail}。"

    @filter.llm_tool("mf_queue_control")
    async def llm_mf_queue_control(self, event: AstrMessageEvent, action: str) -> str:
        """控制发送队列：暂停消费、恢复消费或清空积压。

        当用户要求暂停队列、恢复队列、清空/丢弃队列积压时调用。

        Args:
            action (string): 操作类型，必须是三者之一：'pause'（暂停队列消费）、'resume'（恢复队列消费）、'clear'（清空积压队列并清理媒体缓存）。
        """
        denied = self._llm_require_admin(event, "控制发送队列")
        if denied:
            return denied
        act = (action or "").strip().lower()
        if act == "pause":
            if self._queue_paused:
                return "发送队列已处于暂停状态。"
            self._queue_paused = True
            return f"已暂停发送队列，当前积压 {self._queue_total_size()} 条暂不发送。"
        if act == "resume":
            if not self._queue_paused:
                return "发送队列未处于暂停状态。"
            self._queue_paused = False
            self._queue_wake.set()
            return f"已恢复发送队列，继续发送积压的 {self._queue_total_size()} 条消息。"
        if act == "clear":
            n, cache_deleted = self._clear_queue_now()
            extra = f"，并清理 {cache_deleted} 个媒体缓存文件" if cache_deleted is not None else ""
            return f"已清空发送队列，丢弃 {n} 条积压消息{extra}。"
        return "参数 action 无效，只能是 pause / resume / clear。"

    @filter.llm_tool("mf_digest_status")
    async def llm_mf_digest_status(self, event: AstrMessageEvent) -> str:
        """查看定时汇总池状态：总开关、默认周期、合并门槛、待发条数与各汇总池情况。

        当用户询问定时汇总/汇总池的状态、攒了多少条、下一轮什么时候发时调用。只读，不修改状态。
        """
        return self._digest_status_text()

    @filter.llm_tool("mf_digest_control")
    async def llm_mf_digest_control(self, event: AstrMessageEvent, action: str) -> str:
        """控制定时汇总池：立即把攒下的消息发出去，或清空丢弃。

        当用户说“把汇总池/攒着的消息现在发出来（不等周期到点）”时用 'flush'；
        当用户说“清空/丢弃还没发的汇总消息”时用 'clear'。
        【优先原则】已开启定时汇总时，用户笼统说“把队列/攒的消息发出来”应优先用本工具发汇总池，
        而不是 mf_queue_flush（发送队列）。两者的区别先跟用户讲清楚再动手。

        Args:
            action (string): 操作类型：'flush'（立即发送各汇总池攒下的消息）、'clear'（清空各汇总池、丢弃待发消息）。
        """
        denied = self._llm_require_admin(event, "操作定时汇总池")
        if denied:
            return denied
        act = (action or "").strip().lower()
        if act == "flush":
            total = self._digest_total_count()
            if total <= 0:
                return "定时汇总池当前没有攒下的消息，无需发送。"
            done, skipped = await _digest._digest_flush_all(self)
            rest = self._digest_total_count()
            lines = [f"已立即发送 {done} 个汇总池（共 {total} 条消息入队发送）。"]
            if skipped:
                lines.append(f"{skipped} 个池子正在发送中，已跳过，稍后自动完成。")
            if rest:
                lines.append(f"仍有 {rest} 条未发出（发送失败，保留到下一轮重试）。")
            return "\n".join(lines)
        if act == "clear":
            n = self._digest_clear()
            return f"已清空定时汇总池，丢弃 {n} 条待发消息。"
        return "参数 action 无效，只能是 flush / clear。"

    @filter.llm_tool("mf_rules_list")
    async def llm_mf_rules_list(self, event: AstrMessageEvent, scope: str = "current") -> str:
        """查看转发规则列表，可只看当前会话的规则或全部规则。

        当用户询问有哪些转发规则、当前有哪些规则、规则状态时调用。

        Args:
            scope (string): 'current'（默认，只看当前会话相关的规则）或 'all'（列出全部规则）。
        """
        show_all = (scope or "").strip().lower() in ("all", "全部")
        current_umo = str(event.unified_msg_origin)
        return self._rules_view_text(current_umo, show_all=show_all)

    @filter.llm_tool("mf_rule_toggle")
    async def llm_mf_rule_toggle(self, event: AstrMessageEvent, rule_id: str) -> str:
        """启用或停用一条转发规则（按规则编号切换其启用状态）。

        当用户要求启用/停用某条转发规则时调用；规则编号来自规则列表。

        Args:
            rule_id (string): 规则编号，1 开始的整数（以 mf_rules_list 显示的编号为准）。
        """
        denied = self._llm_require_admin(event, "启用/停用转发规则")
        if denied:
            return denied
        rid = str(rule_id or "").strip()
        if not rid:
            return "请提供要启用/停用的规则编号，可先用 mf_rules_list 查看规则列表。"
        msg = self._toggle_rule_field(rid, "enabled", "已启用", "已停用")
        if msg is None:
            return f"规则 #{rid} 不存在，请用 mf_rules_list 查看有效编号。"
        return msg

    @filter.llm_tool("mf_rule_delete")
    async def llm_mf_rule_delete(self, event: AstrMessageEvent, rule_id: str) -> str:
        """删除一条转发规则（按规则编号）。

        当用户明确要求删除某条转发规则时调用；删除不可恢复，编号来自规则列表。

        Args:
            rule_id (string): 要删除的规则编号，1 开始的整数。
        """
        denied = self._llm_require_admin(event, "删除转发规则")
        if denied:
            return denied
        rid = str(rule_id or "").strip()
        if not rid:
            return "请提供要删除的规则编号，可先用 mf_rules_list 查看规则列表。"
        rules, idx, rule = self._get_rule(rid)
        if rule is None:
            return f"规则 #{rid} 不存在，请用 mf_rules_list 查看有效编号。"
        removed = rules.pop(idx)
        self.config["rules"] = rules
        self.config.save_config()
        merged, dropped = self._digest_reconcile_pools()
        tail = ""
        if dropped:
            tail = f"其待汇总的 {dropped} 条消息已一并丢弃。"
        elif merged:
            tail = "其待汇总消息已并入同来源规则的汇总池。"
        qmoved, qdropped = self._queue_reconcile_buckets()
        if qdropped:
            tail += f"其发送队列里的 {qdropped} 条待发消息已丢弃。"
        elif qmoved:
            tail += f"其发送队列里的 {qmoved} 条待发消息已改投同来源规则的新目标。"
        return f"已删除规则 #{rid}（{self._rule_name(removed)}）。{tail}"

    # ----- WebUI 转发面板（views/forward_panel）-----

    async def api_panel_state(self) -> object:
        return await _panel._api_state(self)

    async def api_panel_settings(self) -> object:
        return await _panel._api_settings(self)

    async def api_panel_umos(self) -> object:
        return await _panel._api_umos(self)

    async def api_panel_records(self) -> object:
        return await _panel._api_records(self)

    async def api_panel_action(self) -> object:
        return await _panel._api_action(self)

    async def api_panel_media(self) -> object:
        return await _panel._api_media(self)

    async def terminate(self):
        # 把内存里还没落盘的转发记录补写一次（节流窗口内的最后几条）
        handle = getattr(self, "_track_flush_handle", None)
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass
            self._track_flush_handle = None
        _tracker._track_save(self, force=True)
        # 只 cancel 不 await 会留下 "Task was destroyed but it is pending"，
        # 且正在进行的落盘可能没跑完；统一取消后等它们收尾
        pending: list[asyncio.Task] = []
        for attr in ("_queue_worker_task", "_queue_flush_guard_task",
                     "_digest_worker_task", "_cleanup_task"):
            task = getattr(self, attr, None)
            if task is not None:
                pending.append(task)
        # 各规则桶的在途发送任务由 worker 派生，worker 取消后需单独收尾
        bucket_tasks = [
            task
            for tasks in list(getattr(self, "_queue_tasks", {}).values())
            for task in list(tasks)
        ]
        pending.extend(bucket_tasks)
        self._queue_tasks.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        logger.info("[astrbot_plugin_msg_forward_cc] MsgForward plugin terminated")
