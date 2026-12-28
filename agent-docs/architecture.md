# 项目架构与模块分区

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：本项目分层多文件结构下的模块级函数清单、存储层、插件生命周期、核心数据流与已知设计细节。分层落点与 import 规则见 [`structure.md`](structure.md)。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 模块落点

| 模块 | 内容 |
|---|---|
| `domain/constants.py` | MIME 映射、内容类型与别名、用户名单模式、唤醒词兜底、合并转发上限/预览常量、卡片正则、平台集合、队列超时默认值 |
| `utils/jsonio.py` | `load_json` / `save_json` / `gen_code` |
| `utils/media.py` | 媒体下载（代理三态、IPv4 兜底）、重建、本地化、文件服务 URL、媒体缓存目录 `_MEDIA_CACHE_DIR` |
| `core/commands.py` | 唤醒词解析、指令名识别 |
| `core/content.py` | 内容类型筛选、来源信息头 |
| `core/filters.py` | 关键词过滤、用户黑白名单 |
| `core/chain.py` | 消息链清洗（@ / File）、@ 透传平台、`_schema_default` |
| `core/serialize.py` | 队列消息链序列化 / 反序列化 |
| `core/queue.py` | `_PacedQueue`、三种发送节奏、超时重试、`_send_with_timeout_retry`、立即排空（`_start_queue_flush` / `_queue_flush_guard`）、单条发送队首（`_queue_send_head_now`） |
| `core/digest.py` | 定时汇总（定时队列池）：汇总池入池 / 落盘 / 恢复 / 旧规则标识的池子校对（`_digest_reconcile_pools`）、到点合并成合并转发（`_ForwardNodes`，支持节点内嵌套记录）或逐条发送 |
| `core/store.py` | `MsgForwardStore`（pending.json） |
| `core/forward.py` | 合并转发展开与重建、卡片解析、节点序列化、头像反查 |
| `core/config.py` | 配置读取与旧配置迁移 |
| `core/rules.py` | 规则增删改查与展示 |
| `core/forward_flow.py` | 原生转发、目标平台降级、群成员名册、@ 反查、顺序锁 |
| `core/event_flow.py` | `_forward_event` 主流程（逐规则 / 逐目标） |
| `core/tracker.py` | 转发记录追踪：内存环形缓冲（最近 500 条）、消息链完整展示文本、按状态 / 关键词筛选 |
| `core/panel.py` | WebUI 转发面板后端：状态汇总（规则 / 队列 / 汇总池 / 统计）、转发记录查询、操作白名单分发、`register_web_api` 路由注册 |

`main.py` 保留：`MsgForward.__init__` / `initialize` / `terminate`、`/mf` 指令方法、`@filter.event_message_type` 事件监听与 `api_panel_state` / `api_panel_records` / `api_panel_action` 三个 Web API 委托；其余方法体已下沉，类内只剩一行委托。

## WebUI 转发面板（core/panel.py + core/tracker.py）

- 路由：`GET /astrbot_plugin_msg_forward_cc/panel/state`（统计 + 规则 + 发送队列 + 汇总池）、`GET .../panel/records`（`limit` ≤ 500 / `status` / `keyword`；媒体只回索引）、`GET .../panel/media`（记录 / 汇总池条目 / 队列条目 + 媒体下标 → base64 data URL / 远程 URL / 过大或失效标记；路径只认服务端自己保存的线索）、`GET .../panel/settings`（全局设置结构 + 当前值）、`POST .../panel/action`（动作白名单，含 `settings_update`）；`_register_view_apis` 用 `context.register_web_api` 注册，旧版没有该能力时只记警告并跳过（插件其余功能照常）。
- 状态：规则行与 `/mf list` 同编号，含启用 / 隐藏来源头 / 冷却 / 队列间隔与上限 / 积压 / 汇总周期与类型 / 内容类型 / @ 反查 / 用户名单；队列附配置标签与待发条目摘要（只读窥视 `_rule_queues` 桶内队列，不取走条目）；汇总池附条数、`due_at`、计划、来源与最近几条预览。
- UMO 解析：`_parse_umo` 拆平台 / 消息类型 / 会话 ID，`_umo_info_map`（带 `_PANEL_UMO_ALIAS_TTL` 30s 缓存）用 `context.get_db().get_umo_aliases()` 取 AstrBot 会话别名（`auto_name` / `user_alias`），再叠加配置 `platform_names` 的友好平台名；state 与 records 响应都附 `umo_info` 字典，前端渲染成会话块；旧版没有 `get_umo_aliases` 时降级为只显示会话 ID。
- 动作：`rule_add` / `rule_toggle` / `rule_hide_header` / `rule_remark` / `rule_delete` / `rule_duplicate` / `rule_reorder` / `rule_set_source` / `rule_quick_update` / `queue_toggle` / `queue_pause` / `queue_resume` / `queue_clear` / `queue_flush` / `queue_send_one` / `queue_item_delete` / `queue_item_reorder` / `digest_toggle` / `digest_pause` / `digest_resume` / `digest_flush` / `digest_flush_pool` / `digest_clear` / `digest_item_delete` / `digest_item_reorder` / `records_clear` / `template_preview`；参数逐项校验（编号范围、UMO 形态、备注长度、内容类型键、排序必须是当前条目的完整排列），`PanelActionError` 以 400 返回；整份提交的字段全部校验通过后才写回配置（校验失败不留半套改动，规则更新在副本上改完再换回）；`queue_flush` 由面板自己的确认弹窗把关（不走 `/mf queue flush` 的 60 秒二次确认）；`template_preview` 用示例数据分别按 `_format_origin_header` 的 `format` 规则（`header_template`）与 `_digest_summary_text` 的占位符替换规则（`digest_header_template`）试算并返回替换结果（不写配置）。
- 节点图：前端按规则 `sources` 的集合分组（同组规则共用一个来源节点，右侧每条规则一个出口节点，SVG 贝塞尔连线），节点位置只保存在前端内存（`state.graphPositions`），重载即恢复自动布局；状态里的 `content_types`（键 + 中文名）与 `default_content_types_keys` 供节点编辑器渲染内容类型多选，规则行的 `forward_mode`（direct / queue / digest）、`content_types_keys`、`content_types_custom` 是编辑器的初始值；`forward_mode` / `digest_minutes` / `digest_daily_at` 取规则自己配置的汇总周期与定点（`_digest_interval_configured` / `_digest_daily_at_configured`，不看 `digest_enabled` 总开关），否则总开关关闭时打开编辑面板保存一次会把规则的汇总设置清掉。`rule_quick_update` 仅改传入的字段：`content_types` 传 `"inherit"` / 空数组即清除规则级覆盖，`mode=direct|queue|digest` 会显式写 0 关闭另一类限流（避免继承全局默认值），`targets` / `sources` 变更后会调用 `_digest_reconcile_pools` 校对旧汇总池、并调 `_queue_reconcile_buckets` 把发送队列积压并入新目标；展开面板的「会话」区可改来源 / 目标（`sources` / `targets`，多行 UMO），也可拖动节点（`rule_set_source`）或新建表单修改。全局设置页由 `_GLOBAL_SETTINGS_FIELDS` 描述字段（分组 / 类型 / 选项 / 范围），`_api_settings` 返回结构与当前值，`settings_update` 按白名单校验后通过 `_conf_set` 写回分组配置并保存。
- 拖动排序与逐条编辑：`rule_reorder` 按 1-based 编号的完整排列重排 `config["rules"]`（同步刷新汇总池里的 `rule_label` 快照）；`queue_item_delete` / `queue_item_reorder` 直接操作 `_rule_queues` 桶内条目（删条目同时递减 `_queue_rule_counts`、写回 `queue.json`、清理该条队列媒体缓存；重排时 `per_message` 按新顺序重新分配同一组 `due_at` 并重写磁盘队列顺序）；`digest_item_delete` / `digest_item_reorder` 操作汇总池 `items`（池空时移除池；重排按新顺序重新分配同一组 `ts`，使 `_digest_flush` 的 `ts` 排序保持拖动顺序）；正在发送中的汇总池拒绝编辑。
- 转发记录（`_track_forward`，`self._forward_track` 懒创建）：追加式事件——`queued`（入队）/ `pooled`（入汇总池）/ `sent`（已发送）/ `failed`（失败），带 `via`（`direct` / `native` / `queue` / `digest`）、`trace_id`（同一条源消息一个，跨规则 / 目标聚合）、`rule_key`、规则编号与备注、来源 → 目标、消息链完整展示文本与失败原因，以及 `media` 媒体线索（`_chain_media` 从 Image / Video / Record / File 取本地路径或远程 URL，递归节点 / 嵌套记录，最多 8 条）；定时汇总合并发送时为该批记录写入同一个 `digest_batch`（`_digest_send_merged`），供记录页按批次合并查看；`record_chat_preview`（默认开）开启时由 `_forward_record_preview` 提取聊天记录内部节点写入 `forward_preview`（发送者 + 完整文字 + 每条消息自己的媒体下标 `media`，与 `_chain_media` 顺序对齐，最多 30 条、最多 8 条媒体，文字不截断），只增加 `records.json` 体积、不额外落盘媒体；累计成功 / 失败只在记录状态迁移时调整（`_track_apply_status_count`），同一状态重复更新不重复计数，`_track_load` 读取旧数据时会修复 `sent + failed > seq` 这种历史重试膨胀；环形缓冲 500 条，节流落盘到插件数据目录 `records.json`（`_TRACK_SAVE_MIN_INTERVAL` 2s + `call_later` 补写，`terminate` 强制落盘；`__init__` 调 `_track_load` 恢复并重建 key 索引，保留 `forward_preview` 与 `digest_batch`，重启恢复的队列 / 汇总条目发出时能原地更新旧记录）；records 接口返回 `trace_id` 与 `pool_key`（`rule_key=>target`），并用现行规则刷新 `rule_label` / `rule_name`；前端按 `trace_id`（缺失时按记录 id）把同一条源消息的多个出口记录合并成一张卡片展示、可收起；`panel/media` 支持 record / pool / queue 三种来源 + 下标读文件，图片 / 语音 ≤ `_PANEL_MEDIA_INLINE_MAX_BYTES`（6 MB）、视频 ≤ `_PANEL_VIDEO_INLINE_MAX_BYTES`（32 MB）回 base64 data URL，否则 `too_large` / `unavailable`；视频前端不自动加载，点「点击播放视频」才请求并用弹窗播放。
- 埋点位置：`event_flow`（立即发送成功 / 失败 / 超时重试 / 两级兜底、原生转发、入队与汇总池失败）、`queue._enqueue_send`（入队成功 / 队列已满丢弃）、`queue._send_queued_item`（队列发送成功 / 各层失败 / 原生成功）、`digest._digest_enqueue` 与 `digest._digest_send_merged` / `_digest_send_individually`（入池、合并发送、逐条发送与失败）。

## 指令识别（唤醒词 / 指令消息，模块级）

- 唤醒词**只取 AstrBot 全局配置**（`wake_prefix`，默认 `/`）：插件不提供额外前缀设置、也没有对应配置项或命令
- `_DEFAULT_COMMAND_PREFIX`：读取全局配置失败时的兜底 `/`
- `_parse_wake_prefixes(raw)`：解析全局唤醒词（text / list 均可）→ 去重后按长度倒序，保证「/mf」这类长唤醒词优先于「/」匹配
- `_global_wake_prefixes()`：每次判定现读 AstrBot 全局 `wake_prefix`；读取失败告警并退回 `/`
- `_leading_plain_text(chain)`：取消息链开头连续的文字，跳过在前的 At / Reply（`@机器人 /help`、引用回复后 `/help` 同样识别）；遇到第一个非文字组件即停止。**必须在原始消息链上判断**——AstrBot 唤醒阶段会把唤醒词从 `message_str` 摘掉（`/help` 到插件时 `message_str` 已是 `help`）
- `_match_wake_prefix(text, prefixes)`：判断文本是否以唤醒词开头，返回 `(唤醒词, 指令名)`；原文与 NFKC 归一化文本都比对（兼容中文输入法打出的全角 `／`、`！`），唤醒词按长度倒序匹配；只有唤醒词、后面没有指令名（如单独一个 `/`）不算指令
- `_command_info_of_chain(chain, prefixes)`：`_leading_plain_text` + `_match_wake_prefix` 的组合入口
- 识别结果只用于把指令消息归入内容类型 `command`（见 6.7），不再有独立的指令过滤开关

## 合并转发（聊天记录）展开（模块级）

- `_FORWARD_PLACEHOLDER` / `_NODES_TARGET_PLATFORMS`：无法展开或目标平台不支持合并转发时的占位文本 `[聊天记录]` / 可直接发送 `Nodes` 的目标平台适配器类型（`aiocqhttp`、`satori`）
- `_FORWARD_LAYER_LIMIT`（=3）/ `_FORWARD_TOTAL_DEPTH`（=3）/ `_FORWARD_TOTAL_DEPTH_MIN`（=1）/ `_FORWARD_TOTAL_DEPTH_LIMIT`（=10）/ `_FORWARD_MAX_DEPTH`（=总层数-1）：插件默认的嵌套层数上限（**含最外层，合计 3 层**；各协议端的实测行为见下方「3 层上限的依据」）/ 配置 `forward_total_layers` 的默认总层数 / 总层数下限 / 总层数上限（防御式钳制）/ 内部展开函数使用的「还能再展开几层」（= 总层数 − 1，因为最外层已占一层）
- `_FORWARD_PREVIEW_MAX_LINES` / `_FORWARD_PREVIEW_MAX_CHARS`：合并转发卡片预览（`news` 扩展参数）最多展示的行数（QQ 卡片模板上限 4 行）/ 单行正文最大长度（超出截断并加省略号）
- `_ForwardNodes(Nodes)`：合并转发组件子类，覆写 `to_dict()` 生成目标协议端可直接上传的 payload——AstrBot 内置 `Nodes.to_dict` 不携带节点时间、也不支持节点内嵌套聊天记录，而 aiocqhttp 适配器对 `Nodes` 正是直接调用 `to_dict()`；同时携带 `news` 预览行，避免协议端把嵌套聊天记录显示成 `[消息]`、JSON 卡片显示成 `[JSON消息]`（`news` 为 NapCat / SnowLuma 等 OneBot 实现的扩展参数，不支持的实现会忽略）；`card_preview_mode` 字段由配置 `forward_card_preview` 决定，控制预览行的卡片展示方式——`source` 来源 + 标题（默认，保留原始 `prompt` 的来源前缀）/ `title` 仅标题 / `off` 统一「[卡片消息]」
- `_sole_nested_forward(content)` / `_nodes_without_nested(nodes, card_preview_mode=_CARD_PREVIEW_TITLE)`：节点内容是否「只有一条合并转发」（协议端只支持纯嵌套 node 数组）/ 把未展开的嵌套记录降级为文本占位
- `_FORWARD_CARD_RESID_RE` / `_FORWARD_CARD_FILE_RE` / `_FORWARD_CARD_COUNT_RE` / `_FORWARD_CARD_TITLE_RE` / `_FORWARD_CARD_TAG_RE` / `_FORWARD_CARD_PREVIEW_MAX_LINES` / `_FORWARD_CARD_PREVIEW_MAX_CHARS`：从「聊天记录」卡片 XML 里取 resId、资源文件名、条数、标题预览行与去标签用的正则，以及预览行最多保留的条数（4）/ 单行截断长度（80）
- `_RawXmlCard(BaseMessageComponent)`：原样保留的「聊天记录」卡片（AstrBot 无 Xml 组件，卡片外壳无法用 Json 表达）。覆写 `toDict()` 返回 `{"type": "xml", "data": {"data": <原始 XML>}}`，aiocqhttp 适配器对未知组件正是调它，因此能把卡片原样发出、保住外观与条数。两条路会用到它：① 发送方式为「优先原生」（`forward_send_mode=native`）时，重建直接原样保留卡片；② 开启但卡片内容取不回（`m_resid` / `m_fileName` 都拉不到）时，作为重建的最终降级（比文字占位更接近旧行为，也保住卡片外观）
- `_ForwardCardRef` / `_forward_card_ref(raw)` / `_forward_card_resid(raw)` / `_forward_card_line(raw)` / `_forward_card_text(card)`：记录内嵌「聊天记录」卡片（XML `action=viewMultiMsg`）的占位与解析——卡片只有标题 / 条数 / QQ 卡片显示的预览行 / 两个资源句柄（`m_resid` / `m_fileName`）与原始 XML，不含完整内容；`_forward_card_line` 把一段 `<title>` 归一化为单行（去标签、解实体、折叠空白、截断）；占位对象保留 `raw`，供内容取不回时原样发卡片；`_forward_card_text` 只在连原始 XML 都没有时兜底，渲染成「`[聊天记录] 标题（N条）` + 最多 4 行 `· 预览行`」
- `_forward_card_resolver(event, *, keep_time, depth, card_preview_mode, avatar_resolver)`：构造「卡片 → 真正的嵌套记录」解析器（先 `m_resid` 再 `m_fileName` 各试一次 `get_forward_msg`），层数超限（`depth < 0`）或两种句柄都拉不到时返回 None 由调用方降级
- `_segment_is_forward_card(seg)` / `_record_has_forward_card(messages)` / `_forward_card_raws(messages)`：判定一个 OneBot 段是否为「聊天记录」卡片（xml + `viewMultiMsg`/`聊天记录`）/ 记录里是否含卡片 / 取出所有卡片的原始 XML（用于探测可还原性与「取不回时原样发送」）
- `_resolve_forward_cards(content, resolver)`：把节点内容里残留的 `_ForwardCardRef` 换成还原出的嵌套记录；还原不了时换成 `_RawXmlCard`（`comp.raw`，原样发卡片），只有原始 XML 也为空才退回 `_forward_card_text` 文字占位（异常只影响这一张卡片）
- `_CARD_PREVIEW_TITLE` / `_CARD_PREVIEW_SOURCE` / `_CARD_PREVIEW_OFF` / `_normalize_card_preview_mode(value)`：卡片预览三态常量（仅标题 / 来源 + 标题 / 不显示）与配置归一化（未知值回退仅标题）
- `_collapse_preview_text(value)` / `_strip_card_prefix(text)` / `_json_card_data(comp)`：预览文本折叠为单行 / 去掉卡片 `prompt` 的来源前缀（`[QQ小程序]`、`【分享】`）/ 解析 JSON 卡片的 `data` 字段
- `_json_card_title(comp)` / `_json_card_source_text(comp)` / `_json_card_preview_text(comp, mode)`：从 JSON 卡片取标题（`meta.news.title` → `prompt` 正文 → 其它 `meta.<类型>.title`，**只读标题**，简介 / 来源 / 上传者 / 跳转链接等字段一律不读）/ 取卡片原本传递的预览文本（`prompt` 原样保留来源前缀，为空回退标题）/ 按预览模式分派取文本
- `_forward_preview_news(nodes, card_preview_mode=_CARD_PREVIEW_TITLE)` / `_component_preview_text(comp, card_preview_mode=_CARD_PREVIEW_TITLE)`：按 QQ 展示习惯生成合并转发卡片预览行（昵称 + 内容摘要，嵌套记录为 `[聊天记录]`、卡片为真实标题或 `[卡片消息]`，前 4 行）/ 单个组件的预览文本
- `_component_to_onebot_segment(comp)` / `_node_to_onebot_dict(node, card_preview_mode=_CARD_PREVIEW_TITLE)`：节点内容组件 → OneBot 消息段（媒体转 base64、混排嵌套降级文本）/ 单个节点 → node 段（带 `time`，嵌套记录输出为嵌套 node 数组，并为其附带内层卡片 `news` 预览）
- `_forward_node_time(raw)`：归一化节点发送时间（秒级时间戳，越界或非法返回 0）
- `_expand_nested_forwards(event, nodes, keep_time, depth, card_preview_mode=_CARD_PREVIEW_TITLE, avatar_resolver=None)`：递归展开节点内嵌套的聊天记录，层数超限或拉取失败降级为文本占位；`avatar_resolver` 透传给嵌套记录的头像反查
- `_onebot_bot_of(event)` / `_unwrap_onebot_data(ret)` / `_forward_messages_of(payload)`：取事件所属 OneBot 协议端、归一化 action 返回值、提取节点消息列表
- `_forward_node_sender_name(msg)` / `_forward_node_sender_group(msg)` / `_set_forward_node_sender_uin(msg, uin)`：取节点消息的发送者显示名（名片优先、昵称兜底，兼容 `{type: node, data}` 包裹格式）/ 取节点消息的来源群号 / 回写发送者 QQ 号（同时覆盖顶层与包裹格式字段）
- `_normalize_member_name(name)` / `_member_uin_index(name_map)`：昵称归一化（NFKC 全半角 + casefold，只保留字母与数字，去掉空格 / Emoji / 标点）与名册归一化索引（归一化后撞名且 QQ 号不同则丢弃）
- `_forward_record_uins(messages)` / `_forward_record_identity_lost(uins)`：取每条节点当前携带的发送者 QQ 号 / 判断整条记录的身份是否已被协议端抹平（无号或所有节点共用一个号）；各节点自带不同真实 QQ 号时不反查，避免把正确值改错
- `_resolve_forward_sender_uins(messages, name_map_lookup)`：按发送者显示名从群成员名册反查真实 QQ 号并回写**唯一匹配**，返回修正条数；反查顺序为记录来源群名册（精确 → 归一化）→ 全群名册 → 昵称本身是 QQ 号时直接采用（`_FORWARD_NUMERIC_UIN_RE`）；部分协议端（如 SnowLuma）读取聊天记录时所有节点都返回同一个占位 QQ 号，QQ 端取不到头像，靠昵称反查补救；记录自带真实 QQ 号时整条跳过；无匹配时保持原值，并在 `logger.info` 里输出本条记录的反查命中数与未命中示例
- `_media_url_in_segment(data)`：从 OneBot 媒体段取可下载 http(s) URL（url 优先，file 为 URL 时兜底）
- `_ForwardFileRef` / `_resolve_group_file_url(bot, group_id, file_id, busid=None)` / `_forward_file_resolver(bot, event)` / `_resolve_forward_file_refs(content, resolver, group_id)`：节点内只有 file_id、没有直链的群文件段占位（file_id 只能在异步层换 URL）/ 调 `get_group_file_url` 换下载直链（机器人不在文件所属群时协议端会拒绝，失败返回 None）/ 构造解析器——接收记录的会话群优先（转发聊天记录时 QQ 会把记录里的文件重传到接收群文件，节点自带来源群可能取不到），再按节点来源群与 busid 102/104 兜底 / 把节点内容里的文件占位换成 `File`，换不到降级为 `[文件:文件名]` 文字占位并记一条 warning
- `_ForwardInlineRef` / `_resolve_forward_inline_refs(content, resolver)` / `_forward_inline_resolver(event, *, ...)`：协议端已递归下发内容的嵌套记录占位 / 把它换成重建后的嵌套 `Nodes`（还原不了降级为 `[聊天记录]`）/ 构造解析器——按剩余层数重建内联节点，再展开其中仍带 resId 的嵌套记录，与 `_fetch_forward_nodes` 同一套层数语义
- `_forward_segment_to_components(seg)`：把节点里的一个 OneBot 消息段转换为 AstrBot 组件（At 转文本、带 `content` 的嵌套记录转 `_ForwardInlineRef`、只有 resId 的嵌套转发保留为 `Forward` 交给递归展开、内嵌的「聊天记录」卡片（xml `viewMultiMsg`）保留为 `_ForwardCardRef` 待异步层再拉一次、`node` 段按单节点包一层转 `_ForwardInlineRef`、其它卡片转文本占位、表情与 JSON 卡片保留；群文件段有直链转 `File`、只有 file_id 转 `_ForwardFileRef` 待解析）
- `_build_forward_nodes(messages, *, keep_time=True, card_preview_mode=_CARD_PREVIEW_TITLE, file_url_resolver=None, card_resolver=None, depth=_FORWARD_MAX_DEPTH, event=None)`（异步）：把 `get_forward_msg` 返回的节点消息重建为 `_ForwardNodes`；兼容 `{"type": "node", "data": {...}}` 包裹格式（该格式同时给出 `content` 与 `message`，`content` 常为空数组，故按「非空才采用」取值，否则真正的正文会被覆盖成空），空内容节点跳过；`keep_time` 决定是否把原始发送时间写入 `Node.time`；`file_url_resolver` 非空时用它把节点内的群文件占位换成下载直链；`card_resolver` 非空时用它把「聊天记录」卡片还原成嵌套记录，还原不了保留标题与条数（`Node.content` 受 pydantic 校验，卡片占位必须在这里就换成真组件）；`depth` 是剩余可展开层数，内联下发的嵌套记录在这一层直接重建，`event` 非空时继续展开内联内容里仍带 resId 的记录
- `_fetch_forward_nodes(event, forward_id, keep_time=True, depth=_FORWARD_MAX_DEPTH, card_preview_mode=_CARD_PREVIEW_TITLE, avatar_resolver=None, log_failure=True)`：拉取合并转发内容并重建 `_ForwardNodes`（先按 `id` 再按 `message_id` 调用，兼容不同协议端），重建前用 `avatar_resolver` 按昵称补回发送者真实 QQ 号（配置 `forward_node_avatar`，为 None 时跳过），节点内的群文件会先换下载直链再重建为 `File`（否则只能降级成文字）、内嵌「聊天记录」卡片按 `depth - 1` 尝试还原成嵌套记录，随后递归展开嵌套记录；失败返回 None 由调用方降级，`log_failure=False` 时只记 debug（卡片兜底重试等预期失败的调用）
- `_expand_forward_components(event, chain, keep_time=True, card_preview_mode=_CARD_PREVIEW_TITLE, avatar_resolver=None)`：把链中的 `Forward`（仅带源会话 resId）展开为重建的 `_ForwardNodes`、`Node` 包成 `_ForwardNodes`；拉取失败降级为 `[聊天记录]` 文本，绝不透传无效 forward 段；`avatar_resolver` 见 `_fetch_forward_nodes`
- `_map_chain_components(chain, mapper)`：对链中组件逐个应用异步变换，`Node` / `Nodes` 内容递归处理（节点内媒体同样需要本地化 / 注册 URL），并保留节点时间、`_ForwardNodes` 子类与其 `card_preview_mode` 配置（自定义序列化不能被降级成内置 `Nodes`）
- `_chain_has_media(chain)`：链中是否含媒体组件（含节点内媒体），决定发送失败时是否值得本地化重试

**「3 层上限」的依据（改层数相关逻辑前必读）**：**只陈述各协议端的实测行为，不要断言 3 是（或不是）QQ 服务端的硬性限制——两种情况都没有证据**。以下是各实现的实际代码：
- **NapCat**（`packages/napcat-onebot/action/msg/SendMsg.ts` 的 `uploadForwardedNodesPacket`）：签名 `}, dp: number = 0)` 从 0 递归，循环开头 `if (dp >= 3) { logWarn('转发消息深度超过3层，将停止解析！'); break; }`，每钻一层 `dp + 1` → 超过 3 层**静默截断**，第 4 层内容直接丢弃，消息本身仍会发出。
- **SnowLuma**（`runtime/index.mjs` 的 `expandForwardTreeForTarget`）：`const MAX_FORWARD_DEPTH = 3;` … `if (depth >= MAX_FORWARD_DEPTH) throw new MessageElementValidationError('INVALID_FIELD', 'forward nesting depth exceeds 3')` → 超过 3 层**直接报错**，整条转发失败。
- **LLOneBot**（`src/onebot11/transform/message/outgoing.ts` 的 `transformOutgoingSegments`）：递归处理 `node` 段内容（`isInsideForward` 标记已在转发内），**全文没有任何 depth 计数或层数校验**，上限交由 QQ 服务端处理；超过 3 层时的表现取决于服务端。
- 插件默认按 3 处理：NapCat 上是静默丢内容（用户以为转发成功但内容缺失），SnowLuma 上是整条发不出去，LLOneBot 上不受该层校验影响；需要更深嵌套时可调大配置。
- 另注意：即使发出 3 层，事后重新拉取同一份记录时第 3 层也会退化成 `m_resid` 为空的卡片（内容取不到），「再次转发」最多只能恢复 2 层，更深层由 `_forward_card_text` 渲染成文字占位。

## 媒体处理工具函数（模块级）

- `_comp_type_name(comp)` / `_comp_content_type(comp)`：组件 → 内容类型键 / Content-Type
- `_content_types_for(rule, config)`：解析规则内容类型筛选（规则级覆盖 → 全局默认 → 全选）
- `_filter_chain_by_types(chain, allowed, is_command=False)`：按选中类型过滤组件；`is_command=True` 时整条按 `command` 类型判定（勾了 `command` 全保留，否则返回空）
- `_should_attach_header(rule, allowed)`：判断是否前置来源头（`hide_header` 或未选中「文字」类型时不前置）
- `_extract_remote_url(comp)`：返回组件引用的远程 http(s) URL；本地文件/base64/data URI 返回 None。**注意 File 组件的 `.file` 是 property（异步上下文访问会触发同步下载），对 File 只检查 `.url` 与 `.file_`**
- `_guess_media_ext(comp, url, content_type)`：按 Content-Type → URL 后缀 → 组件类型确定临时文件后缀
- `_download_url_to_local(comp, url, use_proxy=False, proxy_url=None)`：远程媒体下载到本地临时目录；内部先走正常网络（AF_UNSPEC）、失败再改用强制 IPv4（AF_INET），规避核心 download_file 的 `Cannot connect ... [None]`（aiohttp#9447）问题；代理三态——use_proxy 关→直连，开且 proxy_url 空→走系统代理（trust_env=True），开且非空→走该地址（trust_env=False）；两次都失败抛异常由调用方降级
- `_rebuild_from_local_path(comp, local_path, keep_local=False)`：按本地路径重建组件（File 无 `fromFileSystem`，改用 `File(name=..., file=...)`）
- `_rebuild_media_component(comp, use_proxy=False, proxy_url=None)`：媒体组件重下载重建（先本地路径、失败再远程 URL），解决跨会话转发源端临时路径不可达（ENOENT）问题；失败降级为 `Plain` 占位文本。Video 会清空 cover
- `_prepare_chain_for_forward(chain, ...)`：转发前对 Image/Record/Video/File 逐组件本地化（走 AstrBot 核心 download_file）
- `_prepare_chain_fallback(chain, ...)`：发送失败后的兜底链，仅本地化远程 URL 媒体
- `_prepare_chain_for_queue(chain, ...)`：入队前媒体本地化到插件自有数据目录（重启/重载不丢）；自带 `base64://` / `data:` 的媒体与已经在插件媒体缓存里的文件直接跳过（前者本身就是内容，后者再拷一份没有意义），相关判断在模块级 `_media_component_source` / `_media_is_self_contained`
- `_get_media_cache_dir()`：队列媒体缓存目录（`astrbot/data/plugin_data/msg_forward_cc/media/`）
- `_get_file_service_base_url()` / `_file_service_available()` / `_register_file_with_service(local_path, timeout=3600)`：把本地媒体注册到 AstrBot 内置文件服务（读全局 `callback_api_base`），返回 `{base}/api/file/{token}` 可下载 URL；未配置或失败返回 None
- `_local_media_path_of(comp)`：提取组件本地化文件路径（含 file:// URI 解码、媒体缓存目录相对路径查找）
- `_prepare_chain_for_media_urls(chain)`：发送前把媒体实时注册文件服务生成 URL（队列场景 NapCat 跨容器读不到本地路径、源端短效 URL 过期，故每次发送重新注册 token）
- `_is_send_timeout(exc)` / `_send_with_timeout_retry(send, ...)`：协议端调用超时检测与重试——超时（NapCat sendMsg `retcode=1208`/QQ 内核 `1200` 等）属瞬时故障，短延迟 3s 后原链重发至多 2 次，仍失败才进入媒体本地化降级；直发与队列发送两条路径共用
- `_serialize_chain(chain)` / `_deserialize_chain(data)`：队列持久化时的消息链序列化/反序列化；`_RawXmlCard` 以 `raw_xml` 条目保存（否则队列重启后内层卡片直接消失，比文字占位更糟）
- `_sanitize_chain_for_forward(chain)`：事件级 @ 清洗（空目标丢弃/降级文本，纯数字与 all 保留透传）
- `_sanitize_file_chain_for_forward(chain)`：清洗 File 组件本地路径，仅保留 URL 走下载
- `_sanitize_at_chain_for_target(chain, target, passthrough_platforms)`：At 可透传平台判断（QQ 系按 qq 原样透传）
- `_textify_at_chain(chain)`：默认策略——At 一律转为文本 `@昵称`
- `_parse_platform_set(raw)` / `_at_passthrough_platforms(config)`：平台集合解析（内置 QQ 系白名单 + 配置 `at_passthrough_extra_platforms` 追加）
- `load_json(path)` / `save_json(path, data)`：健壮文件读写，分类记录错误（FileNotFoundError/JSONDecodeError/OSError/TypeError）；原子写入（先写 `.tmp` 再 replace，`ensure_ascii=False, indent=2`）
- `gen_code(n=6)`：`secrets` 生成绑定码（小写字母+数字）

## 存储层 `MsgForwardStore`

- 维护 `pending.json`，提供 `load_pending / save_pending / add_pending / pop_pending`（pop 不存在的 code 抛 KeyError）
- 无锁简化（见源码注释），数据量小、单进程访问

## 插件主体 `MsgForward(star.Star)` 生命周期

- `__init__(self, context, config)`：初始化 data_dir（`StarTools.get_data_dir("msg_forward_cc")`）、`pending_file` / `queue_file`、媒体缓存目录、内存冷却表 `_cooldowns`（key = `source_umo|target_umo` → 结束时间戳）、冷却失效告警去重集合 `_cooldown_warned`、发送队列 `_send_queue`（asyncio.Queue）与按规则积压计数 `_queue_rule_counts`、每个队列桶在途的发送任务 `_queue_tasks`、worker/清理任务句柄、暂停标志 `_queue_paused`、立即排空标志 `_queue_flush_force` 与收尾任务 `_queue_flush_guard_task`、同一来源会话的转发顺序锁 `_forward_order_locks` 与引用计数 `_forward_order_lock_refs`（见 6.5）；随后执行 `_migrate_legacy_umo_lists()`（旧版 list 格式 UMO 字段 → 每行一条 text，修复 WebUI 校验失败，仅在有 list 值时迁移并保存）、`_migrate_config_groups()`（旧分组 `media` / `at` / `platform` 的存量值搬进 `enhance`）、`_migrate_forward_mode()`（旧「原生转发 / 卡片重建」两开关折算成三态 `forward_send_mode`）、`_migrate_forward_layers()`（旧「再展开层数」`forward_max_depth` 折算成「总层数」`forward_total_layers`，+1）与 `_migrate_queue_pacing_mode()`（已移除的 `independent` / `split` 折算成 `per_message` 并保存）
- `initialize()`：恢复持久化队列（`_restore_persisted_queue`）→ 队列桶校对（`_queue_reconcile_buckets`）→ 启动队列 worker → 恢复定时汇总池（`_digest_restore`）→ 启动汇总 worker（`_digest_worker`）→ 启动时清理媒体缓存 → 启动每小时定期清理任务
- `terminate()`：取消 worker 与清理任务

## 核心数据流

```
事件进入 forward_message（@filter.event_message_type(ALL)）
→ 匹配 source_umo 命中的所有规则（多源：每行一条 UMO）
→ 清洗链（@ 清洗 → File 清洗 → 无 URL File 调 API 取下载 URL）
→ 合并转发展开（Forward → 拉取内容重建 Nodes，递归展开嵌套记录并保留原始时间；失败/跨平台降级为 [聊天记录]）
→ 逐规则：启停检查 → 关键词/正则过滤 → 用户黑白名单（按发送者 UID）→ 内容类型筛选（指令消息按 `command` 类型判定，默认不勾=不转发）→ 定时汇总 / 冷却 / 队列分支
→ 逐目标：At 策略（默认文本化 / 反查精确 @）→ 合并转发目标平台降级 → 前置来源头 → 发送（或入池 / 入队）
→ 失败三级兜底重试（超时重试 → 媒体本地化 → 远程 URL）→ 冷却写入 / 队列 worker 按间隔发送
→ 定时汇总：池子到点由 digest worker 取出，攒够门槛合并成一条合并转发（`_ForwardNodes`）、否则逐条发（失败留池等下轮）
```

---

## 已知设计细节与注意点

- 绑定流程：`add` 生成码 → 目标会话 `bind`，绑定码一次性（pop 即删），未绑定的码存在 pending.json
- `bind`/`bindraw` 创建的规则自动带 `__template_key: "rule"`（WebUI 正确渲染模板列表）与 `remark` 编号（`规则 #N`）
- 冷却表是纯内存的，重启后冷却状态丢失（不持久化）
- 同一来源会话的转发按到达顺序串行（`_forward_order_locks`，见 6.5）：AstrBot 每条消息事件一个 task，聊天记录展开 / 媒体本地化较慢，不串行化时后到的消息会先入队、先发送。三种模式入队顺序一致；`finish` / `start` 桶内逐条串行、顺序有保证，`per_message` 空闲满一个间隔时直接发、否则按间隔累加等，三种模式桶内都逐条串行。不同来源仍并发处理；存储层注释「无锁简化」（单写者）
- 媒体转发默认不下载（`download_media_before_send=false`），跨设备转发提示找不到文件时才开启；NapCat 等容器场景读不到源端本地路径时依赖 File URL + 文件服务
- 队列模式下媒体默认按需本地化（`_prepare_chain_for_queue` + `queue_localize_media`，不受 `download_media_before_send` 影响）：auto（默认）下原生转发的记录入队前不下载，其余媒体只拷贝可能失效的本地临时路径 / 远程 URL，已在插件缓存或自带 base64 的跳过；设为 always 恢复「全部本地化」，设为 off 则完全不本地化（最快，但队列延迟后源端临时文件被清理 / URL 过期会导致发送失败，失败后仍走重下与占位兜底）。发送前用文件服务实时注册 URL（NapCat 跨容器 + 短效 token 双重问题）
- 定时汇总（定时队列池，`core/digest.py`）：规则设 `digest_interval_minutes > 0`（滚动周期）或 `digest_daily_at`（每日 `HH:MM`，两者都设时以每日定点为准，`_digest_next_daily_ts` 算下一次时刻）后，消息默认不进即时发送、也不进队列，而是按「规则 + 目标会话」入池（`_digest_enqueue`）；规则开启 `digest_also_send` 时入池后继续走普通流程（正常转发 + 到点汇总各一份）；规则设了 `digest_content_types` 时只有这些类型入池（`_digest_types_for` / `_digest_chain_for_types`），其余内容照常直接发出（规则设 `digest_unpooled_interval_seconds` 时这些未进池内容改用该间隔入发送队列，优先于 `queue_interval_seconds`、不受 `queue_enabled` 关闭影响），周期到点由 `_digest_worker` 交给 `_digest_flush`：池内条数 ≥ `digest_merge_min_count` 且目标平台能发 `Nodes` 时合并成**一条**合并转发（`_ForwardNodes` 自定义序列化，节点内嵌套记录才能被协议端接受；节点发送者用入池时记下的昵称 / UID，非数字 UID 填 `0`），否则逐条单独发（各自带来源信息头）。汇总提示默认作为记录内部的第一个节点（`digest_summary_mode=inside`，不额外发一条消息），可改为单独先发（separate，记录重试不会重复发头）或不发（off）；文案可用 `digest_header_template` 完全自定义（占位符 + 填 `off` 取消）。合并记录的外观还可通过 `digest_forward_source`（卡片内部顶部标题）、`digest_forward_prompt`（会话外部文案）与 `digest_forward_nickname` / `digest_forward_uin`（所有节点统一昵称 / QQ 号，QQ 号决定头像）调整，这三项经 `_ForwardNodes.forward_source / forward_prompt` 透传给协议端的 `source` / `prompt`。配置 `digest_preserve_forward` 开启时，本身是聊天记录的条目原样单独发、不进汇总记录，其余普通消息仍合并成一条。池子的 `due_at` 用 wall clock，重启后仍能算到点；`digest.json` 落盘、`initialize` 恢复，停机错过的池子启动后立刻补发。只有当批消息**全部**发送成功才从池里移除，失败的消息留下、`due_at` 顺延一个周期重试；合并中途失败时未发出的部分退回逐条发。落盘按 2s 节流（`_DIGEST_SAVE_MIN_INTERVAL`），因此进程被杀时最多丢这几秒的入池记录；反过来，发送已成功但移除记录还没落盘就被杀，重启后那一批会重发一次（宁可重复，不丢消息）——两条都是刻意的取舍。汇总优先于队列间隔与冷却（汇总本身在按时限流），同时设置时日志告警一次；媒体在入池时按 `queue_localize_media` 预算本地化（等一个周期后源端临时文件已失效）。规则标识 `_rule_key` 由「来源=>目标列表」+ 规则的 `rule_id` 派生（同来源 / 目标但配置不同的规则不再共用池；旧规则未补时退回原形态），在面板里增删目标会改变标识，改动前攒下的池子仍挂在旧标识下；`_digest_restore` 恢复后会调用 `_digest_reconcile_pools` 校对这些旧池——先按规则标识里的 rule_id 认回同一条规则，认不到再按来源 / 目标找现行规则，把消息并入它每个目标的池子（目标还在就并进去、已删就不再发、合并时各池各存一份链），规则整条被删时丢弃并记警告；随后对每条规则调 `_digest_sync_rule_pools`，把已有池子的周期 / 每日定点 / 保留记录 / 同时照常转发同步到现行规则（周期或定点变化时按池内最早消息重算 due_at），改规则时（`rule_quick_update`）也走同一同步；删除规则（`cmd_del` / `llm_mf_rule_delete`）后也会立即校对一次
- 队列持久化恢复（`_restore_persisted_queue`）在 `initialize()` 中执行，恢复后按 `rule_key` 重算规则级积压计数，上限判断保持有效；无法还原的空条目（旧版未序列化合并转发）从 `queue.json` 清除，避免永久残留。`_queue_reconcile_buckets` 校对规则标识已失效的队列桶（与 `_digest_reconcile_pools` 同一套思路）：按 `rule_id`（其次来源 / 目标）认回现行规则，把旧桶条目按「同一条源消息」（`trace_id`）去重后改投它每个新目标的桶，规则被删 / 没目标则丢弃并记失败，正在发送中的桶跳过；改规则（`rule_quick_update` / `rule_set_source` / 删除规则）后立即调用，`initialize()` 恢复后也调一次。`queue.json` 同步改写（复用 `uid` 的条目改 `target` / `rule_key`，为额外新目标补克隆条目，被丢弃的移除）
- 合并转发（聊天记录）：`Forward` 组件只携带源会话的 resId，直接透传会在目标端生成打不开的卡片（并露出 `#000000`、`34` 等模板字段），因此必须要么让协议端原生转发、要么拉取内容重建 `Nodes` 再发送；只有 `aiocqhttp` / `satori` 目标能发送 `Nodes`，其他平台降级为文本
- 合并转发的发送方式（`forward_send_mode`）：auto（默认）/ native / rebuild；auto 与 native 都允许原生快路径，rebuild 强制逐条重建。升级时由 `_migrate_forward_mode()` 把旧的 `forward_native_relay` / `forward_card_auto_rebuild` 折算过来（原生关 → rebuild；原生开 + 卡片重建关 → native；都开 → auto）。原生快路径：整条消息恰好只有一个 `Forward`、规则勾选了「其他」类型（聊天记录归入该类型）、目标 UMO 的平台 ID 与 `event.get_platform_id()` 相同（同一协议端实例）、双方都是 `aiocqhttp`、能取到 `message_obj.message_id`、目标会话 ID 是数字时，直接调 `forward_group_single_msg`（群）或 `forward_friend_single_msg`（私聊）让协议端搬运源消息，完全跳过拉取与重建——记录内容、发送者身份、嵌套层数与内嵌卡片都原样保留。任一前提不满足或 action 抛错就静默回退到重建链路，所以它只是快路径，不是唯一路径。判断「单条记录」用的是**原始**消息链（`sanitized_chain`）而不是内容类型筛选后的链：原生转发搬的是整条源消息，混排了文字 / 图片时即使筛选后只剩一条 `Forward` 也不能走这条路；「其他」类型同理必须显式检查，否则会绕过重建链路的类型筛选。**原生模式下，记录里含「聊天记录」卡片时是否让路，由「能不能还原」决定**（`_forward_card_auto_rebuild()`，即 auto/rebuild 为 true）：`_record_card_state` 先用 `get_msg` 取 `forward.id`、再 `get_forward_msg` 拿到节点，对每张卡片的 `m_resid` / `m_fileName` 各试一次 `get_forward_msg`——全部能取回才返回 `restorable`，此时才放弃原生转发、改走重建并还原卡片（协议端原生转发会把 xml 段原样搬到目标群，QQ 客户端不解析记录里的 xml 段，只显示 `[XML消息]` 且点不开）；任一张取不回就返回 `unresolvable`，**保留原生转发**（重建同样还原不了，只会把卡片降级——SnowLuma 对只剩 `m_fileName` 的卡片一律 `retcode=100`，实测 6/6 取不回）。配置关闭时直接返回 `none`，不探测卡片、一律走原生转发。**注意「放弃原生转发」与「重建时还原卡片」是两件事**：因卡片回退时用 `_native_card_blocked` 标记，展开时 `rebuild_card` 跟随配置（队列路径由入队时备好的 `card_rebuilt_chain` 兜底）。重建时卡片确实取不回，`_resolve_forward_cards` 会把占位换成 `_RawXmlCard` 原样发 XML 卡片（保住外观 / 标题 / 条数），只有原始 XML 为空才退回 `_forward_card_text` 文字占位。注意 `get_forward_msg` **只认记录 ID，不认 message_id**，直接传 message_id 会返回「download forward message payload is empty」。队列模式同样优先尝试：入队时把「协议端实例 ID + 源消息 ID」记进队列条目（`native_forward` 字段，随 `queue.json` 持久化），worker 到点后先试原生转发，记录已被撤回或 `message_id` 失效时静默回退重建（`_send_queued_native`，来源头仍须先发出去，否则回退）。由于展开结果现在按需计算（`_expanded_chain` / `_filtered_chain` / `_message_chain` 三级惰性缓存），命中快路径时 `get_forward_msg` 一次都不会被调用。**内容类型筛选的语义不能变**：原始链里的一条 `Forward` 归「其他」，展开失败后会变成「文字」占位——两者命中不同类型，所以链里有 `Forward` 时必须等展开之后再筛，不能提前按原始链判定（`tests/test_forward_regress.py::TestContentTypeWithForward` 用 6 组「类型 × 展开成败」矩阵锁住这一点）
- 合并转发的时间与嵌套：AstrBot 内置 `Nodes.to_dict` 丢弃节点时间、也表达不了嵌套记录，故用 `_ForwardNodes` 子类覆写 `to_dict`（aiocqhttp 适配器对 `Nodes` 正是调 `to_dict()`）；节点时间来自 `get_forward_msg` 每条消息的 `time`，配置 `forward_keep_time=false` 时不写 `time`（目标端统一显示转发时间）；嵌套记录只有被协议端返回为带 resId 的 `forward` 段时才能递归展开（重建为嵌套 node 数组，协议端上限 3 层，本项目取 2），若源记录里的嵌套卡片只是预览 xml（无 resId，例如旧版坏卡片）则只能降级为 `[聊天记录]` 文本
- 合并转发的卡片预览：协议端自动生成预览时，嵌套聊天记录节点因没有可预览的消息段会显示成 `[消息]`、JSON 卡片显示成 `[JSON消息]`，因此 `_ForwardNodes.to_dict()` 显式携带 OneBot 扩展参数 `news`（前 4 行，文本截断），嵌套节点额外携带内层卡片的 `news`；NapCat 与 SnowLuma 均支持该参数，不支持的实现会忽略，不影响发送。卡片预览行默认显示卡片原本传递的 `prompt`（`forward_card_preview=source`，保留「[QQ小程序]」「[分享]」等来源前缀，`prompt` 为空时回退标题），配置 `forward_card_preview=title` 时只读标题字段（`meta.news.title` → `prompt` 正文 → 其它 `meta.<类型>.title`，简介 / 来源 / 上传者 / 跳转链接一律不读），`forward_card_preview=off` 时统一显示 `[卡片消息]`；`_ForwardNodes.card_preview_mode` 保存该决定，`_map_chain_components` 与队列序列化 / 反序列化（`_serialize_chain` / `_deserialize_chain`）都会保留 / 重新按当前配置注入，避免重建链时丢失
- 合并转发头像：QQ 端只按节点里的 QQ 号渲染头像（节点的 `avatar` 字段被忽略），而部分协议端（SnowLuma）读取聊天记录时所有节点都返回同一个占位 QQ 号，导致清一色默认头像；配置 `forward_node_avatar=true`（默认）时按发送者显示名反查真实 QQ 号——记录来源群名册优先，其次机器人所在全部群的名册（同名在不同群指向不同 QQ 号时丢弃、同一群里同名多人也丢弃，只采用唯一匹配）；名册复用 `@` 昵称反查的群成员缓存（`at_nickname_lookup_cache_ttl`，名册本身不短于 300s），机器人不在的来源群按昵称查不到就保持原值（取不到头像）。只在整条记录的身份已被抹平时才反查（`_forward_record_identity_lost`：节点没带号、或所有节点共用一个占位号）；各节点自带不同真实 QQ 号时整条跳过，避免改名 / 昵称恰为他人 QQ 号时把正确的发送者改错，改用 NapCat / LLOneBot 等能给出真实 QQ 号的协议端则无需依赖此反查
- 合并转发头像的不可解边界：QQ 客户端自己转发聊天记录是服务端对象搬移，记录里的发送者身份原样保留；而 OneBot 侧只能「读出来重建」，部分协议端（SnowLuma）读取时不给真实 QQ 号，身份就在这一层丢掉，昵称反查只能补回名册里能唯一匹配的那部分。协议端有 `forward_group_single_msg` / `forward_friend_single_msg`（按源消息 ID 让服务端直接转发），本项目在 auto / native 下优先走它（`forward_send_mode`，见下一条）；但实测 SnowLuma 直转出来的记录仍取不到头像，头像要彻底解决仍需换用能给出真实 QQ 号的协议端（NapCat / LLOneBot）
- 合并转发节点的内容形态：节点内容只能是「纯嵌套 node 数组」或「普通消息段数组」，同一节点里混排文本与嵌套记录无法表达（`_component_to_onebot_segment` 会把嵌套记录降级为文本占位）；节点内媒体仍由 `_component_to_onebot_segment` 转 base64 内嵌
- 合并转发节点内媒体：直接发送由 AstrBot `Node.to_dict()` 转 base64 内嵌；队列模式由 `_prepare_chain_for_queue` 递归本地化，发送前 `_prepare_chain_for_media_urls` 递归注册文件服务 URL
- `/mf queue pause` 暂停 worker 消费（`_queue_paused`），持久化条目不被删除；`resume` 恢复
- `/mf queue flush` 绕过队列间隔节流立即排空：`_start_queue_flush` 置 `_queue_flush_force` 让 worker 无视节奏模式一次发完积压，后台 `_queue_flush_guard` 在排空后（最长 10 分钟兜底）复位；暂停中会先自动恢复。排空是异步的，命令立即返回受理结果。`_queue_flush_needs_confirm` / `_queue_flush_should_execute`（`digest_enabled` 为真时）要求第一次只提示、在 `_QUEUE_FLUSH_CONFIRM_WINDOW`（60 秒）内再次发送同一命令 / 再次调用工具才真正排空，避免与「发汇总池」混淆把发送队列一次刷爆
- 媒体缓存清理：启动时全清 + 每小时按保留时长清理；`queue clear` 立即清空（积压 + 媒体 + 持久化）
- 自定义下载器把媒体写入媒体缓存目录（`media/` 或系统临时目录兜底），与 AstrBot 自身临时文件行为一致
