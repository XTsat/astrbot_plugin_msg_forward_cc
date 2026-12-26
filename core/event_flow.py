import secrets
import time

from astrbot.api.event import AstrMessageEvent
from astrbot.api import logger
from astrbot.core.message.components import Plain, Forward

from .chain import _at_passthrough_platforms, _sanitize_at_chain_for_target, _sanitize_chain_for_forward, _sanitize_file_chain_for_forward, _textify_at_chain
from .forward import _chain_has_media, _expand_forward_components, _is_single_forward_chain, _native_forward_message_id
from .content import _content_types_for, _digest_chain_for_types, _digest_types_for, _filter_chain_by_types, _should_attach_header
from .queue import _is_send_timeout, _send_with_timeout_retry
from .tracker import _chain_media, _chain_summary, _forward_record_preview, _track_forward
from ..utils.media import _prepare_chain_fallback, _prepare_chain_for_forward, _prepare_chain_for_queue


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
        # 同一条源消息发往多个目标时共享的标识：定时汇总按目标分池，规则目标变更
        # 校对时靠它识别「这些是同一批消息的副本」，避免重复投递
        digest_msg_id = f"{source_umo}#{time.time_ns()}#{secrets.token_hex(3)}"

        for rid, rule in rules:
            targets = self._umo_list(rule, "target_umo")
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
            # 定时汇总：周期（分钟）> 0 按滚动周期汇总；每日定点（HH:MM）按每天固定时刻
            # 汇总；两者都设时以每日定点为准（周期被忽略）。命中后消息先进汇总池。
            digest_minutes = self._digest_interval_for(rule)
            digest_daily_at = self._digest_daily_at_for(rule)
            digest_active = digest_minutes > 0 or bool(digest_daily_at)
            # 汇总同时照常转发：同一批消息照常走普通流程，另外再攒一份进汇总池
            digest_also_send = digest_active and self._digest_also_send(rule)
            # 定时汇总模式下「进汇总池的内容类型」没勾中的内容仍走普通流程；这些内容
            # 可用独立间隔限流（与发送队列间隔分开管理，0=沿用原行为）
            unpooled_interval = (
                self._digest_unpooled_interval_for(rule) if digest_active else 0
            )
            # 哪些内容类型进池：未配置=全部选中类型都进（旧行为）；配置了则只攒那几类，
            # 其余类型照常走普通流程（例如只让文字和图片进池，聊天记录直接发出去）
            digest_types = _digest_types_for(rule, allowed) if digest_active else set()
            digest_all_types = digest_types >= set(allowed)
            if digest_minutes > 0 and digest_daily_at:
                bump = getattr(self, "_digest_daily_warned", None)
                if bump is None:
                    bump = self._digest_daily_warned = set()
                if rule_key not in bump:
                    bump.add(rule_key)
                    logger.warning(
                        f"⚠️ [astrbot_plugin_msg_forward_cc] 规则 #{rid}（{self._rule_name(rule)}）"
                        f"同时设置了定时汇总周期 ⏱{digest_minutes} 分钟 与每日定点 📅{digest_daily_at}："
                        f"以每日定点为准，周期被忽略（/mf digest set {rid} 0 可关掉周期）"
                    )
            if digest_active and not digest_also_send and (queue_interval > 0 or cooldown_sec > 0):
                warned = getattr(self, "_digest_warned", None)
                if warned is None:
                    warned = self._digest_warned = set()
                if rule_key not in warned:
                    warned.add(rule_key)
                    skipped = []
                    if queue_interval > 0:
                        skipped.append(f"队列间隔 ⏳{queue_interval}s")
                    if cooldown_sec > 0:
                        skipped.append(f"冷却 ❄{cooldown_sec}s")
                    mode = f"每日 📅{digest_daily_at}" if digest_daily_at else f"⏱{digest_minutes} 分钟"
                    logger.warning(
                        f"⚠️ [astrbot_plugin_msg_forward_cc] 规则 #{rid}（{self._rule_name(rule)}）"
                        f"同时设置了定时汇总（{mode}）与 {' / '.join(skipped)}："
                        f"定时汇总优先，{'、'.join(skipped)}被跳过（汇总本身按时限流）。"
                        f"如只想逐条发送请关闭定时汇总（/mf digest set {rid} 0）"
                    )
            # 队列模式下冷却检查与写入都会被跳过（队列分支先于冷却检查 continue），冷却实际失效；
            # 同时配置两者容易误判，按 rule_key 只告警一次
            if queue_interval > 0 and cooldown_sec > 0 and rule_key not in self._cooldown_warned:
                self._cooldown_warned.add(rule_key)
                logger.warning(
                    f"⚠️ [astrbot_plugin_msg_forward_cc] 规则 #{rid}（{self._rule_name(rule)}）同时设置了冷却 ❄{cooldown_sec}s 与队列间隔 "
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
            # 头有两种形态：与正文拼在同一条消息里时补「\n\n\u200b」防连续换行；
            # 单独成一条消息发送时必须去掉这个尾巴，否则目标端会多出两个空行
            # 和不可见字符（原生转发、队列原生、汇总逐条都会单独发头）。
            header_text = ""
            if _should_attach_header(rule, allowed):
                header_text = self._format_origin_header(event, source_umo) + "\n\n\u200b"
            header_solo = header_text.rstrip("\n\u200b")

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

            # 多目标同批发送：同一条源消息的全部目标共用一个批次标识（一条规则一条消息
            # 一个批次），队列 worker 据此把它们当成一次发送节拍，不再每个目标各等一个间隔
            batch_id = f"{rule_key}#{secrets.token_hex(4)}"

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
                # 否则会把没选中的内容一起转过去。同理，规则没勾「聊天记录」
                # （合并转发所属的类型）时也不能走——那条路绕过了重建链路的类型筛选。
                native_ready = (
                    "forward" in allowed
                    and _is_single_forward_chain(sanitized_chain)
                    and self._native_forward_ready(event, sanitized_chain, target)
                )
                # 队列模式不在这里发：把协议端实例与源消息 ID 记进队列条目，
                # 由 worker 到点后先试原生转发、失败再回退重建（记录可能已撤回）
                # 定时汇总模式下默认不记原生转发信息：汇总出来的是重建的合并记录，
                # 协议端逐条搬运和「合并成一条记录」是两条互斥的路；开启 digest_also_send
                # 时普通流程照常走，原生信息对普通那条仍然有效
                queue_native_info = (
                    {
                        "platform_id": str(event.get_platform_id() or ""),
                        "message_id": _native_forward_message_id(event),
                    }
                    if native_ready and queue_interval > 0
                    and (digest_also_send or not digest_active)
                    else None
                )
                if native_ready and queue_interval <= 0 and (digest_also_send or not digest_active):
                    if cooldown_sec > 0 and time.time() < self._cooldowns.get(cd_key, 0):
                        continue
                    header_ok = True
                    if header_text:
                        # 重建链路里来源头本来就是单独一条消息（aiocqhttp 对 Nodes 逐段
                        # 发送），这里保持一致：先发头，再让协议端转发记录
                        try:
                            await self.context.send_message(
                                target, event.chain_result([Plain(text=header_solo)])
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
                            self._cooldowns[cd_key] = time.time() + cooldown_sec
                        _track_forward(
                            self, status="sent", via="native",
                            summary=_chain_summary(sanitized_chain), media=_chain_media(sanitized_chain),
                            chat_preview=_forward_record_preview(self, sanitized_chain),
                            source=source_umo, target=target, rule_label=f"#{rid}",
                            rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                        )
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

                # 定时汇总模式：消息先攒进池子，到点再合并成一条聊天记录发出。
                # 默认不立即发、不进队列、不占冷却（汇总本身就在按时限流）；
                # digest_also_send 开启时入池后继续走普通流程（两处都发）。
                # 媒体按 queue_localize_media 策略预算本地化：消息要在池子里等一个周期，
                # 源端临时文件与短效 URL 那时基本都失效了。
                digest_chain = None
                # 只攒指定类型时，入池链按同样的类型判定裁剪；裁完为空说明这条消息
                # 没有要进池的内容，直接走普通流程（不建池、不占池子上限）。
                # covers_all 表示这条消息的内容**全部**进了池——只有这时普通流程才不再发。
                digest_pool_chain = base_chain
                digest_pooling = digest_active
                digest_covers_all = digest_active and digest_all_types
                if digest_active and not digest_all_types:
                    digest_pool_chain = _digest_chain_for_types(base_chain, digest_types, is_command)
                    digest_pooling = bool(digest_pool_chain)
                    digest_covers_all = (
                        digest_pooling and len(digest_pool_chain) == len(base_chain)
                    )
                if digest_pooling:
                    digest_chain = digest_pool_chain
                    if self._queue_localize_mode() != "off":
                        try:
                            digest_chain = await _prepare_chain_for_queue(
                                digest_pool_chain, use_proxy=use_proxy, proxy_url=proxy_url,
                            )
                        except Exception as e:
                            logger.warning(
                                f"⚠️ [astrbot_plugin_msg_forward_cc] 定时汇总消息媒体本地化失败，"
                                f"按原链入池（到点发送失败会重试）：{e}"
                            )
                    # 池内条目在逐条 / 原生路径上会单独发头，传无尾版本
                    self._digest_enqueue(
                        target, digest_chain, header_solo,
                        rule_key=rule_key, rule_label=f"#{rid}",
                        rule_name=str(rule.get("remark") or "").strip(),
                        source_umo=source_umo,
                        msg_id=digest_msg_id,
                        sender_name=str(event.get_sender_name() or ""),
                        sender_id=str(event.get_sender_id() or ""),
                        interval_minutes=digest_minutes, daily_at=digest_daily_at,
                        has_media=await _has_media(),
                        show_source=not bool(rule.get("hide_header", self._conf_get("default_hide_header", False))),
                        use_proxy=use_proxy, proxy_url=proxy_url,
                        preserve_forward=self._rule_digest_preserve_forward(rule),
                        also_send=digest_also_send,
                    )
                    if not digest_also_send and digest_covers_all:
                        # 整条消息都进池：普通流程不再发（旧行为）
                        continue

                # 定时汇总模式下未进池的内容仍走普通流程：规则单独配置的「未进池内容的
                # 发送间隔」只作用于这些内容，优先级高于发送队列间隔，也不受发送队列
                # 总开关关闭影响（它是汇总侧自己的节奏设置）
                eff_interval = queue_interval
                if digest_active and not digest_also_send and unpooled_interval > 0:
                    eff_interval = unpooled_interval
                    if native_ready and queue_native_info is None:
                        queue_native_info = {
                            "platform_id": str(event.get_platform_id() or ""),
                            "message_id": _native_forward_message_id(event),
                        }

                # 队列模式：按 queue_localize_media 策略决定入队前是否本地化媒体，
                # 再交给后台 worker 按间隔依次转发
                if eff_interval > 0:
                    # 原生转发条目成功时根本用不到这份重建链（worker 先让协议端搬），
                    # 记录里几十张图在入队前白下载一遍还拖慢同群后续消息；auto/off
                    # 下直接复用源端链，真回退时再走发送侧的注册 / 重下 / 占位兜底。
                    if digest_chain is not None and digest_covers_all:
                        # 整条消息都进池时，汇总侧已按同一策略本地化过；共存模式下直接复用，
                        # 避免媒体下载两遍。只攒部分类型时池子链是裁剪过的，不能拿来发普通流程
                        queue_chain = digest_chain
                    else:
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
                            at_passthrough,
                        )
                    # 来源头必须并进入队链：worker 首次发送只发 result.chain，
                    # 头单独存在 header_text 里时只有原生转发与失败兜底才会补发，
                    # 正常重建链会整条丢掉来源信息（与 `_restore_persisted_queue` 对齐）
                    queued_chain = (
                        [Plain(text=header_text)] + queue_chain if header_text else queue_chain
                    )
                    self._enqueue_send(
                        target, event.chain_result(queued_chain), eff_interval,
                        base_chain, header_solo, await _has_media(),
                        use_proxy, proxy_url,
                        rule_key=rule_key, rule_label=f"#{rid}",
                        rule_name=str(rule.get("remark") or "").strip(),
                        source_umo=source_umo, trace_id=digest_msg_id,
                        native_forward=queue_native_info,
                        card_rebuilt_chain=card_rebuilt,
                        arrived_at=arrived_at,
                        # 同一条源消息的全部目标共用一个批次：到点一起发出，
                        # 队列间隔只在两条源消息之间生效（queue_batch_targets 关闭时被忽略）
                        batch=batch_id,
                    )
                    continue
                if cooldown_sec > 0 and time.time() < self._cooldowns.get(cd_key, 0):
                    continue
                try:
                    await self.context.send_message(target, event.chain_result(new_chain))
                    # 转发成功后设置冷却（现取时间：展开/下载可能已花掉几十秒）
                    if cooldown_sec > 0:
                        self._cooldowns[cd_key] = time.time() + cooldown_sec
                    _track_forward(
                        self, status="sent", via="direct",
                        summary=_chain_summary(new_chain), media=_chain_media(new_chain),
                        chat_preview=_forward_record_preview(self, new_chain),
                        source=source_umo, target=target, rule_label=f"#{rid}",
                        rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                    )
                except ValueError as e:
                    logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 不合法的 session 字符串，转发失败: {e}")
                    _track_forward(
                        self, status="failed", via="direct",
                        summary=_chain_summary(new_chain), media=_chain_media(new_chain),
                        chat_preview=_forward_record_preview(self, new_chain),
                        source=source_umo, target=target, rule_label=f"#{rid}",
                        rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                        detail=f"不合法的 session 字符串: {e}",
                    )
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
                                self._cooldowns[cd_key] = time.time() + cooldown_sec
                            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发超时（{first_err}），延迟后重试成功")
                            _track_forward(
                                self, status="sent", via="direct",
                                summary=_chain_summary(new_chain), media=_chain_media(new_chain),
                                chat_preview=_forward_record_preview(self, new_chain),
                                source=source_umo, target=target, rule_label=f"#{rid}",
                                rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                            )
                    if not sent_ok:
                        # 第一层降级：AstrBot 核心重新本地化所有媒体。
                        # 必须以 `base_chain`（已做 At 策略与跨平台降级）为底，
                        # 不能用 `_filtered_chain()`：那会把真实 At 与 Nodes 原样带回，
                        # 跨平台目标必然再失败、QQ 系还可能触发成员查询超时。
                        # 缓存里只存「无头的媒体链」，头按当前目标的 header 状态现拼。
                        try:
                            if fallback_chain is None:
                                fallback_chain = await _prepare_chain_for_forward(
                                    base_chain, use_proxy=use_proxy, proxy_url=proxy_url,
                                )
                            fallback_out = (
                                fallback_chain if not target_header
                                else [Plain(text=target_header)] + fallback_chain
                            )
                            await self.context.send_message(target, event.chain_result(fallback_out))
                            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发首次失败（{e}），已重新本地化媒体后重试成功")
                            if cooldown_sec > 0:
                                self._cooldowns[cd_key] = time.time() + cooldown_sec
                            _track_forward(
                                self, status="sent", via="direct",
                                summary=_chain_summary(fallback_out), media=_chain_media(fallback_out),
                                chat_preview=_forward_record_preview(self, fallback_out),
                                source=source_umo, target=target, rule_label=f"#{rid}",
                                rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                            )
                        except Exception as e2:
                            # 第二层降级：远程 URL 媒体
                            if await _has_media():
                                try:
                                    localized = await _prepare_chain_fallback(base_chain, use_proxy=use_proxy, proxy_url=proxy_url)
                                    fb_chain = localized if not target_header else [Plain(text=target_header)] + localized
                                    await self.context.send_message(target, event.chain_result(fb_chain))
                                    logger.warning("⚠️ [astrbot_plugin_msg_forward_cc] 转发二次降级，已通过远程 URL 本地化后重试成功")
                                    if cooldown_sec > 0:
                                        self._cooldowns[cd_key] = time.time() + cooldown_sec
                                    _track_forward(
                                        self, status="sent", via="direct",
                                        summary=_chain_summary(fb_chain), media=_chain_media(fb_chain),
                                        chat_preview=_forward_record_preview(self, fb_chain),
                                        source=source_umo, target=target, rule_label=f"#{rid}",
                                        rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                                    )
                                except Exception as e3:
                                    logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 转发失败（本地化重试后仍失败）: {e3}")
                                    _track_forward(
                                        self, status="failed", via="direct",
                                        summary=_chain_summary(new_chain), media=_chain_media(new_chain),
                                        chat_preview=_forward_record_preview(self, new_chain),
                                        source=source_umo, target=target, rule_label=f"#{rid}",
                                        rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                                        detail=f"发送失败: {e3}",
                                    )
                            else:
                                logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 转发失败: {e2}")
                                _track_forward(
                                    self, status="failed", via="direct",
                                    summary=_chain_summary(new_chain), media=_chain_media(new_chain),
                                    chat_preview=_forward_record_preview(self, new_chain),
                                    source=source_umo, target=target, rule_label=f"#{rid}",
                                    rule_name=str(rule.get("remark") or "").strip(), rule_key=rule_key, trace_id=digest_msg_id,
                                    detail=f"发送失败: {e2}",
                                )

    except Exception as e:
        logger.error(f"❌ [astrbot_plugin_msg_forward_cc] 转发逻辑异常: {e}")
