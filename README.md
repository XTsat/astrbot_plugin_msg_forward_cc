<div align="center">
<img src="logo.png" alt="跨平台消息转发" width="160" />
<h1>跨平台消息转发</h1>
<p><strong>在不同聊天平台及群聊之间自动转发与同步消息</strong></p>
<p><sub>消息转发 &nbsp;&nbsp; 跨平台 &nbsp;&nbsp; 群聊桥接 &nbsp;&nbsp; 消息过滤 &nbsp;&nbsp; 发送队列 &nbsp;&nbsp; 聊天记录</sub></p>
</div>

## 一、功能介绍

把 A 会话的消息自动同步到 B 会话，让 QQ、微信、Telegram、Discord 等不同平台之间像「同一个群」一样互通。适用于任意 AstrBot 支持的平台。

- **多平台互通**：任意 AstrBot 平台之间双向同步消息、桥接群聊。
- **多源多目标**：一条规则的来源与目标都可填多个会话，一源可同时转发到多个目标。
- **规则管理**：每条规则可设备注、单独启停、单独隐藏来源信息；支持绑定码与一条命令两种建法。
- **来源信息头**：转发时自动标注平台 / 发送者 / 会话 ID，模板可自定义、可按规则隐藏。
- **消息过滤**：全局与规则两级（不过滤 / 黑名单 / 白名单），支持关键词与正则。
- **用户黑白名单**：按发送者 UID 精确过滤，只转发或只屏蔽指定用户。
- **内容类型筛选**：文字 / 指令 / 图片 / 表情 / 语音 / 视频 / 文件 / @提及 / 聊天记录 / 其他，十类可多选；「指令」默认不转发。
- **转发限流**：全局与规则级冷却，以及按间隔发送的发送队列（可设长度上限、暂停 / 恢复、一键清空）；一条消息发往多个目标时默认一起发出，间隔只隔在两条消息之间；同一来源会话的消息严格按发送顺序转发。
- **定时汇总（定时队列池）**：可让规则把一段时间内的消息先攒起来，每满一个周期（如 1 小时）只发一次——攒下的消息合并成一条聊天记录发出，不再一条条刷屏；也可设为每天固定时刻（如 23:00）汇总一次；攒下的条数少于设定门槛时也照样合并成一条记录发出（顶部汇总提示 + 这一条内容，只有一张图时就是「提示 + 一张图」）；只有开启「汇总的同时照常转发」时才允许进池内容以单条形式出现；没勾进「进汇总池的内容类型」的内容照常走普通流程，可单独设「未进池内容的发送间隔（秒）」控制它们的节奏（与发送队列间隔分开）。还可选择「汇总的同时照常转发」：消息正常发出之外再攒一份，到点汇总再发一遍。
- **媒体与聊天记录**：图片、语音、视频、文件照常转发，失败自动重试；合并转发默认交给协议端原生转发（内容、发送者、嵌套层数与卡片原样保留），跨平台或原生失败时自动改为展开重建，同样保留原始时间与发送者头像，记录里再套的记录也会一并转发（内层内容确实取不到时保留原样卡片；只有连卡片本身都拿不到才退回 `[聊天记录] 标题（N条）` 加卡片自带的几行消息预览）。
- **@ 转发**：默认把 @ 转为文本 `@昵称`；可选按目标群成员精确 @。
- **WebUI 转发面板**：插件详情页新增「跨平台消息转发」页面——追踪最近转发的消息（时间、状态、方式、规则、来源 → 目标、内容摘要，可筛选与搜索），查看并管理转发规则、发送队列与定时汇总池，详见下方「WebUI 转发面板」。
- **WebUI 配置**：全部配置项可在 AstrBot WebUI 可视化修改，也可用 `/mf` 系列命令。

### 安装

在 AstrBot 插件市场或 WebUI 安装页搜索 `astrbot_plugin_msg_forward_cc` 安装即可，无需额外依赖。

### 快速上手

1. 在**来源会话**发送 `/mf add`，得到 6 位绑定码。
2. 在**目标会话**发送 `/mf bind <绑定码>`，规则即创建完成。
3. 也可一条命令直接建规则：`/mf bindraw qq 654321 tg 123456`（QQ 群 → Telegram 群）。
4. 用 `/mf list` 查看规则编号与状态，`/mf help` 查看全部命令。

### WebUI 转发面板

在 AstrBot WebUI 的插件详情页打开「跨平台消息转发」页面，不用敲命令也能看清和管理转发（节点图 / 转发记录 / 发送队列 / 定时汇总 / 全局设置五个标签页）。顶部概览卡可直接点击：转发规则进节点图、队列积压与汇总待发进对应页面、累计已发送 / 累计失败直接跳到转发记录并带好筛选。页面铺满整个可视区域，宽屏时五个标签页排在左侧边栏、窄屏时收成顶部横排；待发消息与汇总池消息都以聊天气泡呈现，并采用聊天客户端布局：左侧是联系人列表（按规则 / 目标会话分组，只显示会话名与条数，鼠标悬停看完整规则与来源 / 目标），点击切换；右侧只显示当前联系人的对话与操作，不再平铺多张卡片；发送队列的间隔统一显示在对话顶部，每条消息只显示约还有多少秒，汇总池的来源 → 目标显示在对话顶部标题行（悬停看完整 UMO）；「待发消息」「汇总池」标题右侧的按钮可统一切换气泡靠左 / 靠右（选择会记住）；节点图工具栏可在「精简 / 复杂」模式间切换（只作用于规则编辑卡片）：默认精简只保留核心设置；复杂模式再显示全部高级字段；「全局设置」页始终可用。

- **转发记录**：最近 500 条转发动态（时间、状态、方式、规则、内容摘要），来源与目标以会话块展示（平台 · 群聊 / 私聊 · 群名称或昵称，取 AstrBot 会话别名，解析不到时显示会话 ID）；同一条来源消息转发到多个规则 / 目标只显示一条记录，卡片里列出每个出口的结果（目标会话、状态、方式、失败原因），显示来源、内容摘要、成功 / 失败统计与最近时间，可收起 / 展开；可按「待发送 / 已发送 / 失败」筛选与关键词搜索；排列方式支持瀑布流（默认）/ 网格 / 列表三种，另有独立「紧凑」开关可叠加；网格按正常左右顺序排，瀑布流同样按左右顺序、把卡片放进当前最短列以减少空隙；记录卡片来源后会列出命中的内容类型；排列与紧凑状态会被记住；记录保存在插件数据目录，重启 / 重载后仍可查看；转发记录、发送队列与汇总池里的图片 / 语音会尽量内联预览（图片可点击放大），视频显示为「点击播放视频」按钮，点击后在弹窗里播放（图片 / 语音超过 6 MB、视频超过 32 MB 或源文件已失效时显示占位提示）。
- **全局设置**：单独一页设置全局默认与总开关（左侧大类标签、右侧对应设置）——来源信息头模板、默认内容类型、聊天记录转发方式 / 层数 / 卡片预览 / 头像、全局过滤与用户黑白名单、发送队列（总开关 / 默认间隔 / 默认冷却 / 总上限 / 媒体本地化 / 节奏模式 / 多目标同批 / 缓存保留）、定时汇总（总开关 / 默认周期 / 合并门槛 / 提示位置 / 保留聊天记录）与合并记录外观、媒体下载 / 高级 @ / 平台名称映射等。
- **发送队列**：总开关（滑块）、默认间隔、总长度上限、媒体本地化、发送节奏、多目标同批、缓存保留时长都能在本页改——开关与下拉直接显示，数值项默认收在面板右上角「更多设置」里，展开后点一下才展开输入框（回车或失焦保存、Esc 取消）；总开关关闭后左侧边栏、顶部概览和「发送状态」卡都会标出「队列已停用 / 已停用」；「发送状态」卡点一下即可暂停 / 恢复；对话头部的「发送」按钮点一次只发队列第一条消息（连续点击逐条发出），对话底部的「全部发送」一次发完全部待发、「清空」丢弃全部积压；另有当前积压一览；积压消息按规则分组列出，每条可单独删除，也可整条拖动调整发送顺序。
- **定时汇总**：总开关（滑块）、默认周期、合并门槛、汇总提示显示方式、是否保留原有聊天记录都能在本页改（数值项默认收在面板右上角「更多设置」里，展开后点一下修改）；总开关关闭后同样标出「汇总已停用 / 已停用」；「汇总状态」卡点一下即可暂停 / 恢复定时汇总（暂停时消息照常入池、只是到点不自动发出；左侧边栏与顶部概览也会同步标出「汇总已暂停 / 已暂停」）；另有待发消息一览与各汇总池条数、下一轮倒计时、内容列表；单个池可在对话头部「立即发送」，对话底部的「全部发送」「清空」分别一次发完 / 清空全部汇总池；池内每条消息可单独删除或拖动调整合并顺序。
- **节点图（规则管理）**：同一个来源的规则自动归成一个来源节点、向右连到各自的出口规则节点（出口会话、转发方式与内容类型直接标在节点上）；同一个来源下目标会话相同的几条规则（例如一条收全部内容、另一条只收文字）默认就竖着紧贴排成一组，组与组之间留出明显间距，一眼能看出它们发往同一个群；白板式画布默认自动缩放并居中显示全部节点，支持滚轮缩放、左键拖空白平移，双击画布空白处可重新适应并显示全部节点；节点可拖动整理位置（拖过的节点保持你摆放的位置，不再自动归位，「重置布局」可恢复自动排列），把出口节点拖到另一个来源节点可改来源；点击节点在旁边弹出编辑面板，面板按「会话 / 基础 / 转发内容 / 转发方式与池子 / 过滤与名单 / 媒体与增强」分大类，每个大类可折叠；点击顶部的规则名字可直接改备注；继承全局的条目会收起下面的具体名单 / 内容类型。可设置全部规则级配置：来源 / 目标 / 启用 / 隐藏来源头 / 内容类型 / 过滤与用户名单 / 转发冷却（仅立即转发时显示）/ 队列间隔与长度上限 / 汇总池（周期、定点、同时照常转发、进池内容类型、未进池内容发送间隔、保留聊天记录）/ 媒体下载 / 高级 @ / 代理（来源 / 目标在「会话」区直接改，每行一条 UMO、可填多个，旁边「选择会话」可从已记录会话里搜索多选，也可继续用拖动节点改来源 / 拖节点整理位置；未单独设置的项留空或选「继承全局」），也可以「复制」「删除」「上移 / 下移」（编号与 `/mf list` 同步变化）；点击空白处面板收起；顶部「新建规则」或来源节点里的「用此来源新建规则」可创建规则：来源 / 目标旁边有高亮「选择会话」，可从 AstrBot 记录过的会话里按群名 / 昵称 / 别名 / UMO 搜索多选，并可单独筛选指定机器人（找不到就关闭选择器在文本框手动输入，每行一条 UMO，格式 `平台名:消息类型:会话ID`）。

页面每 4 秒自动刷新，操作前会先弹确认框。

### 使用前提

- 本插件要求 AstrBot **4.29.0 及以上**（WebUI 转发面板使用插件页面与插件 Web API）。
- 来源与目标会话都要接入 AstrBot，且对应平台适配器已配置好。
- AstrBot 与目标端不在同一容器（如 AstrBot 与 NapCat 分离部署）时，队列模式下转发媒体需先在 WebUI 配置 `callback_api_base`（基础配置 → 回调地址），否则对方可能取不到文件。
- 聊天记录（合并转发）只能发往 QQ 系平台，其它平台会降级为 `[聊天记录]` 文字。

---

## 二、指令

全部命令以 `mf` 开头，除 `/mf help` 外均为管理员权限。

### 绑定与规则

| 指令 | 说明 |
| --- | --- |
| `mf add` | 生成 6 位绑定码 |
| `mf bind <绑定码>` | 在目标会话接受绑定，创建规则 |
| `mf bindraw [源平台] 源ID [目标平台] 目标ID` | 一条命令直接建规则（平台简写见下） |
| `mf del <编号>` | 删除规则 |
| `mf list` | 列出当前会话相关的规则（每条规则下方另起一行显示「源 → 目标」，末尾有标记图例） |
| `mf listall` | 列出所有规则 |
| `mf hide <编号>` | 切换规则的来源信息显示 / 隐藏 |
| `mf toggle <编号>` | 启用 / 停用规则 |
| `mf remark <编号> [备注]` | 设置规则备注，留空清除 |

### 冷却

| 指令 | 说明 |
| --- | --- |
| `mf cooldown` | 查看冷却配置 |
| `mf cooldown default <秒>` | 设置全局默认冷却（0=关闭） |
| `mf cooldown <编号> <秒\|inherit>` | 设置规则级冷却（0=关闭，`inherit`=继承全局） |

### 过滤

| 指令 | 说明 |
| --- | --- |
| `mf filter` | 查看过滤配置（模式、关键词 / 正则） |

### 用户黑白名单

| 指令 | 说明 |
| --- | --- |
| `mf sender` | 查看用户黑白名单配置 |
| `mf sender default <off\|blacklist\|whitelist>` | 设置全局模式 |
| `mf sender default add <UID...>` | 往全局名单加 UID |
| `mf sender default del <UID...>` | 从全局名单删 UID |
| `mf sender default clear` | 清空全局名单 |
| `mf sender <编号> <模式\|inherit>` | 设置规则级模式（`inherit`=继承全局） |
| `mf sender <编号> add\|del <UID...>` / `clear` | 增删 / 清空规则级名单 |

> **UID 怎么拿**：在来源会话发送 AstrBot 自带的 `/sid` 指令，把输出里的 `UID: 「…」` 原样填入名单；换昵称、改群名片不影响判定。名单只做 UID 精确匹配；同一平台有多个适配器时写 `BotID:UID` 或 `平台名:UID`。

### 内容类型

| 指令 | 说明 |
| --- | --- |
| `mf content` | 查看内容类型配置 |
| `mf content list` | 查看可选内容类型与别名 |
| `mf content default <类型...>` | 设置全局默认（`all`=全选） |
| `mf content <编号> <类型...>` | 设置规则级内容类型（多选） |
| `mf content <编号> inherit` | 重置为继承全局 |

### 发送队列

| 指令 | 说明 |
| --- | --- |
| `mf queue status` | 查看队列状态与配置 |
| `mf queue on` / `mf queue off` | 启用 / 停用发送队列 |
| `mf queue interval <秒>` | 设置全局默认队列间隔（0=关闭） |
| `mf queue maxsize` | 查看队列总上限与各规则上限 |
| `mf queue maxsize <条数>` | 设置队列总上限（0=不限制） |
| `mf queue maxsize default <条数>` | 同上 |
| `mf queue maxsize <编号> <条数>` | 设置规则级队列长度上限（0=不限制） |
| `mf queue maxsize <编号> inherit` | 重置为继承全局上限 |
| `mf queue retention <小时>` | 队列媒体缓存保留时长（0=默认 24 小时） |
| `mf queue set <编号> <秒>` | 设置规则级队列间隔（0=关闭该规则队列） |
| `mf queue set <编号> inherit` | 重置为继承全局默认 |
| `mf queue clear` | 清空积压队列并清理这批消息的媒体缓存（定时汇总池里攒的媒体不受影响） |
| `mf queue flush` | 立即把发送队列积压全部发出（绕过队列间隔）；开启定时汇总时第一次只提示，60 秒内再发一次才真正执行 |
| `mf queue pause` / `mf queue resume` | 暂停 / 恢复队列消费 |

### 定时汇总（定时队列池）

| 指令 | 说明 |
| --- | --- |
| `mf digest status` | 查看汇总状态、合并门槛与各汇总池的攒发情况 |
| `mf digest on` / `mf digest off` | 启用 / 停用定时汇总总开关 |
| `mf digest interval <分钟>` | 设置全局默认汇总周期（0=关闭） |
| `mf digest set <编号> <分钟>` | 设置规则级汇总周期（0=关闭该规则汇总） |
| `mf digest set <编号> inherit` | 重置为继承全局默认 |
| `mf digest at <编号> <HH:MM>` | 设置该规则每天几点汇总一次（如 23:00；`off`=关闭，优先于周期） |
| `mf digest also <编号> <on\|off>` | 汇总的同时是否照常转发（on=消息正常发、汇总到点再发一遍；默认关） |
| `mf digest types <编号> <类型...>` | 设置该规则哪些内容类型进汇总池（如 `文字 图片`）；其余类型照常直接发出，`all`=全部进池 |
| `mf digest summary <inside\|separate\|off>` | 汇总提示放哪：`inside`=记录内部（默认，不额外发消息）、`separate`=单独一条、`off`=不显示 |
| `mf digest min <条数>` | 设置合并门槛：少于该条数就不合并、逐条单独发（1=总是合并） |
| `mf digest flush` | 立即把攒下的消息发出去（不等周期到点） |
| `mf digest clear` | 丢弃攒下还没发的消息 |

> 只想让文字、图片这类内容进汇总、聊天记录直接发出去时，用 `mf digest types <编号> 文字 图片`：勾中的类型攒进池，其余类型照常立即 / 按队列发出；想让这些「没进池」的内容按固定节奏发出，就在规则里设「未进池内容的发送间隔（秒）」，它与发送队列间隔分开管理。

> 进池的内容按「汇总的同时照常转发」开关行事：关闭（默认）时**只会**以汇总记录的形式按周期发出——合并失败时整批留在池里等下一轮、不拆成单条，条数不够合并门槛时同样合并成「汇总提示 + 内容」的一条记录；开启时才会出现「正常转发 + 汇总到点再发一遍」，失败时也会退回逐条单独发。

> 汇总优先于队列间隔与冷却（汇总本身就在按时限流）。默认「📦 定时汇总 · …」这行提示放在聊天记录里，不再单独占一条消息；想恢复单独一条或不显示用 `mf digest summary`。规则进入汇总模式后，媒体会在入池时就本地化，避免攒到一个周期后源文件已被清理。到点合并时先发一条汇总提示、再发聊天记录，共两条消息。「保留原有聊天记录」默认关闭＝聊天记录作为嵌套记录放进汇总记录；可按规则单独覆盖（继承全局 / 开启 / 关闭），开启后该规则的聊天记录原样单独发、只有普通消息才合并。规则默认只选一种节奏：周期分钟或每天定点（同时设置以每日定点为准）；想让消息照常转发、汇总到点再发一遍，用 `mf digest also` 或多目标规则。

> 在面板里给规则增删目标后，改动前就攒下的消息会自动并入新目标的汇总池——目标还在的照常发、已删掉的不再发；规则被整条删除时这些消息会一并丢弃（日志会记一条）。
> 合并记录的外观也能改（都在插件配置的「发送节奏」组里）：`digest_header_template` 自定义记录里第一行文案（占位符 `{window}`/`{count}`/`{rule}`/`{sources}`/`{part}`，留空用内置的「📦 定时汇总 · 时间范围 · 条数」（不含规则名）、填 `off` 就不加这一行）、`digest_forward_source` 卡片顶部标题、`digest_forward_prompt` 会话里外部那行文案、`digest_forward_nickname` + `digest_forward_uin` 把记录里所有人统一成一个昵称和 QQ 号（头像按 QQ 号取）。

### 其它

| 指令 | 说明 |
| --- | --- |
| `mf help` | 显示帮助 |

### 自然语言（LLM 函数调用）

开启 AstrBot 的模型函数调用后，不用记指令，直接对机器人说人话即可操作常用功能，例如：

- 「把发送队列里的消息立即发出来」→ 排空发送队列积压（等同 `mf queue flush`；开启汇总池时第一次会先跟你确认，再说一次才执行）
- 「队列积压多少了」「暂停一下队列」「清空队列」
- 「把定时汇总池攒的消息现在发出去」「清空汇总池」
- 「看看有哪些转发规则」「停用第 2 条规则」「删除第 3 条规则」

只读操作对所有成员开放；发送、暂停、清空、启停/删除规则等写操作仍仅管理员可用。复杂配置（新增绑定、冷却、过滤、内容类型、汇总周期等）请用指令或 WebUI。

> **UMO**：会话的唯一标识，格式 `平台名:消息类型:会话ID`，消息类型为 `GroupMessage`（群聊）或 `FriendMessage`（私聊），例如 `aiocqhttp:GroupMessage:654321`。

### `mf bindraw` 平台简写

| 简写 | 完整平台名 | 对应平台 |
| --- | --- | --- |
| `df` | `default` | 默认 |
| `qq` | `aiocqhttp` | QQ |
| `wx` | `weixin_oc` | 个人微信 |
| `tg` | `telegram` | Telegram |
| `dc` | `discord` | Discord |

省略平台时默认为 `default`；平台简写或群号后加 `s` 表示私聊；超过 3 个字母的平台名直接当完整平台标识使用（如 `aiocqhttp`、`weixin_oc`）。例：`/mf bindraw qq 654321 wx 123456`（QQ 群 → 微信）、`/mf bindraw 654321s 123456`（默认私聊 → 默认群）。

---

## 三、配置

全部配置项在 AstrBot WebUI 的插件配置页修改；运行时状态可用 `/mf filter`、`/mf sender`、`/mf content`、`/mf queue status` 查看。唤醒词用 AstrBot 全局配置（`wake_prefix`，默认 `/`），插件不单独设置。

<details>
<summary>基础设置（4 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 转发规则列表（`rules`） | template_list | `[]` | 转发规则，WebUI 中增删改；字段见「规则字段」 |
| 默认隐藏来源信息头（`default_hide_header`） | bool | `false` | 新建规则默认隐藏来源信息头 |
| 来源信息头模板（`header_template`） | text | 见下方 | 来源信息头模板，变量见下方 |
| 默认转发的内容类型（`default_content_types`） | list | 除「指令」外全选 | 新建规则默认内容类型；「指令」默认不勾 |

</details>

<details>
<summary>聊天记录转发（6 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 转发聊天记录时保留原始发送时间（`forward_keep_time`） | bool | `true` | 关闭则统一显示转发时间 |
| 合并记录的发送方式（`forward_send_mode`） | string | `auto` | `auto` 自动：能原生转发就原生（最快，发送者、嵌套层数与卡片最完整），记录里有能还原的聊天记录卡片时改走重建把内层还原；`native` 优先原生：始终先让协议端搬运，不因卡片改走重建（内层卡片可能显示成「[XML消息]」）；`rebuild` 优先重建：逐条重写，跨平台或需要严格按内容类型筛选时用，卡片尽量还原、取不回时原样发卡片。升级后旧的「原生转发 / 卡片重建」开关会自动折算成对应方式 |
| 转发聊天记录时获取发送者头像（`forward_node_avatar`） | bool | `true` | 让聊天记录显示发送者本人头像；昵称重名、已改名或不在机器人所在群时补不回来 |
| 聊天记录卡片预览（`forward_card_preview`） | string | `source` | `source` 来源 + 标题 / `title` 仅标题 / `off` 统一 `[卡片消息]` |
| 聊天记录最多保留几层（`forward_total_layers`） | int | `3` | 含最外层在内的总层数：`3` = 你转发的这条 + 里面套的两层。协议端对超过 3 层的处理不同——NapCat 会静默丢掉更深的记录、SnowLuma 会让整条转发失败、LLOneBot 不校验层数，所以填大于 3 的效果取决于目标协议端。填 `1` 表示只保留最外层，里面的记录显示为 `[聊天记录]` 文字 |

<details>
<summary>3 层上限的出处（技术细节）</summary>

各协议端在发送前对嵌套层数的处理方式不同，超限后的结果也不同。以下为实际代码行为。

**NapCat** — `packages/napcat-onebot/action/msg/SendMsg.ts` 的 `uploadForwardedNodesPacket`：

```ts
}, dp: number = 0) {                      // 从 0 开始递归
  for (const node of messageNodes) {
    if (dp >= 3) {
      logWarn('转发消息深度超过3层，将停止解析！');
      break;                              // 第 4 层直接丢弃
    }
    ...
    }, dp + 1);                           // 每钻一层 +1
```

超过 3 层时截断：消息仍会发出，但第 4 层及更深的内容被丢弃，发送方不会收到错误。

**SnowLuma** — `runtime/index.mjs` 的 `expandForwardTreeForTarget`：

```js
const MAX_FORWARD_DEPTH = 3;
async function expandForwardTreeForTarget(ref, resId, target, depth) {
  if (depth >= MAX_FORWARD_DEPTH)
    throw new MessageElementValidationError(
      "INVALID_FIELD", `forward nesting depth exceeds ${MAX_FORWARD_DEPTH}`, ...);
```

超过 3 层时抛错：整条转发失败，消息发不出去。

**LLOneBot** — `src/onebot11/transform/message/outgoing.ts` 的 `transformOutgoingSegments`：

```ts
case OB11MessageDataType.Node: {
  const content = segment.data.content ? message2List(segment.data.content) : []
  const inner = await transformOutgoingSegments(ctx, content, peer, true)
  ...
  nodes.push({ ... elements: inner.sendElements ... })
}
```

递归处理节点内容，自身不限制层数，层数上限交由 QQ 服务端处理；超过 3 层时的表现取决于服务端。

插件默认按 3 层处理，避免在限制更严格的协议端上整条转发失败；需要更深嵌套时可调大配置。

</details>

</details>

<details>
<summary>过滤与名单（4 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 消息过滤模式（`filter_mode`） | string | `off` | `off` 不过滤 / `blacklist` 命中不转发 / `whitelist` 命中才转发 |
| 全局过滤规则列表（`filter_patterns`） | template_list | `[]` | 每行一条：`regex:表达式`=正则，其余=关键词（不区分大小写） |
| 用户黑白名单模式（`sender_filter_mode`） | string | `off` | 按发送者 UID 过滤；名单为空时不生效 |
| 全局用户名单（`sender_filter_list`） | text | 空 | 每行一个 UID（`/sid` 获取），可写 `BotID:UID` / `平台名:UID` |

</details>

> 过滤分全局与规则两级，规则级留空继承全局。以唤醒词开头的消息归入内容类型「指令」，是否转发由「指令」勾选决定（默认不勾），与过滤模式无关。

<details>
<summary>发送节奏（队列、冷却与定时汇总）（18 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 默认转发冷却时间（`default_cooldown_seconds`） | int | `0` | 全局默认冷却秒数，0=关闭；规则级可覆盖 |
| 默认发送队列间隔（`default_queue_interval_seconds`） | int | `0` | 全局默认队列间隔，0=关闭 |
| 发送队列总开关（`queue_enabled`） | bool | `true` | 规则设置了队列间隔即按间隔发送；关闭后所有规则立即转发，可作紧急刹车 |
| 发送队列总长度上限（`queue_max_size`） | int | `0` | 全部规则合计的积压上限，0=不限制 |
| 队列媒体本地化（`queue_localize_media`） | string | `auto` | auto=原生转发的记录入队前不下载（发送时由协议端搬运），其余只拷贝可能失效的媒体；always=全部本地化；off=不本地化（最快，队列延迟后源文件被清理可能导致发送失败） |
| 队列发送节奏（`queue_pacing_mode`） | string | `start` | 三种都是按顺序逐批发，区别只在间隔从哪算：finish=从上一批发送完成算（慢记录会把后面整体推后）；start=从上一批开始发送算（默认，它耗时超过间隔时下一批紧接着发）；per_message=**空闲满一个间隔时直接发**，否则每批在上一批之后等满一个间隔（连发即 90s、180s、270s…） |
| 多目标同批发送（`queue_batch_targets`） | bool | `true` | 开（推荐）：同一条消息发往多个目标时这些目标一起发出，队列间隔只在两条消息之间生效——3 个目标不再分别等 0s / 90s / 180s；关：每个目标各占一次间隔，发送更分散（多目标同时发更容易触发风控时选它），代价是多目标到达时间明显错开 |
| 队列媒体缓存保留时间（`queue_media_retention_hours`） | int | `24` | 队列媒体缓存保留小时数，0=默认 24；重启时清空 |
| 定时汇总总开关（`digest_enabled`） | bool | `true` | 规则设置了汇总周期即进入定时汇总；关闭后所有规则按普通流程（队列 / 立即）转发，可作紧急刹车 |
| 默认定时汇总周期（`default_digest_interval_minutes`） | int | `0` | 新建规则的默认汇总周期，每满该分钟把攒下的消息合并发一次；0=关闭定时汇总 |
| 定时汇总合并门槛（`digest_merge_min_count`） | int | `2` | 攒下的条数达到该值才合并成一条聊天记录；少于该值改为逐条单独发（1=总是合并） |
| 汇总提示怎么显示（`digest_summary_mode`） | string | `inside` | `inside`=「📦 定时汇总 · …」放进聊天记录内部，不额外发一条消息（默认）；`separate`=先单独发一条提示；`off`=不显示 |
| 汇总提示文案（`digest_header_template`） | string | 空 | 自定义聊天记录里第一行的文案，支持占位符 `{window}`（如「近 30 分钟」）、`{count}` 条数、`{rule}` 规则名、`{sources}` 来源会话、`{part}` 分批序号，`\n` 可换行；留空=用内置「📦 定时汇总 · …」；填 `off` 或 `-`=不加这一行 |
| 合并记录卡片顶部标题（`digest_forward_source`） | string | 空 | 定时汇总合并出的聊天记录，卡片内部的顶部标题；留空=协议端默认「群聊的聊天记录」 |
| 合并记录外部文案（`digest_forward_prompt`） | string | 空 | 聊天记录这条消息在会话里「外面」显示的那行文案；留空=协议端默认「[聊天记录]」 |
| 合并记录统一昵称（`digest_forward_nickname`） | string | 空 | 合并记录里所有发送者节点都显示成这个昵称；留空=保留原发送者 |
| 合并记录统一 QQ 号（`digest_forward_uin`） | string | 空 | 合并记录里所有发送者节点都用这个 QQ 号，头像取该号的头像（QQ 合并转发的头像只能按 QQ 号取，不能直接传图片）；留空=保留原发送者；填 `default`（或 `0`/`-`）= 统一用默认头像 |
| 定时汇总保留原有聊天记录（`digest_preserve_forward`） | bool | `false` | 全局默认值；规则里可单独覆盖（继承全局 / 开启 / 关闭）。开启后，攒下的消息里本身是聊天记录（合并转发）的原样单独发出、不塞进汇总记录；其余普通消息仍合并成一条。关闭（默认）则聊天记录作为嵌套记录放进汇总记录里 |

> 三种模式在同一规则内都逐条串行（顺序有保证）。`per_message` 的计划时刻入队时定死，重建 / 发送慢只会让实际发出晚于计划，不会打乱已排好的间隔。

> WebUI 里这一组的定时汇总项收在「定时汇总」子组中：其中 `digest_header_template` / `digest_forward_source` / `digest_forward_prompt` / `digest_forward_nickname` / `digest_forward_uin` 这 5 项再往下收进默认折叠的「合并记录外观」小组，全部留空即保持默认外观。

</details>

> 队列模式下冷却不生效（只有队列间隔在限流），需要冷却限流请关闭该规则的队列间隔。

<details>
<summary>增强功能（5 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| 发送媒体前先下载到本地（`download_media_before_send`） | bool | `false` | 跨设备提示找不到文件时开启 |
| 按昵称反查 @ 对象（`at_nickname_lookup`） | bool | `false` | 开启后把 `@昵称` 精确 @ 到目标群成员，仅 QQ 系有效 |
| 群成员列表缓存时长（`at_nickname_lookup_cache_ttl`） | int | `300` | 成员列表缓存秒数，0=每次重新获取 |
| 额外允许 @ 透传的目标平台（`at_passthrough_extra_platforms`） | list | `[]` | 自建 QQ 适配器在此追加平台名（内置已含 QQ 系平台） |
| 平台名称映射（`platform_names`） | list | `["aiocqhttp=QQ"]` | 平台显示名映射，格式见下方 |

</details>

<details>
<summary>规则字段（22 项）</summary>

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `enabled` | bool | 是否启用；关闭后规则保留但不再转发 |
| `remark` | string | 规则备注，留空显示 `source_umo → target_umo` |
| `source_umo` | text | 来源会话，每行一条，可多个（任一命中即触发） |
| `target_umo` | text | 目标会话，每行一条，可多个 |
| `hide_header` | bool | 隐藏来源信息头 |
| `filter_mode` | string | `inherit` 继承全局 / `off` / `blacklist` / `whitelist` |
| `filter_patterns` | list | `regex:表达式` 或关键词；留空继承全局 |
| `sender_filter_mode` | string | `inherit` / `off` / `blacklist` / `whitelist` |
| `sender_filter_list` | text | 每行一个 UID 或 `BotID:UID`；留空继承全局 |
| `cooldown_seconds` | int | 冷却秒数，0=关闭；不填=继承全局 |
| `queue_interval_seconds` | int | 队列间隔秒数，0=立即发送；不填=继承全局 |
| `queue_max_size` | int | 规则级积压上限，0 或不填=不限制 |
| `digest_interval_minutes` | int | 定时汇总周期（分钟），0=关闭该规则汇总；不填=继承全局 |
| `digest_daily_at` | string | 每日定点汇总时刻 `HH:MM`（如 `23:00`），空=不用；与周期同时设置时以本项为准 |
| `digest_content_types` | list | 哪些内容类型进汇总池，空=规则转发的内容全部进池；勾选后只有这些类型进池，其余照常直接发出（如只勾「文字」「图片」，聊天记录就直接发出去） |
| `digest_unpooled_interval_seconds` | int | 未进池内容的发送间隔（秒）：定时汇总下「进汇总池的内容类型」没勾中的内容按该间隔逐条发；0 或不填=不延迟（沿用立即 / 发送队列间隔）。与 `queue_interval_seconds` 分开 |
| `digest_also_send` | bool | 汇总的同时是否照常转发：on=正常转发 + 汇总到点再发一遍；默认关 |
| `download_media_before_send` | string | `inherit` / `true` / `false` |
| `content_types` | list | 转发的内容类型（含「指令」「聊天记录」），空=继承全局 |
| `at_nickname_lookup` | string | `inherit` / `true` / `false` |
| `use_proxy` | bool | 媒体下载是否走代理 |
| `proxy_url` | string | 代理地址，仅 `use_proxy` 开启时生效 |

</details>

<details>
<summary>平台名称映射（参考）</summary>

每项格式 `原始平台名=显示名`，默认已包含全部常见平台映射（`default=默认`、`aiocqhttp=QQ`、`qq_official=QQ官方机器人`、`weixin_oc=个人微信`、`telegram=Telegram`、`discord=Discord`、`lark=飞书`、`dingtalk=钉钉`、`kook=KOOK`、`slack=Slack`、`vocechat=VoceChat`、`line=LINE`、`satori=Satori`、`matrix=Matrix`、`misskey=Misskey`、`mattermost=Mattermost`、`wecom=企业微信`、`wecom_ai_bot=企微AI机器人`、`weixin_official_account=微信公众号`、`qq_official_webhook=QQ官方机器人(Webhook)`）。删空列表则全部平台显示原名。

</details>

<details>
<summary>来源信息头模板（参考）</summary>

| 变量 | 含义 |
| --- | --- |
| `{sender_name}` | 发送者昵称 |
| `{sender_id}` | 发送者 ID |
| `{platform}` | 平台名称 |
| `{msg_type}` | 消息类型（群聊 / 私聊） |
| `{conversation_id}` | 会话 ID |

默认模板：

```
[转发] {sender_name} ({sender_id})
来自 {platform} 的 {msg_type}（ID: {conversation_id}）消息
```

</details>

---

## 四、其它

### 平台兼容性

支持 AstrBot 官方全部平台适配器；各平台之间「文字 / 图片 / 语音 / 动图 / 视频 / 合并消息 / 文件」的实测结果见 **[平台兼容性测试](agent-docs/platform-compatibility.md)**。

### 贡献

欢迎提交 Bug 报告、功能建议、PR 与测试记录（请注明平台、会话与规则）。

### 许可证

本插件以 **AGPL-3.0** 开源（见 [LICENSE](LICENSE)）：插件在 AstrBot（AGPL）基础上开发，并派生自 `astrbot_plugin_msg_transfer`，因此沿用同一许可证。

### 上游来源

- 框架：[AstrBot](https://github.com/AstrBotDevs/AstrBot)（AGPL-3.0）
- 前身项目：[Siaospeed/astrbot_plugin_msg_transfer](https://github.com/Siaospeed/astrbot_plugin_msg_transfer)
- 本仓库：[XTsat/astrbot_plugin_msg_forward_cc](https://github.com/XTsat/astrbot_plugin_msg_forward_cc)（作者：XTsat）
