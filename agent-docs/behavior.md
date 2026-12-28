# 指令与转发行为

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：命令表、bindraw 解析、UMO 格式、主转发逻辑（`forward_message`）、过滤系统与内容类型筛选。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 命令表（全部命令除 help 外均为 ADMIN 权限）

| 命令 | 权限 | 功能 |
|------|------|------|
| `mf help` | 全部 | 按分组树状显示帮助（绑定/规则/冷却/过滤/内容类型/发送队列） |
| `mf add` | 管理员 | 生成 6 位绑定码存入 pending.json，目标会话用 `bind` 接受 |
| `mf bind <code>` | 管理员 | 弹出绑定码创建规则（当前会话为目标），默认 `hide_header` 取自 `default_hide_header` |
| `mf bindraw [源平台] 源ID [目标平台] 目标ID` | 管理员 | 直接建规则（见 6.3） |
| `mf del <编号>` | 管理员 | 删除规则（1-based 索引，与 `/mf list` 显示一致） |
| `mf list` | 管理员 | 列出当前会话（source_umo 匹配）的规则；默认状态（启用、未隐藏）不打印标记，异常态显示 ⛔ 停用 / 🔒 隐藏；其余标记：❄冷却、⏱汇总周期、⏳队列间隔、📮队列上限、🔔@反查、📦内容类型、👤用户名单；每条规则下方另起一行 `源 → 目标`，列表末尾附标记图例 |
| `mf listall` | 管理员 | 列出所有规则（同上标记与「源 → 目标」行） |
| `mf hide <编号>` | 管理员 | 切换单条规则 hide_header |
| `mf toggle <编号>` | 管理员 | 启用/停用一条规则（enabled 字段） |
| `mf remark <编号> [备注]` | 管理员 | 设置规则备注（留空清除，恢复默认显示） |
| `mf cooldown` | 管理员 | 查看冷却配置 |
| `mf cooldown default <秒>` | 管理员 | 设置全局默认冷却（0=关闭） |
| `mf cooldown <编号> <秒\|inherit>` | 管理员 | 设置规则级冷却（inherit=重置继承全局） |
| `mf filter` | 管理员 | 只读查看全局+规则级过滤配置、指令处理方式、用户名单摘要、冷却配置、队列配置 |
| `mf sender` | 管理员 | 查看用户黑白名单配置（全局 + 规则级） |
| `mf sender default <off\|blacklist\|whitelist>` | 管理员 | 设置全局用户名单模式 |
| `mf sender default add\|del <UID...>` / `clear` | 管理员 | 增删 / 清空全局用户名单（UID 见 `/sid`） |
| `mf sender <编号> <模式\|inherit>` | 管理员 | 设置规则级用户名单模式（inherit=继承全局） |
| `mf sender <编号> add\|del <UID...>` / `clear` | 管理员 | 增删 / 清空规则级用户名单（UID 见 `/sid`） |
| `mf content` | 管理员 | 查看内容类型筛选配置 |
| `mf content list` | 管理员 | 查看可选内容类型与别名 |
| `mf content default <类型...>` | 管理员 | 设置全局默认（all=全选） |
| `mf content <编号> <类型...>` | 管理员 | 设置某规则内容类型（多选） |
| `mf content <编号> inherit` | 管理员 | 重置为继承全局默认 |
| `mf queue status` | 管理员 | 查看发送队列状态：总开关/发送状态(暂停/正常发送)/默认间隔/总上限/媒体保留/当前积压 + 各规则队列（间隔/长度上限/当前积压）表格 |
| `mf queue on` / `off` | 管理员 | 发送队列总开关 |
| `mf queue interval <秒>` | 管理员 | 设置全局默认队列间隔（0=关闭） |
| `mf queue maxsize` | 管理员 | 查看总上限与各规则长度上限 |
| `mf queue maxsize <条数>` | 管理员 | 设置全局总上限（0=不限制） |
| `mf queue maxsize default <条数>` | 管理员 | 同上（与规则编号区分） |
| `mf queue maxsize <编号> <条数>` | 管理员 | 设置某规则队列长度上限（0=不限制） |
| `mf queue maxsize <编号> inherit` | 管理员 | 重置为继承全局上限 |
| `mf queue retention <小时>` | 管理员 | 队列媒体缓存保留时长（0=默认 24） |
| `mf queue set <编号> <秒>` | 管理员 | 设置某规则队列间隔（0=关闭该规则队列） |
| `mf queue set <编号> inherit` | 管理员 | 重置为继承全局默认 |
| `mf queue clear` | 管理员 | 清空积压队列并删除这批消息引用的媒体缓存文件（定时汇总池池内媒体不受影响） |
| `mf queue flush` | 管理员 | 立即把发送队列积压全部发出（绕过队列间隔节流，一次排空；后台异步发送）。开启定时汇总时首次只提示，60 秒内再发一次才执行 |
| `mf queue pause` / `resume` | 管理员 | 暂停/恢复队列消费 |
| `mf digest status` | 管理员 | 查看定时汇总状态：总开关/默认周期/合并门槛/待发条数 + 各汇总池（规则/目标/攒下的条数/下一轮）表格 |
| `mf digest on` / `off` | 管理员 | 定时汇总总开关（关闭后新消息走普通流程，已攒下的仍按周期发出） |
| `mf digest interval <分钟>` | 管理员 | 设置全局默认汇总周期（0=关闭） |
| `mf digest set <编号> <分钟>` | 管理员 | 设置某规则汇总周期（0=关闭该规则汇总） |
| `mf digest set <编号> inherit` | 管理员 | 重置为继承全局默认 |
| `mf digest at <编号> <HH:MM>` | 管理员 | 设置该规则每天几点汇总一次（`off`=关闭；与周期同时设置时以每日定点为准） |
| `mf digest also <编号> <on\|off>` | 管理员 | 汇总的同时是否照常转发（on=消息正常转发、汇总到点再发一遍；默认关） |
| `mf digest types <编号> <类型...>` | 管理员 | 设置哪些内容类型进汇总池（其余类型照常直接发出；`all`/`inherit`=全部进池） |
| `mf digest summary <inside\|separate\|off>` | 管理员 | 汇总提示位置：`inside`=记录内部（默认，不额外发消息）/ `separate`=单独一条 / `off`=不显示 |
| `mf digest min <条数>` | 管理员 | 合并门槛：少于该条数不合并、逐条单独发（1=总是合并） |
| `mf digest flush` | 管理员 | 立即发送各汇总池攒下的消息（不等周期到点） |
| `mf digest clear` | 管理员 | 丢弃攒下还没发的消息 |

**README 命令表格式**：README 的命令表至少包含「指令 / 说明」两列；同一组命令存在权限差异时加「权限」列（取值：全部 / 管理员）。新增或修改命令时，本表、`/mf help` 树与 README 命令表三处同步。

**已移除的命令（不要再实现或引用）**：`mf at` 指令组（`at` / `at on|off` / `at <编号>` / `at cache` / `at test`）、`/mf filter cmd …` 与 `/mf filter prefix …` 子命令已于 2026-11-03 移除——@ 昵称反查（`at_nickname_lookup` 等）只在 WebUI 配置页设置；指令是否转发改由内容类型「指令」控制（见 6.7）；唤醒词只跟随 AstrBot 全局 `wake_prefix`，插件不提供前缀设置。

**`hide` 与 `hidelist` 说明**：`hidelist` / `hidelistall` 命令已在 v0.4.6 移除（来源信息状态由 `/mf list` / `/mf listall` 的 🔒/🔓 标记覆盖），**不要再实现或引用它们**。

## LLM 自然语言工具（function calling）

开启 AstrBot 的模型函数调用后，用户可直接用自然语言操作常用功能，无需背指令。工具在插件里通过 `@filter.llm_tool` 注册；只读工具对所有成员开放，写操作工具在工具内部再校验一次管理员（`event.is_admin()`），与命令层 ADMIN 保持一致。

| 工具 | 权限 | 功能 |
|------|------|------|
| `mf_help` | 全部 | 返回本插件能力概览与口语示例 |
| `mf_queue_status` | 全部 | 查看发送队列状态与积压 |
| `mf_digest_status` | 全部 | 查看定时汇总池状态 |
| `mf_rules_list` | 全部 | 查看规则列表（`scope=current/all`） |
| `mf_queue_flush` | 管理员 | 立即把发送队列积压全部发出（绕过间隔节流）；开启汇总池时第一次返回确认提示，用户再确认后再次调用才执行 |
| `mf_queue_control` | 管理员 | 发送队列 `pause` / `resume` / `clear` |
| `mf_digest_control` | 管理员 | 定时汇总池 `flush` / `clear` |
| `mf_rule_toggle` | 管理员 | 启用/停用指定编号的规则 |
| `mf_rule_delete` | 管理员 | 删除指定编号的规则 |

- 这些工具是「自然语言入口」，行为与同名命令一致；命令（`/mf …`）仍是权威入口，配置类复杂操作（新增绑定、冷却、过滤、内容类型、汇总周期等）仍走命令或 WebUI。
- 工具仅在 AstrBot 启用函数调用且当前模型支持 tools 时可用；未开启时插件其余功能不受影响（工具注册本身不会报错）。

## WebUI 转发面板（`views/forward_panel/`）

插件详情页里的独立页面（`metadata.yaml` 的 `views` 声明显示名「跨平台消息转发」，与插件 `display_name` 同名），能力与聊天命令对应，入口在 WebUI 而非聊天：

| 标签页 | 能做什么 |
|------|------|
| 全局设置 | 单独一个标签页设置全局默认与总开关（基础 / 聊天记录转发 / 过滤与名单 / 发送队列 / 定时汇总 / 合并记录外观 / 媒体与增强），字段结构由 `panel/settings` 返回，保存走 `settings_update` 写回分组配置；左侧分类导航带字段数并可滚动定位，右侧展示全部分组，开关为滑块样式，较长的字段说明收在字段名旁「?」图标的悬浮 / 聚焦气泡里；带变量的输入框（hint 里含 `{变量}` 的文本字段，如来源信息头模板、汇总提示自定义文案）下方列出可点击的变量按钮（按钮上带变量名与含义），点击插入光标处，右侧「测试」按钮走 `template_preview` 用示例数据实际替换模板并展示预览（含默认文案、`off` 说明与模板错误提示）；模板字段通过 `default_template` 在值为空时把内置默认格式填进输入框方便直接修改，未改动直接保存仍回传空值（保持默认语义）；「新建规则默认隐藏来源信息头」也会作为面板新建规则表单的初始勾选状态，后端 `rule_add` 未传 `hide_header` 时同样按它兜底；「媒体与增强」里的「转发记录展开聊天记录内容」（`record_chat_preview`，默认开）控制是否把聊天记录内部节点摘要写入转发记录；与单条规则无关的选项不放进节点编辑面板。面板默认精简模式（只在规则编辑卡片里隐藏高级字段），右上角切换复杂后卡片显示全部字段；本页始终可见 |
| 转发记录 | 查看最近 500 条转发事件，按来源消息（`trace_id`，同一条源消息发往多个规则 / 目标只算一条）分组：左侧列表显示状态色条、时间、规则、摘要与来源 / 结果统计，点击选中后右侧显示来源、内容类型、完整消息原文（保留换行；超过 160 字或 4 行的长消息默认折叠为 4 行，可点「展开全文」/「收起」切换）、媒体与每个出口的结果（目标会话 / 状态 / 方式 / 失败原因 / 时间）；记录带 `forward_preview`（由 `record_chat_preview` 默认开启时提取的聊天记录内部节点：发送者 + 完整文字 + 该消息自己的媒体下标，最多 30 条、最多 8 条媒体，文字不截断，长消息同样可折叠展开）时，右侧按原始顺序展开每条消息，同一消息的媒体横向排在该消息下、不同消息分开；按全部 / 待发送 / 已发送 / 失败筛选、关键词搜索；可选「按汇总池合并」（`records_merge_pools` 偏好）：打开后把同一 `pool_key` 的 `pooled` / `digest` 记录合并成一条「汇总池」大记录，把同一 `digest_batch`（或旧数据里同池 + 相同「本批 N 条」说明且时间相近）的合并发送记录归成一条「合并批次」大记录，右侧列出池内 / 批次内全部消息与汇总结果，关闭时保持逐条；清空按钮（`records_clear` 带 `status`）只清空当前筛选的记录（全部清全部、待发送只清 queued/pooled、已发送 / 失败只清对应状态，同时更新落盘的 `records.json` 与累计统计，不动队列与汇总池）；图片 / 语音内联预览、视频点击后在弹窗播放 |
| 节点图（规则管理，已取代原「规则」列表页） | 同来源规则自动归到同一来源节点并向右连到各出口规则节点；白板式画布默认自动缩放居中显示全部节点，可滚轮缩放、左键拖空白平移（工具栏显示缩放比例；双击画布空白处重新适应全部节点）；节点可拖动整理布局，出口节点拖到另一来源节点可改该规则来源（对应 `rule_set_source`）；点击节点在旁边弹出编辑面板（浮层），只显示单个规则的配置：来源 / 目标（「会话」区，多行 UMO，可多填）/ 启用 / 隐藏来源头 / 备注 / 过滤模式与规则、用户名单 / 内容类型 / 转发冷却 / 队列间隔与长度上限 / 转发方式与池子（周期、每日定点、同时照常转发、进池内容类型、未进池内容发送间隔、保留聊天记录）/ 媒体下载 / 高级 @ / 代理（`rule_quick_update` 校验各字段，未单独设置的项留空或选「继承全局」）；也可拖动节点改来源；并可「复制」（`rule_duplicate`）、「删除」（`rule_delete`）、「上移 / 下移」（`rule_reorder`）；顶部「新建规则」或来源节点里的「用此来源新建规则」（`rule_add`，多行 UMO，同 `bindraw` 的 UMO 形态）；点画布空白处 / Esc 收起面板 |
| 发送队列 | 开关 / 间隔 / 上限 / 媒体策略 / 节奏 / 缓存保留等全局配置在页面顶部直接改（改动即保存，走与「全局设置」同一套 `settings_update`；开关与下拉直接显示，数值默认收在「更多设置」里，展开后点卡片才展开输入框）；「发送状态」卡点一下暂停 / 恢复（对应 `mf queue pause|resume`），「当前积压」为只读；对话头部「发送」只发队首一条（`queue_send_one`，与「全部发送」不同，连续点逐条发），对话底部「全部发送」（`mf queue flush`，已二次确认）、「清空」（`mf queue clear`）；积压按规则分组，可单条删除、拖动调整发送顺序 |
| 定时汇总 | 开关 / 默认周期 / 门槛 / 提示模式 / 保留聊天记录等全局配置在页面顶部直接改（改动即保存；数值默认收在「更多设置」里）；「汇总状态」卡点一下暂停 / 恢复定时汇总（`digest_pause` / `digest_resume`，暂停时消息照常入池但不自动发出）；「待发消息」为只读卡；对话底部「全部发送」（`mf digest flush`）、「清空」（`mf digest clear`），单个池在对话头部「立即发送」（`digest_flush_pool`）；各池条数、下一轮倒计时、来源与池内每条消息；池内消息可单条删除、拖动调整合并顺序 |

- 面板里的写操作都是管理员入口（Dashboard 登录态校验），与命令的 ADMIN 权限一致；接口路由与参数校验见 [`views.md`](views.md)，状态汇总与动作白名单见 [`architecture.md`](architecture.md)。
- 转发记录（入队 / 入池 / 已发送 / 失败）保留最近 500 条并落盘到插件数据目录（`records.json`），重启/重载后仍可查看；队列与汇总池的持久化状态照常在各自标签页展示。

## bindraw 解析逻辑（`build_umo`）

- 平台简写表：`df=default`、`qq=aiocqhttp`、`wx=weixin_oc`、`tg=telegram`、`dc=discord`
- plat 小写化，以 `s` 结尾 → FriendMessage 并去掉 `s`；`default` 或空 → `default` 平台；`len(plat_key) > 3` 时直接用原字符串作为平台标识（如 `aiocqhttp`、`weixin_oc`）
- ID 末尾 `s` 且平台无 `s` 后缀时也转私聊（如 `/mf bindraw 654321 123456s`）
- 参数省略形式：2 参（源ID 目标ID，平台均 default）、3 参（源ID 目标平台 目标ID 或 源平台 源ID 目标ID）、4 参（完整）

## UMO（Unified Message Origin）

格式 `平台名:消息类型:会话ID`，消息类型为 `GroupMessage`（群聊）/ `FriendMessage`（私聊）。规则中 `source_umo` / `target_umo` 为**每行一条的多值文本**（兼容旧 list 格式，见 `_umo_list` / `_migrate_legacy_umo_lists`）。

`_rule_key(rule)`：由规则自身 source_umo/target_umo 加 `rule_id` 派生的稳定标识（`src=>dst#rule_id`；旧规则未补 `rule_id` 时退回 `src=>dst`），用于队列桶 / 汇总池 / 记录归属——规则增删/排序/重启恢复后已入队消息仍能正确归属，来源与目标相同但配置不同的多条规则也不会撞键。`_ensure_rule_ids` 在启动时给旧规则补 `rule_id` 并保存。

## 主转发逻辑 `forward_message`（事件监听）

**顺序保证**：AstrBot 的 `event_bus.dispatch` 给每条消息事件单独 `create_task` 并发执行，而聊天记录要先 `get_forward_msg` 拉取、队列模式还要本地化媒体，比纯文字慢得多——不串行化时后到的消息会先入队 / 先发送，目标端看到的顺序就反了（队列间隔越大越明显）。因此 `forward_message` 先做入口判断（无规则 / 指令未勾选 / 用户名单不放行，全是只读配置的同步判断），再按 `source_umo` 取顺序锁，把整条事件交给 `_forward_event(event, source_umo, rules, command_name, is_command)` 处理：同一来源会话的消息严格按到达顺序入队 / 发送，不同来源互不阻塞。锁对象在无人使用（引用计数归零）时回收，避免按来源无限增长。所有节奏模式都只按 `source_umo` 一把锁（不再按消息类型拆车道）。

事件级流程（匹配 source 命中的所有规则前）：
1. `event.get_messages()` 取原始链
2. `_sanitize_chain_for_forward`：清洗无效 @（空目标丢弃/降级文本；纯数字与 all 保留）
3. `_sanitize_file_chain_for_forward`：File 组件仅保留 URL
4. `_resolve_file_urls`：无 URL 的 File 尝试从原始 OneBot 消息获取下载 URL（`get_group_file_url`）
5. `_expand_forward_components`：合并转发（`Forward` 只带源会话 resId，直接透传会让目标端显示打不开的卡片）→ 用 `get_forward_msg` 拉取内容重建 `_ForwardNodes`，按配置 `forward_node_avatar` 用发送者昵称反查真实 QQ 号（头像用）、递归展开节点内嵌套记录、按配置 `forward_keep_time` 保留每条消息的原始发送时间、按配置 `forward_card_preview` 决定卡片预览行显示来源 + 标题（默认）/ 仅标题 / `[卡片消息]`；拉取失败降级为 `[聊天记录]` 文本

逐规则流程：
1. 跳过 `enabled=false` 规则；`_should_forward(event, rule)` 过滤检查（关键词 / 正则，规则级优先，inherit 继承全局）；`_should_forward_by_sender(event, rule)` 用户黑白名单检查（按发送者，见 6.6）；指令消息不走这里，由下一步的内容类型判定
2. 内容类型筛选 `_content_types_for` + `_filter_chain_by_types(..., is_command)`（事件级 `_command_name(event)` 识别一次，指令消息整体按 `command` 类型判定）；过滤后为空则跳过（不转发、不占冷却）——指令消息默认就死在这一步
3. 定时汇总分支：规则 `digest_interval_minutes`（缺键继承 `default_digest_interval_minutes`）> 0 或 `digest_daily_at` 为 `HH:MM`（每日定点，总开关 `digest_enabled` 开启）时消息**默认既不立即发也不进队列**，而是入池 `_digest_enqueue`（**先于冷却检查与原生转发快路径**），按「规则 + 目标会话」分池攒着；到点由 `_digest_worker` 取池发送。两者同时设置时以每日定点为准；规则开启 `digest_also_send` 时入池后**继续走普通流程**（同一批消息既正常转发、也参与汇总）。规则配置 `digest_content_types` 时只有勾中的类型入池：入池链按同一套类型判定裁剪（`_digest_chain_for_types`），裁完为空则该条消息不进池、直接走普通流程，其余内容照常立即 / 按队列发出；规则另设 `digest_unpooled_interval_seconds`（`_digest_unpooled_interval_for`）> 0 时，这些未进池的内容改用它作为发送队列间隔（优先于 `queue_interval_seconds`、不受 `queue_enabled` 关闭影响，原生转发信息同类补齐），只管未进池的那部分；`digest_also_send` 开启时普通流程仍按原队列间隔，不受此字段影响。池内条数 ≥ `digest_merge_min_count`（默认 2）时合并成**一条**合并转发（`_ForwardNodes`，节点发送者取入池时的昵称 / UID，非数字 UID 填 0）发出，少于门槛或目标平台不支持 `Nodes` 时改为逐条单独发。入池前媒体按 `queue_localize_media` 预算本地化（消息要在池里等一个周期，源端临时文件届时已失效）；两级上限沿用全局 `queue_max_size`（与队列共用一个总上限）与单池硬上限 `_DIGEST_MAX_POOL_ITEMS`。定时汇总优先于队列间隔与冷却，同时设置时按 `_digest_warned`（rule_key 去重）告警一次
4. 队列分支：`queue_interval > 0` 且 `queue_enabled` 时消息不直接发送而是入队 `_enqueue_send`（**先于冷却检查**），（多目标规则为每个目标各入队一条，但共用一个 `batch` 批次标识，见下面的队列 worker 一节）由后台 worker 按间隔依次发送；入队前两级上限检查——先全局 `queue_max_size`（总上限），再规则级 `queue_max_size`，任一达到即丢弃并记录 error 日志。入队前的媒体本地化按 `queue_localize_media` 策略（`_queue_localize_mode`）：auto 下命中原生转发的记录跳过本地化（worker 成功时用不到重建链），其余只拷贝可能失效的媒体；always 全部本地化；off 完全不本地化
5. 冷却检查 `_cooldown_for(rule)`：规则显式值优先（0=关闭本规则冷却），未设置时继承 `default_cooldown_seconds`；冷却期间跳过（冷却表纯内存，key = `source_umo|target_umo`）
6. 主链：默认透传 `sanitized_chain`（媒体交给目标端自行下载）；`download_media_before_send` 开启时先 `_prepare_chain_for_forward` 本地化
7. 逐目标：At 策略（反查开启且选中 @ 类型 → `_sanitize_at_chain_for_target` + `_resolve_at_mentions` 精确 @；默认 → `_textify_at_chain` 转文本）；`_degrade_forward_for_target` 在目标平台不支持 `Nodes` 时把合并转发降级为 `[聊天记录]` 文本；`_should_attach_header` 判定后前置来源头（末尾 `\n\n\u200b` 零宽空格避免连续换行问题）
8. `self.context.send_message(target, event.chain_result(new_chain))` 发送，成功后写入冷却时间戳；单目标失败不影响其他目标
9. 失败三级兜底：① 超时类失败（`_is_send_timeout`）先用 `_send_with_timeout_retry` 原链短延迟（3s）重发至多 2 次；② 仍失败 → AstrBot 核心重新本地化所有媒体重试；③ 仍失败且含媒体 → `_prepare_chain_fallback`（远程 URL 本地化，走规则级代理三态）重试；仍失败记录错误

**队列模式下的冷却（有意设计，非 bug）**：队列分支先于冷却检查 `continue`，冷却判断与写入只在即时发送路径执行、后台 worker 不读 `_cooldowns`，因此规则同时配置冷却与队列间隔时冷却**实际失效**，只有队列间隔在限流；`_cooldown_ignored(rule)` 判定（`queue_enabled` 开启且规则队列间隔 > 0），`_format_rules` / `cmd_filter_list` 显示 `❄失效(队列中)` / `❄Ns（队列中失效）` 标记（定时汇总模式下同理显示 `❄失效(定时汇总中)`，规则行另带 `⏱N分钟` 汇总周期标记），`forward_message` 按 `_cooldown_warned`（rule_key 去重）只告警一次。

**队列 worker（`_queue_worker` / `_send_queue_batch` / `_send_queued_item`）**：按规则（`rule_key`）分桶，worker 只做派发；派发单位是**批**——一批 = 同一条源消息的全部目标（`_PacedQueue.pop_batch` 按条目的 `batch` 标识取，`event_flow` 为每条源消息生成 `rule_key#随机串`，`queue_batch_targets` 关闭时不写标识、一批只有一条即旧行为）；批内各目标**连续发出**（`_send_queue_batch` 里顺序 await，彼此不再各等一个间隔），间隔只在批与批之间生效。三种模式桶内都逐批串行（同一时刻最多一批在途，`_queue_tasks` 按桶记录在途任务集合），不同规则之间始终并行。计时有三种模式（`queue_pacing_mode`）：finish 按「发送完成 + 间隔」、start（默认）按「开始发送 + 间隔」（`_queue_next_send_at`，发送耗时超过间隔时结束后立即补发）、per_message 按批次自带的 `due_at`（入队时算好：队列空闲满一个间隔则取到达时刻直接发，否则取「上一批计划时刻 + 间隔」，同批各目标共用这一时刻；`_queue_due_at` + `_PacedQueue.head_due` / `head_batch` / `last_batch`）派发；桶内仍逐批串行，因此实际发出只会晚于计划、不会早，顺序不变；`_rule_next_send` 对 per_message 不参与调度。发送前若 `has_media` 则实时注册文件服务 URL（`_prepare_chain_for_media_urls`），失败走同样的超时重试与两级媒体降级；`_queue_paused` 时停止消费；发送成功/丢弃后 `_remove_persisted_item` 并从 `_queue_rule_counts` 减计数。队列持久化条目记录 `rule_key`、`batch`（重启后同一条消息的多个目标仍然一起发）、序列化链、header_text、has_media、代理三态。规则改了来源 / 目标后，旧 `rule_key` 桶里的积压由 `_queue_reconcile_buckets` 并入现行规则的新目标（按 `rule_id` 认回同一条规则、按 `trace_id` 去重后每个新目标一条；旧目标不再收；规则被删则丢弃），`queue.json` 同步更新；该函数在 `rule_quick_update` / `rule_set_source` / 删除规则后与 `initialize()` 恢复队列后调用。

**定时汇总 worker（`_digest_worker` / `_digest_flush` / `_digest_send_merged` / `_digest_send_individually`）**：汇总池结构为 `pool_key（rule_key=>target）→ {target, rule_key, rule_label, due_at, interval_minutes, items}`，`due_at` 用 wall clock（epoch 秒），重启后仍能算到点。worker 每轮扫描全部池子，把到点（`due_at <= now`）的交给 `_digest_flush` 异步执行，同一池通过 `_digest_inflight` 只允许一个在途 flush；没有到点的池就睡到最近一次到期时刻，新消息入池 `_digest_wake.set()` 唤醒。`_digest_flush` 按门槛决定合并 / 逐条：合并走 `_digest_send_merged`（节点数超过 `_DIGEST_MAX_NODES` 时拆成多条记录、每批都带汇总头与「第 i/n 部分」，中途失败未发出的部分退回逐条发；记录用 `_ForwardNodes` 序列化——内置 `Nodes` 会把节点内的嵌套聊天记录写成没有 `type` 的消息段、协议端会拒收整条记录；汇总提示按 `digest_summary_mode` 处理：inside（默认）作为记录内部第一个节点（占一个节点位，单条记录的节点上限相应减一），separate 单独一条先发（此时记录重试不会重复发头），off 不发；配置 `digest_preserve_forward` 开启时，本身是聊天记录的条目原样单独发（按到达顺序先发），其余普通消息仍按门槛合并——记录套记录在部分协议端显示 / 展开更差，这样只多发几条却不必全部拆开），逐条走 `_digest_send_individually`（各自带自己的来源信息头）；发送成功（`_digest_send_chain`，先注册文件服务 URL，失败重新本地化媒体再试一次）才把消息从池里移除，失败留在池中、`due_at` 顺延一个周期后重试。汇总头 `_digest_summary_text` 写周期（每日定点池写「每日 HH:MM」）+ 条数（+ 来源会话 / 规则名 / 分批序号），来源会话只在该条 `show_source`（规则未开「隐藏来源头」）时列出；配置 `digest_header_template` 时改用自定义模板（占位符 `{window}` / `{count}` / `{rule}` / `{sources}` / `{part}`，填 `off` / `-` 则不加这一行，`_digest_header_disabled`）。合并记录的外观另有三项只对定时汇总生效：`digest_forward_source` 透传到 `_ForwardNodes.forward_source`（卡片内部顶部标题 source）、`digest_forward_prompt` 透传到 `forward_prompt`（会话外部文案 prompt）、`digest_forward_identity`（`digest_forward_nickname` + `digest_forward_uin`）把所有节点（含汇总头）的昵称 / QQ 号统一覆盖（QQ 号决定协议端取到的头像，空的那项沿用原发送者）。每日定点池的 `due_at` 在本轮发完后顺延到下一次该时刻（`_digest_next_daily_ts`），周期池则从发送时刻再等一个周期。池随 `digest.json` 落盘（`_digest_save` / `_digest_load`），`initialize` 时 `_digest_restore` 恢复，停机错过的池子保留过期 `due_at`，worker 启动后立刻补发；恢复后 `_digest_reconcile_pools` 会核对规则标识——面板里增删过目标会导致标识变化，旧标识下的池子按来源并入现行规则每个目标的池子（目标还在就并进去、已删就不再发，各池各存一份链），规则整条被删则丢弃并记警告，删除规则的命令 / 工具也走同一套校对。

**三种节奏的实际发出时刻（间隔 1s、每条发送调用很快时实测；三种都桶内串行）**：

| 场景 | finish | start | per_message |
|---|---|---|---|
| 队列空闲来一条 | 0s | 0s | 0s |
| 两条紧随到达（0s / 0.05s） | 0s、1.0s | 0s、1.0s | 0s、1.0s |
| 三条连发（0s / 0.2s / 0.4s） | 0s、1.0s、2.0s | 0s、1.0s、2.0s | 0s、1.0s、2.0s |
| 上一条发出后 0.5s 又来一条 | 0s、1.0s | 0s、1.0s | 0s、1.0s |
| 空闲 3s 后来一条 | 0s、3.0s | 0s、3.0s | 0s、3.0s |
| 首条本地重建 1.5s（> 1s）、第二条 0.05s 到 | 1.5s、2.5s | 1.5s、1.5s | 1.5s、1.5s |

finish 与 start 只在「上一条发送任务本身耗时超过间隔」时不同：finish 会把这段耗时额外叠加一个间隔（下一条被推后），start 则在它发完后立即补发。per_message 与它们的分界在「间隔从哪算」：它按计划时刻累加（空闲满一个间隔时直接发），计划时刻入队时定死，重建 / 发送慢只会让实际发出晚于计划，不会打乱已排好的间隔。

## 过滤系统

- 模式：`off`（不过滤）/ `blacklist`（命中不转发）/ `whitelist`（命中才转发）
- 模式优先级：规则级 `filter_mode`（inherit → 全局 `filter_mode`）> 全局
- 规则列表：规则级 `filter_patterns` 非空用它，否则继承全局 `filter_patterns`
- 条目解析 `_parse_filter_item`：`regex:` 前缀 → 正则（`re.search`），其余 → 关键词（小写包含匹配，不区分大小写）
- 指令消息不在这里判：以唤醒词开头的整条消息由 `_command_name(event)` 识别后交给内容类型「指令」（见 6.7），`filter_mode=whitelist` 也拦不住/放不过它
- 指令识别在原始消息链上做（见 2.3）：`event.message_str` 已被 AstrBot 摘掉唤醒词，不能用它判断；唤醒词只取 AstrBot 全局 `wake_prefix`（NFKC 兼容全角 `／`、`！`）
- `_unwrap_patterns`：兼容 text（按行拆分）和 template_list（取 dict 的 `rule` 字段）两种配置格式

**用户黑白名单（按发送者过滤，与上面的消息内容过滤相互独立、同时生效）**：

- 模块级 `_sender_filter_mode(value)` / `_unwrap_sender_entries(value)`：模式归一化（off / blacklist / whitelist，未知值回退 off）/ 名单归一化（兼容 text 每行一条与 list，去空行、去重、保序）
- **身份只认 UID**：条目即 AstrBot `/sid` 输出的 UID（`event.get_sender_id()`），精确字符串比较；不做昵称、QQ 号形态、正则等模糊匹配，避免认错人（昵称重名 / 改名片都不影响判定）
- `_sender_entry_hits(entry, sender_id, platform_name, platform_id)`：单条命中——`UID` 与 `sender_id` 精确相等；`BotID:UID` / `平台名:UID` 额外要求前缀匹配 `event.get_platform_id()` / `get_platform_name()`（多适配器同号时区分实例）；无 UID 一律不命中
- `_sender_filter_allows(mode, entries, sender_id, platform_name, platform_id)`：`blacklist` 命中不放行、`whitelist` 命中才放行；**名单为空一律放行**（避免误开白名单后一条都转发不出去，与关键词过滤的空列表语义一致）
- `_sender_filter_for(rule, config)`：解析规则生效的 (模式, 名单)——规则级 `sender_filter_mode` 非 inherit 时覆盖模式，规则级名单非空时覆盖全局名单，否则继承全局
- `MsgForward._should_forward_by_sender(event, rule)`：取 `event.get_sender_id()`（以及 `get_platform_name()` / `get_platform_id()`）判定，不放行则 `logger.debug` 记录（带插件名前缀）后跳过该规则；`forward_message` 里除逐规则检查外，事件级还有一次 `all(...)` 提前返回，避免命中规则全都不放行时白做合并转发展开
- `/mf sender` 命令增删名单：条目存为多行 text（`_sender_view_text` / `_sender_usage_text` 负责展示与用法）；清空时删除字段（规则级回到继承全局名单、全局回到不按用户过滤）

## 内容类型筛选与 @ 转发

- 内容类型键：`plain` 文字 / `command` 指令 / `image` 图片 / `face` 表情（仅 QQ 内置表情 Face 组件）/ `record` 语音 / `video` 视频 / `file` 文件 / `at` @提及 / `forward` 聊天记录 / `other` 其他；QQ 收藏的表情/表情包以图片形式到达，归入「图片」
- **「指令」是消息级类型**：以唤醒词开头的整条消息（`_command_name(event)` 命中）归入 `command`，`_filter_chain_by_types(chain, allowed, is_command=True)` 直接按「是否勾选 `command`」整体保留或整体丢弃；`default_content_types` 与规则级 `content_types` 默认都不含它，因此**指令消息默认不转发**，勾上才转
- 合并转发（聊天记录）单列 `forward` 类型：未展开的 `Forward` 与展开后的 `Nodes` / `Node` 都归入它，勾选「聊天记录」才转发；`other` 不再包含聊天记录。升级时 `_migrate_forward_content_type` 会为「勾了 other 但没勾 forward」的旧配置补上 `forward`，避免升级后聊天记录突然不转。目标平台不支持合并转发（非 `aiocqhttp` / `satori`）时降级为 `[聊天记录]` 文本
- 纯媒体转发（未选中「文字」）时不附带来源信息头（`_should_attach_header`）
- @ 转发默认策略：At 一律转为文本 `@昵称`（不发送真实 At 组件，彻底规避协议端解析/群成员查询超时）
- @昵称反查（可选增强，默认关闭，**只在 WebUI 配置**：`at_nickname_lookup` / `at_nickname_lookup_cache_ttl` / 规则级 `at_nickname_lookup`）：开启后按目标群成员列表把 `@昵称` 反查为目标群真实 `qq` 再精确 @；反查顺序「qq 精确匹配优先，昵称兜底」；群成员列表按群缓存（默认 300s），昵称重名跳过反查，拉取失败/无 QQ 协议端/目标非 QQ 群时静默降级，不影响转发
