import secrets
import time
from datetime import datetime, timedelta

from astrbot.api import logger

from ..domain.constants import (
    _DIGEST_MAX_MINUTES,
    _DIGEST_MERGE_MIN_COUNT_DEFAULT,
    _DIGEST_MIN_MINUTES,
    _FORWARD_SEND_MODES,
    _FORWARD_TOTAL_DEPTH,
    _FORWARD_TOTAL_DEPTH_LIMIT,
    _FORWARD_TOTAL_DEPTH_MIN,
)
from .forward import _normalize_card_preview_mode
from .chain import _schema_default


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
            logger.info("✅ [astrbot_plugin_msg_forward_cc] 已将旧版列表格式的 source_umo/target_umo 迁移为每行一条的文本格式")
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] UMO 字段迁移失败（不影响正常运行）：{e}")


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
                "✅ [astrbot_plugin_msg_forward_cc] 已将旧分组（media / at / platform）的配置迁移到 enhance"
            )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 配置分组迁移失败（不影响正常运行）：{e}")


_DIGEST_SUBGROUP_KEYS = (
    "digest_enabled",
    "default_digest_interval_minutes",
    "digest_merge_min_count",
    "digest_summary_mode",
    "digest_preserve_forward",
)


def _migrate_digest_subgroup(self) -> None:
    """把旧位置（queue 组里平铺）的定时汇总设置搬进 queue.digest_settings 子组。

    子组化后配置路径变化，不迁移的话用户这几项设置会静默回到默认值（比如把
    「保留原有聊天记录」从开变回关）。旧位置必须继续留在 schema 里（标记 invisible），
    否则 AstrBot 在插件初始化前就把值裁掉，这里读不到存量值。
    只补新子组里仍是默认值的键，不覆盖用户已在新位置写过的值。"""
    try:
        queue = self.config.get("queue")
        if not isinstance(queue, dict):
            return
        section = queue.get("digest_settings")
        if not isinstance(section, dict):
            section = {}
        changed = False
        for key in _DIGEST_SUBGROUP_KEYS:
            if key not in queue:
                continue
            old_val = queue[key]
            if old_val == _schema_default("queue", key):
                # 旧位置是默认值 → 没有用户意图需要保留
                continue
            if key in section and section[key] != _schema_default("queue.digest_settings", key):
                # 新位置已被用户改过 → 以新值为准
                continue
            section[key] = old_val
            changed = True
        if changed:
            queue["digest_settings"] = section
            self.config.save_config()
            logger.info(
                "✅ [astrbot_plugin_msg_forward_cc] 已将旧位置的定时汇总设置迁移到「定时汇总」子组"
            )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总子组迁移失败（不影响正常运行）：{e}")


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
            f"✅ [astrbot_plugin_msg_forward_cc] 已将旧的原生转发/卡片重建开关迁移为 forward_send_mode={new_mode}"
        )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 合并记录发送方式迁移失败（不影响正常运行）：{e}")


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
            f"✅ [astrbot_plugin_msg_forward_cc] 已将聊天记录层数设置从「再展开 {old_value} 层」迁移为「合计 {new_value} 层」"
        )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 聊天记录层数迁移失败（不影响正常运行）：{e}")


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
            "✅ [astrbot_plugin_msg_forward_cc] 队列发送节奏旧选项 independent 已改为 per_message（从实际发出算间隔）"
        )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列发送节奏迁移失败（不影响正常运行）：{e}")


def _migrate_forward_content_type(self) -> None:
    """把存量配置里的「其他」补上新的「聊天记录」类型。

    聊天记录从「其他」独立成 `forward` 之后，旧配置（全局默认 / 规则级）只勾了
    「其他」时会把聊天记录一并筛掉，升级后行为突然变化。迁移只在「勾了 other 但
    没有 forward」时补一项 forward，其余情况不动；改过才保存。"""
    try:
        changed = False
        default_types = self._conf_get("default_content_types", None)
        if isinstance(default_types, list) and "other" in default_types \
                and "forward" not in default_types:
            self._conf_set("default_content_types", [*default_types, "forward"])
            changed = True
        for rule in self.config.get("rules", []) or []:
            if not isinstance(rule, dict):
                continue
            types = rule.get("content_types")
            if isinstance(types, list) and "other" in types and "forward" not in types:
                rule["content_types"] = [*types, "forward"]
                changed = True
        if changed:
            save = getattr(self.config, "save_config", None)
            if callable(save):
                save()
            logger.info(
                "✅ [astrbot_plugin_msg_forward_cc] 内容类型新增「聊天记录」，已为勾选「其他」的旧配置补上"
            )
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 内容类型迁移失败（不影响正常运行）：{e}")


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


def _conf_get(self, key: str, default=None):
    """读取配置项（兼容分组结构与旧扁平结构）。

    schema 使用 object 分组后配置为嵌套 dict；旧配置或迁移未完成时仍是扁平键，
    两种情况都要能读到，避免升级后配置整体失效。

    另外兼容「分组被合并」的旧位置（media / at / platform → enhance）：
    `_migrate_config_groups` 已负责搬迁，这里兜底以防迁移被跳过或保存失败。"""
    path = self._CONFIG_GROUPS.get(key)
    if path:
        # 按 (分组[, 子分组], key) 逐层下钻，支持嵌套 object 子组
        node = self.config
        for part in path:
            if not isinstance(node, dict) or part not in node:
                node = None
                break
            node = node[part]
        if node is not None:
            return node
        # 兼容：子组化之前这些键可能还平铺在同组的 items 下（旧配置 / 未迁移）
        flat = self.config.get(path[0])
        if len(path) > 2 and isinstance(flat, dict) and path[-1] in flat:
            return flat[path[-1]]
        for legacy, keys in self._LEGACY_GROUP_MOVES.items():
            if key in keys:
                old_section = self.config.get(legacy)
                if isinstance(old_section, dict) and key in old_section:
                    return old_section[key]
    return self.config.get(key, default)


def _conf_set(self, key: str, value) -> None:
    """写入配置项（分组结构写入对应分组；旧扁平结构退回顶层写入）。"""
    path = self._CONFIG_GROUPS.get(key)
    if path:
        # 按 (分组[, 子分组], key) 逐层下钻创建，支持嵌套 object 子组
        node = self.config
        for part in path[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[path[-1]] = value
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


def _ensure_rule_ids(self) -> bool:
    """给配置里缺少稳定标识的规则补上 rule_id（只在内存/配置里生成，随配置保存）。

    规则标识不能再只由「来源=>目标」派生：两条来源 / 目标相同但设置不同的规则会
    撞成同一个键，汇总池和队列桶会混在一起（比如一条 30 分钟、一条 60 分钟）。
    补上 rule_id 后 `_rule_key` 会带上它，规则改名 / 排序 / 编辑都不会撞键。"""
    rules = self.config.get("rules")
    if not isinstance(rules, list):
        return False
    changed = False
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not str(rule.get("rule_id") or "").strip():
            rule["rule_id"] = secrets.token_hex(4)
            changed = True
    if changed:
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()
    return changed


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
    per_message：队列空闲满一个间隔时直接发（单条、久违的一条都是立即发），否则等到
           「上一条计划时刻 + 间隔」，连发时即 90s、180s、270s…；时刻入队时定死，
           本地重建 / 发送多久都不改它，桶内仍逐条串行（顺序不变）。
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
        "finish": "排队逐批发，发完再等满间隔",
        "start": "排队逐批发，从开始发送算间隔",
        "per_message": "空闲满一个间隔直接发，否则每批按间隔累加等",
    }.get(self._queue_pacing_mode(), "排队逐批发，从开始发送算间隔")


def _queue_batch_targets(self) -> bool:
    """多目标同批发送（配置 queue_batch_targets，默认开启）。

    开启时同一条源消息发往多个目标算「一批」：批内各目标连续发出（彼此不再各等
    一个间隔），队列间隔只在两条源消息之间生效；关闭时沿用旧行为，每个目标各占
    一次间隔（90s、180s、270s…），发送更分散、更不容易触发协议端风控。"""
    return self._conf_bool("queue_batch_targets", True)


def _queue_batch_label(self) -> str:
    """多目标同批发送的中文展示（/mf queue status 用）。"""
    if self._queue_batch_targets():
        return "🟢 开（同一消息的多个目标一起发，间隔按消息算）"
    return "⛔ 关（每个目标各等一次间隔）"


def _digest_interval_configured(self, rule: dict) -> int:
    """规则自己配置的定时汇总周期（分钟），不看总开关 digest_enabled。

    编辑器要拿它显示当前规则配置的模式与周期：总开关关闭时规则实际按普通流程走，
    但配置本身还在，不能因为「现在不生效」就报成 0——前端会以为这条规则没开汇总，
    保存时把周期 / 定点等配置一并清掉。"""
    val = rule.get("digest_interval_minutes")
    if val is None:
        val = self._conf_get("default_digest_interval_minutes", 0)
    try:
        minutes = int(val) if val else 0
    except (TypeError, ValueError):
        return 0
    if minutes <= 0:
        return 0
    return max(min(minutes, _DIGEST_MAX_MINUTES), _DIGEST_MIN_MINUTES)


def _digest_interval_for(self, rule: dict) -> int:
    """解析某条规则生效的定时汇总间隔（分钟），0 表示该规则不走定时汇总。

    规则未设置（键不存在）时继承全局 default_digest_interval_minutes；
    显式设置为 0 时关闭本规则的定时汇总，语义与 queue_interval_seconds 一致。
    全局总开关 digest_enabled 关闭时一律返回 0（规则退化为立即转发 / 普通队列）。
    返回值夹在 [_DIGEST_MIN_MINUTES, _DIGEST_MAX_MINUTES] 之间，避免手填 1 亿分钟。"""
    if not self._conf_bool("digest_enabled", True):
        return 0
    return self._digest_interval_configured(rule)


def _normalize_daily_at(value) -> str:
    """把每日定点时刻归一化为 HH:MM；空 / off / 非法值一律返回空串（关闭）。"""
    raw = str(value or "").strip()
    if not raw or raw.lower() in ("off", "none", "inherit"):
        return ""
    parts = raw.replace("：", ":").split(":")
    if len(parts) != 2:
        return ""
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return ""
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return f"{hour:02d}:{minute:02d}"


def _digest_daily_at_configured(self, rule: dict) -> str:
    """规则自己配置的每日定点时刻（HH:MM），不看总开关 digest_enabled。"""
    return _normalize_daily_at(rule.get("digest_daily_at"))


def _digest_daily_at_for(self, rule: dict) -> str:
    """解析某条规则生效的每日定点汇总时刻（HH:MM），空串表示不用每日定点。

    总开关 digest_enabled 关闭时一律返回空串；非法值忽略（按未设置处理），
    规范化成两位 24 小时制（9:5 → 09:05）。与 digest_interval_minutes 同时设置时
    由调用方决定优先级（汇总侧以每日定点为准）。"""
    if not self._conf_bool("digest_enabled", True):
        return ""
    return self._digest_daily_at_configured(rule)


def _digest_next_daily_ts(self, hhmm: str, now: float | None = None) -> float:
    """返回下一次到达 HH:MM 的 wall-clock 时间戳（今天已过就顺延到明天）。

    用本地时区换算；重启后由 port 的 due_at 直接比较，不依赖进程内定时器。"""
    normalized = _normalize_daily_at(hhmm)
    if not normalized:
        return 0.0
    hour, minute = (int(x) for x in normalized.split(":"))
    current = datetime.fromtimestamp(time.time() if now is None else now)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target.timestamp()


def _digest_summary_mode(self) -> str:
    """汇总提示（「📦 定时汇总 · …」）放在哪里：inside / separate / off。

    - inside（默认）：作为记录内部的第一个节点，不额外占一条消息；
    - separate：单独一条消息先发（旧行为，便于在会话里一眼看到汇总边界）；
    - off：完全不发，只发聊天记录本身。
    未知值回退 inside。"""
    mode = str(self._conf_get("digest_summary_mode", "inside") or "").strip().lower()
    if mode in ("separate", "off"):
        return mode
    return "inside"


def _digest_summary_mode_label(self) -> str:
    """汇总提示位置的中文展示（/mf digest status 用）。"""
    return {
        "inside": "放进聊天记录内部",
        "separate": "单独发一条消息",
        "off": "不显示",
    }.get(self._digest_summary_mode(), "放进聊天记录内部")


def _digest_header_template(self) -> str:
    """汇总提示的自定义文案模板（空=用内置文案，off / - = 不加这一行）。

    支持占位符 `{window}` / `{count}` / `{rule}` / `{sources}` / `{part}`，
    以及字面量 `\\n` 换行；其余字符原样输出。"""
    return str(self._conf_get("digest_header_template", "") or "").strip()


def _digest_header_disabled(self) -> bool:
    """汇总提示是否被模板显式关掉（模板填 off / - / none / false 时不加这一行）。"""
    return _digest_header_template(self).lower() in ("off", "-", "none", "false")


def _digest_forward_source(self) -> str:
    """合并记录卡片内部顶部标题（协议端 source），空=不传、用协议端默认。"""
    return str(self._conf_get("digest_forward_source", "") or "").strip()


def _digest_forward_prompt(self) -> str:
    """合并记录在会话中「外面」显示的文案（协议端 prompt），空=不传、用协议端默认。"""
    return str(self._conf_get("digest_forward_prompt", "") or "").strip()


def _digest_forward_identity(self) -> tuple[str, str]:
    """合并记录里统一的发送者身份 (昵称, QQ号)，空串表示该字段沿用原发送者。

    QQ 合并转发的节点头像由协议端按 QQ 号取，没法直接上传图片，所以「换头像」
    只能通过指定一个真实 QQ 号实现。"""
    name = str(self._conf_get("digest_forward_nickname", "") or "").strip()
    raw_uin = str(self._conf_get("digest_forward_uin", "") or "").strip()
    # 填 0 / default / - 表示「不引用真实账号」：节点 uin 统一填 0，头像交给协议端。
    # SnowLuma 对 uin=0 会回退成机器人自身账号（头像＝机器人头像），NapCat 一般
    # 直接显示 QQ 默认头像；空串仍然表示「沿用原发送者」。
    uin = "0" if raw_uin.lower() in ("0", "default", "none", "-", "默认", "无") else raw_uin
    return name, uin


def _digest_also_send(self, rule: dict) -> bool:
    """汇总期间是否照常转发（同一批消息既走普通流程、也进汇总池）。

    规则值可能是 bool 或字符串（"false" / "0" / "off"），按布尔语义解析；
    未设置或无法识别时返回 False（保持「汇总期间不单独转发」的默认行为）。"""
    val = rule.get("digest_also_send", False)
    if isinstance(val, str):
        return val.strip().lower() not in ("false", "0", "off", "no", "")
    return bool(val)


def _digest_merge_min_count(self) -> int:
    """定时汇总的「合并门槛」：本轮攒下的条数达到该值才合并成一条聊天记录。

    少于该值时逐条单独发。1（或更小）= 永远合并，只要池里有消息就打成一个记录。"""
    try:
        val = int(self._conf_get("digest_merge_min_count", _DIGEST_MERGE_MIN_COUNT_DEFAULT) or 0)
    except (TypeError, ValueError):
        val = _DIGEST_MERGE_MIN_COUNT_DEFAULT
    return max(val, 1)


def _digest_merge_min_label(self) -> str:
    """合并门槛的中文展示（/mf digest status 用）。"""
    n = self._digest_merge_min_count()
    if n <= 1:
        return "总是合并（不逐条发）"
    return f"≥{n} 条才合并，少于此数逐条单独发"


def _digest_preserve_forward(self) -> bool:
    """汇总时是否保留原有聊天记录（原样单独发，不塞进汇总记录）。

    这是**全局默认**；规则可在 `digest_preserve_forward` 里单独覆盖（见
    `_rule_digest_preserve_forward`）。开启后池里本身是合并转发的条目单独发出，
    普通消息仍合并成一条——比全部逐条拆分少发很多，也比记录套记录更好读。
    默认关闭 = 全部塞进汇总记录。"""
    return self._conf_bool("digest_preserve_forward", False)


def _digest_also_send_for(self, rule: dict) -> bool:
    """某条规则是否开启「汇总的同时照常转发」（`digest_also_send`）。

    这个开关决定池里的内容「能不能单独发」：关闭（默认）时池内内容只按周期汇总发出，
    发送失败也不拆成单条（见 `core/digest.py` 的 `_digest_flush`）。"""
    return bool(rule.get("digest_also_send", False))


def _rule_digest_preserve_forward(self, rule: dict) -> bool:
    """某条规则是否保留原有聊天记录：规则显式设置优先，否则继承全局。

    兼容旧版 bool 存储（True/False）与字符串 inherit/true/false。"""
    val = rule.get("digest_preserve_forward")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        if val == "true":
            return True
        if val == "false":
            return False
        # "inherit" 或其他值 → 继承全局
    return self._digest_preserve_forward()


def _digest_unpooled_interval_for(self, rule: dict) -> int:
    """定时汇总模式下，未进池内容（「进汇总池的内容类型」没勾中的）的发送间隔（秒）。

    0（默认）= 沿用原行为（普通流程：发送队列间隔 / 立即）；> 0 时这些内容走
    发送队列但用这个独立间隔限流，与 `queue_interval_seconds` 分开管理——定时
    汇总规则通常把队列间隔置 0，未进池内容需要单独设置节奏。"""
    val = rule.get("digest_unpooled_interval_seconds")
    try:
        seconds = int(val) if val else 0
    except (TypeError, ValueError):
        return 0
    return max(0, min(seconds, 86400))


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
