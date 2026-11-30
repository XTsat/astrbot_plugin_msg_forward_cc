# AGENTS.md — astrbot_plugin_msg_forward_cc（跨平台消息转发）

> 本文件是任何 AI 编码代理（agent）进入本项目时的**必读**工作说明书。
> 它约定插件的架构、代码规范、文档维护规则。任何对代码、配置、行为的改动，都必须同时遵守本文档的规则。
>
> 适用项目：`astrbot_plugin_msg_forward_cc`（AstrBot 跨平台消息转发插件，Python 单文件）。
>
> **模板版本**：v0.2.3（2026-11-24） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本，最新版见该仓库 `main` 分支；已回填本项目的插件名、命令前缀、目录结构、命令表与项目特有约定。
> 用户说「更新 AGENTS」时按此流程：① 打开来源仓库该模板的 `AGENTS.md`，比对头部「模板版本」——一致也要做 ③（版本号相同 ≠ 正文齐全：重写过的文件版本号照样写得对）→ ② 不一致则拉取来源模板最新版（**用 GitHub contents API 或带 cache-buster 的 raw URL**，`raw.githubusercontent.com` 直链有 CDN 缓存，可能拿到旧版）→ ③ 先跑上游 `tools/sync-check.sh <本项目路径>` 拿到缺失清单，再与本地逐节比对（含 `docs/` 下各细则页）→ ④ 合并（保留本项目已回填的插件名、命令前缀、目录结构与项目特有约定）→ ⑤ 展示 diff 与改动清单，等用户确认后再落盘，并把头部「模板版本」同步改为合并到的版本。**禁止整文件覆盖**。

---

## 1. 项目概览

基于 **AstrBot** 框架的跨平台消息转发插件（AGPL-3.0），用于在不同聊天平台（QQ、微信、Telegram、Discord 等）之间同步消息、桥接群聊。由 [Siaospeed/astrbot_plugin_msg_transfer](https://github.com/Siaospeed/astrbot_plugin_msg_transfer) 修改而来，作者 XTsat。

核心能力：通过「转发规则」把 A 会话的消息自动同步到 B 会话，支持来源信息标注、规则启停与备注、多源多目标规则、消息过滤、用户黑白名单（按发送者 UID）、转发冷却、发送队列、内容类型筛选、@ 转发与昵称反查、媒体本地化转发、媒体下载代理三态。

最小依赖：AstrBot 4.x 运行时 + 纯 Python 标准库 + AstrBot API。

---

## 2. 目录结构与架构

### 2.1 文件清单

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件主体，全部逻辑（单文件风格） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（389 行） |
| `metadata.yaml` | ✅ | 插件元数据（v0.8.3，支持 19 个平台） |
| `README.md` | ✅ | 中文文档（功能 / 指令 / 配置 / 其它四大板块，只写用户视角） |
| `docs/platform-compatibility.md` | ✅ | 平台兼容性测试记录（各平台 × 各消息类型的实测结果），README 只保留一句指向 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `LICENSE` | ✅ | AGPL-3.0 |
| `logo.png` | ✅ | 插件图标 |
| `AGENTS.md` | ✅ | 本文件（agent 工作说明书） |

> 无 `requirements.txt`：全部依赖已由 AstrBot 运行时自带或按需惰性 import。
> 插件目录位于 AstrBot 4.x 的 `data/plugins/`（`addons/` 是 3.x 旧路径，已废弃）。
> `metadata.yaml` 必填 `name` / `desc` / `version` / `author`，推荐 `display_name` / `repo`，可选 `support_platforms` / `tags`（**全量、单概念**关键词，README 头部只挑重点） / `short_desc`；`astrbot_version` 只在能明确最低支持版本时才填，说不准就保持注释状态，不写估算范围。
> `_conf_schema.json` 是扁平 `{key: {type, description, default, ...}}` 字典（详见 5.1），没有 `fields` 数组之类的自造外壳。
> 本项目不使用 `views/`（WebUI 可视化视图）、`pages/`（旧兼容目录）与 `.astrbot-plugin/`（i18n）目录——全部交互走聊天指令 + 配置表单。
> ⚠️ **有意偏差（许可证）**：上游模板要求「许可证按需创建、README 不放许可证章节」。本项目派生自 AstrBot（AGPL）与 `astrbot_plugin_msg_transfer`，**必须**保留 AGPL-3.0：`LICENSE` 文件与 README 的许可证说明都是必需的，不按上游删除。

### 2.2 架构风格：单文件 + 分区注释

本项目采用**单文件风格**，所有逻辑集中在 `main.py`，用 `# ---- 分区名 ----` 分隔条组织：

```
工具与数据路径（常量、MIME 映射）
→ 内容类型筛选（组件 → 类型键、按类型过滤）
→ 指令识别（唤醒词解析、消息链开头的指令名识别）
→ 合并转发（聊天记录）展开（拉取内容重建 / 嵌套递归展开 / 时间保留 / 目标平台降级）
→ 媒体工具函数（下载 / 重建 / 本地化 / 序列化）
→ 消息链清洗（@ 清洗、File 清洗、At 转发策略）
→ 存储层 MsgForwardStore（无锁简化）
→ 插件主体 MsgForward（__init__ / 命令 / 转发主逻辑）
```

依赖方向：工具函数不依赖类实例（全模块级函数），类方法只调用模块级工具函数与 `self.config`。

AstrBot 插件有两种主流架构风格——**单文件**（逻辑集中、按分区注释组织）与**分层多文件**（`main.py → core → utils / domain`，依赖严格单向）。本项目长期沿用**单文件**风格（行数已超模板建议的 1500 行，仍按分区归位、不做大规模拆分）；若未来拆分，必须改为分层多文件的单向依赖结构，并在整个生命周期内保持一致，不混用两种风格。

分层多文件的目录约定（当前**不适用**，未来拆分时按此执行）：`domain/` 是数据定义层（constants / config / schemas），最底层、无内部依赖；`utils/` 是通用工具层（font / image / hash 等），禁止 import `core/` 或 `main`；`core/` 是核心业务层（analyzer / renderer / worker），纯 Python 逻辑。新增常量放 `domain/constants.py`，禁止散落硬编码；新增配置项改 `domain/config.py` 的 dataclass 字段 + 兜底逻辑 + `_conf_schema.json`。

### 2.3 指令识别（唤醒词 / 指令消息，模块级）

- 唤醒词**只取 AstrBot 全局配置**（`wake_prefix`，默认 `/`）：插件不提供额外前缀设置、也没有对应配置项或命令
- `_DEFAULT_COMMAND_PREFIX`：读取全局配置失败时的兜底 `/`
- `_parse_wake_prefixes(raw)`：解析全局唤醒词（text / list 均可）→ 去重后按长度倒序，保证「/mf」这类长唤醒词优先于「/」匹配
- `_global_wake_prefixes()`：每次判定现读 AstrBot 全局 `wake_prefix`；读取失败告警并退回 `/`
- `_leading_plain_text(chain)`：取消息链开头连续的文字，跳过在前的 At / Reply（`@机器人 /help`、引用回复后 `/help` 同样识别）；遇到第一个非文字组件即停止。**必须在原始消息链上判断**——AstrBot 唤醒阶段会把唤醒词从 `message_str` 摘掉（`/help` 到插件时 `message_str` 已是 `help`）
- `_match_wake_prefix(text, prefixes)`：判断文本是否以唤醒词开头，返回 `(唤醒词, 指令名)`；原文与 NFKC 归一化文本都比对（兼容中文输入法打出的全角 `／`、`！`），唤醒词按长度倒序匹配；只有唤醒词、后面没有指令名（如单独一个 `/`）不算指令
- `_command_info_of_chain(chain, prefixes)`：`_leading_plain_text` + `_match_wake_prefix` 的组合入口
- 识别结果只用于把指令消息归入内容类型 `command`（见 6.7），不再有独立的指令过滤开关

### 2.4 合并转发（聊天记录）展开（模块级）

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

### 2.5 媒体处理工具函数（模块级）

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

### 2.6 存储层 `MsgForwardStore`

- 维护 `pending.json`，提供 `load_pending / save_pending / add_pending / pop_pending`（pop 不存在的 code 抛 KeyError）
- 无锁简化（见源码注释），数据量小、单进程访问

### 2.7 插件主体 `MsgForward(star.Star)` 生命周期

- `__init__(self, context, config)`：初始化 data_dir（`StarTools.get_data_dir("msg_forward_cc")`）、`pending_file` / `queue_file`、媒体缓存目录、内存冷却表 `_cooldowns`（key = `source_umo|target_umo` → 结束时间戳）、冷却失效告警去重集合 `_cooldown_warned`、发送队列 `_send_queue`（asyncio.Queue）与按规则积压计数 `_queue_rule_counts`、每个队列桶在途的发送任务 `_queue_tasks`、worker/清理任务句柄、暂停标志 `_queue_paused`、同一来源会话的转发顺序锁 `_forward_order_locks` 与引用计数 `_forward_order_lock_refs`（见 6.5）；随后执行 `_migrate_legacy_umo_lists()`（旧版 list 格式 UMO 字段 → 每行一条 text，修复 WebUI 校验失败，仅在有 list 值时迁移并保存）、`_migrate_config_groups()`（旧分组 `media` / `at` / `platform` 的存量值搬进 `enhance`）、`_migrate_forward_mode()`（旧「原生转发 / 卡片重建」两开关折算成三态 `forward_send_mode`）、`_migrate_forward_layers()`（旧「再展开层数」`forward_max_depth` 折算成「总层数」`forward_total_layers`，+1）与 `_migrate_queue_pacing_mode()`（已移除的 `independent` / `split` 折算成 `per_message` 并保存）
- `initialize()`：恢复持久化队列（`_restore_persisted_queue`）→ 启动队列 worker → 启动时清理媒体缓存 → 启动每小时定期清理任务
- `terminate()`：取消 worker 与清理任务

### 2.8 核心数据流

```
事件进入 forward_message（@filter.event_message_type(ALL)）
→ 匹配 source_umo 命中的所有规则（多源：每行一条 UMO）
→ 清洗链（@ 清洗 → File 清洗 → 无 URL File 调 API 取下载 URL）
→ 合并转发展开（Forward → 拉取内容重建 Nodes，递归展开嵌套记录并保留原始时间；失败/跨平台降级为 [聊天记录]）
→ 逐规则：启停检查 → 关键词/正则过滤 → 用户黑白名单（按发送者 UID）→ 内容类型筛选（指令消息按 `command` 类型判定，默认不勾=不转发）→ 冷却/队列分支
→ 逐目标：At 策略（默认文本化 / 反查精确 @）→ 合并转发目标平台降级 → 前置来源头 → 发送（或入队）
→ 失败三级兜底重试（超时重试 → 媒体本地化 → 远程 URL）→ 冷却写入 / 队列 worker 按间隔发送
```

---

## 3. 技术栈与依赖

- **Python 3.10+**（AstrBot 4.x 最低要求），现代联合类型写法（`dict | None`、`list[dict]`）
- **AstrBot API**：`astrbot.api.star`（star, Context, Star, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）、`astrbot.core.message.components`（At, Plain, Image, Record, Video, File, Face, Forward, Json, Node, Nodes）、`astrbot.core.message.message_event_result`（MessageEventResult）
- **依赖管理**：不引入新依赖，纯标准库（json/re/secrets/time/pathlib/string/tempfile/ssl/socket/urllib）+ AstrBot API；`aiohttp` / `certifi` 在 `_download_url_to_local` 内惰性 import（AstrBot 运行时已自带，仅用于兜底媒体下载，import 失败时降级为占位文本，不影响其余功能）；`astrbot.core.astrbot_config` / `astrbot.core.file_token_service` 在文件服务函数内惰性 import
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由见 4.3
- **禁止引入**：不引入与原功能无关的依赖，非必要不新增 `requirements.txt`

---

## 4. 核心代码规范

### 4.1 类型与语法

- Python 3.10+ 现代联合类型写法（`str | None`、`list[dict]`、`tuple[str, str]`）
- 函数签名完整类型注解（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 现有历史代码部分命令方法未标注返回类型（现状差距）；**新增/修改代码严格执行完整注解，不主动大规模重构旧代码**
- 不 yield 的事件监听方法标注 `-> None`；`AsyncGenerator[MessageEventResult, None]` 只用于真正 yield 的命令 / 事件处理方法
- 禁止 `Any` 作为类型注解（调用方签名强制要求时除外），禁止 `# type: ignore`
- `@register` 传入的版本号、README 版本徽章、i18n 版本文案**都不是版本源**；需要「插件版本」时一律以 `metadata.yaml` 的 `version` 为准（发布时同步，见 7.1）

### 4.2 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`_MIME_EXT_MAP`、`_DEFAULT_MEDIA_EXT`、`_QQ_TARGET_PLATFORMS`） |
| 模块级工具函数 | `snake_case`，下划线前缀区分内部实现（`_download_url_to_local`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_should_forward`） |
| Web API 方法 | `api_` 前缀（本插件无 Web API，未来加 `register_web_api` 处理器时遵循） |
| 命令方法 | `cmd_` 前缀（`cmd_bindraw`、`cmd_queue_status`） |
| 类名 | `PascalCase`（`MsgForward`、`MsgForwardStore`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

### 4.3 注释与日志

- 注释只写 non-obvious reason；docstring 用中文说明用途/参数/返回（私有方法用途明显可省略）；禁止残留被注释掉的旧代码与调试输出
- 代码分区用 `# ---- 分区名 ----` 分隔条
- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库 logging」这类降级分支），也**禁止** `loguru` 等第三方日志库——AstrBot 官方插件文档原文是「请务必使用 `from astrbot.api import logger` 来获取日志对象，而不是使用 `logging` 模块」。`astrbot.api.logger` 按**调用位置**路由到本插件专属 logger（`astrbot.plugin.<插件名>`），插件内任意模块直接 import 即自动归属，无需自建或层层传递；自建 logger 的名字对不上这条链路，日志没有插件归属、插件详情页的独立日志等级与面板按插件筛选都不生效
- 日志统一 `logger.info/error/warning`，错误信息带 ❌/⚠️ emoji 前缀；分类记录（ValueError = 非法参数/非法 session，OSError = 文件/IO 错误）；单规则失败不影响其他规则；禁止空 `except: pass`（除非注释说明理由）
- **新增 / 修改的日志必须带 `[astrbot_plugin_msg_forward_cc]` 前缀**（对齐远端模板）；历史日志未带前缀，不强制回改
- 精确捕获异常类型（`asyncio.TimeoutError`、`OSError`、`ValueError` 等）；确需 `except Exception` 兜底时在注释里写明理由（历史代码已有此写法，不强制回改）
- **可脱离 AstrBot 单测的层**（本项目为单文件，暂不适用；未来拆分时）：留一个可注入的 logger 出口（如 `core/logger.py` 的 `get_logger()` / `set_logger()`），由 `main.py` 在 `initialize()` 注入，未注入时写 stderr 兜底；并用一条 AST 测试守住「全仓无 `import logging` / `loguru`」

### 4.4 错误处理与防御性编程

- 面对不规范输入必须优雅 fallback：配置值防御式校验（`max(1, int(...))`、`(TypeError, ValueError)` → 默认值/降级）
- 外部 IO 必须 try/except 并记录日志，不允许静默吞异常
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本（媒体下载失败 → `Plain` 占位）

### 4.5 并发

- 异步方法使用 `async/await`，禁止阻塞事件循环
- 后台任务用 `asyncio.create_task`（队列 worker、定期清理），`terminate()` 中取消
- 队列用 `asyncio.Queue`；冷却表/积压计数为纯内存 dict，无跨线程访问
- 新增代码里的阻塞型 / CPU 密集操作（图片处理、大 payload 编解码、批量文件写入）走 `asyncio.to_thread`，禁止在事件循环里同步阻塞（历史的小文件同步写入不强制回改）
- 需要限制并发时用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，并在 `finally` 中取消未完成任务
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

### 4.6 回复消息与权限

- 回复消息统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格
- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`；本项目除 `help` 外**全部命令均为 ADMIN 权限**（v0.4.7 起）

### 4.7 配置文件操作

- 配置文件改动后必须调用 `self.config.save_config()`
- 数据文件写操作走 `save_json`（原子写入），不在业务代码里直接 `open().write()`

### 4.8 WebUI 视图（`views/`）

本项目**不提供** WebUI 可视化视图（无 `views/`、`pages/` 目录）：只是让用户填几个配置项时用 `_conf_schema.json` 就够了，不为好看写页面。

若未来确实需要视图（表单复杂、需要状态面板 / 日志 / 文件上传下载 / SSE 实时流 / 图表），按上游模板 4.10 执行，关键约束：
- 目录 `views/<view>/index.html` 是唯一入口，不新建 `pages/`（旧兼容别名）；新增 / 删除视图后需重载插件
- 前端零构建（原生 ES module + 自己的 CSS），通信只走 `window.AstrBotPluginView` bridge，**禁止裸 `fetch` / `new EventSource`**（沙箱 iframe 拿不到 Dashboard 会话，必然 401）；拿不到 bridge 要有中文兜底提示
- 后端用 `context.register_web_api(f"/{PLUGIN_NAME}/<action>", ...)`，路由带插件名前缀、视图侧 endpoint 不带；服务端自己校验入参并限制上传大小
- 沙箱没有 `allow-same-origin` / `allow-popups`：不能用 `localStorage` / `cookie` / `window.open` / `target="_blank"`
- 标题 / 描述写 `.astrbot-plugin/i18n/<locale>.json` 的 `views.<view_name>.*`
- 实现前先通读上游 4.10 全文（bridge 就绪时机、沙箱限制、自检清单）

---

## 5. 配置与数据文件

### 5.1 配置 Schema（_conf_schema.json）

所有配置项中文名取自 `_conf_schema.json` 的 `description`（`hint` 是右侧问号里的补充说明，不作配置名），引用格式：中文名（`key`）。配置持久化在 AstrBot 插件配置 `self.config`，`save_config()` 保存。

新增配置项的固定顺序：先补 `_conf_schema.json`，再在代码里实现读写，最后同步 README 配置表与 CHANGELOG；**schema 里有的项必须在 README 配置表中出现**（漏写 = 文档不全）。

> ⚠️ **改分组名 / 合并分组的硬约束**：AstrBot 在插件 `__init__` **之前**就按 schema 裁剪配置——schema 里没有声明的键会被直接丢弃并写回磁盘。因此**不能**靠「插件启动时读旧分组再迁移」保住存量值（那时旧键已被删）。要改分组，必须先在新 schema 里把旧分组继续声明为 `invisible: true`（如当前 `media` / `at` / `platform`；合并进 `forward_send_mode` 的旧开关 `forward_native_relay` / `forward_card_auto_rebuild`、被改成总层数的旧键 `forward_max_depth` 同理保留为 invisible），值才会被保留，插件再在 `_migrate_config_groups()` / `_migrate_forward_mode()` 里搬到新位置；**确认所有用户升级完毕后**，才能在下个大版本删掉这些隐藏旧项。迁移判据是「旧值 ≠ 旧分组默认值 且 新分组仍是新分组默认值」——不能只看「新分组有没有这个键」，AstrBot 会把新分组填成默认值。

`_conf_schema.json` 是**扁平字典**：顶层 key 就是配置项 key，值是该配置项的 schema 节点——没有 `fields` 数组、没有 `schemaVersion` 之类的自造外壳（AstrBot 直接把整个 JSON 当「key → 节点」解析，套错外壳等于没有配置项）。常用节点字段：`type`（必填，`string` / `text` / `int` / `float` / `bool` / `object` / `list` / `dict` / `template_list`）、`description`（WebUI 显示的配置名）、`hint`（问号提示）、`default`、`options` + `labels` + `subtitles`（下拉选项）、`slider`（`{"min","max","step"}`，仅 int / float）、`secret`（密钥遮罩）、`invisible`、`items`（`object` / `dict` 的子 schema）、`_special`（用户 / 会话选择器）。配置分组用 `object` 嵌套表达（子 schema 放 `items`），不要发明分组字段。

**全局配置：**（schema 按类别用 `object` 分组：`basic` / `forward` / `filter` / `queue` / `enhance`，分组顺序即 WebUI 展示顺序，越常用越靠前；`rules` 为顶层 template_list。代码读取统一走 `_conf_get(key)` / `_conf_set(key, value)`，它们按 `_CONFIG_GROUPS` 映射到分组路径，并兼容旧扁平结构与已合并的旧分组（`media` / `at` / `platform` → `enhance`，由 `_migrate_config_groups` 在启动时搬迁））

| 配置项 | key | 类型/默认 | 说明 |
|------|------|------|------|
| 默认隐藏来源信息头 | `default_hide_header` | bool, false | 新建规则默认隐藏来源头 |
| 来源信息头模板 | `header_template` | text | 变量 `{sender_name}{sender_id}{platform}{msg_type}{conversation_id}`，留空用默认格式 |
| 消息过滤模式 | `filter_mode` | string, off | off / blacklist / whitelist |
| 全局过滤规则列表（每行一条） | `filter_patterns` | text | `regex:` 前缀=正则，其余=关键词（不区分大小写） |
| 用户黑白名单模式 | `sender_filter_mode` | string, off | off / blacklist / whitelist；按消息发送者 UID 过滤，名单为空时不生效 |
| 全局用户名单（每行一条） | `sender_filter_list` | text | UID（`/sid` 输出，`event.get_sender_id()` 精确匹配）或 `BotID:UID` / `平台名:UID`；留空=不按用户过滤 |
| 默认转发冷却时间（秒） | `default_cooldown_seconds` | int, 0 | 规则未显式设置时继承 |
| 默认发送队列间隔（秒） | `default_queue_interval_seconds` | int, 0 | 规则未显式设置时继承 |
| 发送队列总开关 | `queue_enabled` | bool, true | 规则设了间隔即入队；关闭后所有规则立即转发（紧急刹车） |
| 队列媒体缓存保留时间（小时） | `queue_media_retention_hours` | int, 24 | 0=默认 24；重启时自动清理全部缓存 |
| 发送队列总长度上限 | `queue_max_size` | int, 0 | **全部规则合计**的队列积压上限，0=不限制；与规则级独立上限同时生效（先判总上限、再判规则级） |
| 队列媒体本地化 | `queue_localize_media` | string, auto | auto=原生转发的记录入队前不下载（发送时由协议端搬运，用不到重建链），其余媒体只拷贝可能失效的本地临时路径 / 远程 URL，自带 base64 与已在缓存的跳过；always=全部本地化（回退链最稳）；off=不本地化（最快，队列延迟后源文件被清理可能导致发送失败，失败后仍有重下/占位兜底） |
| 队列发送节奏 | `queue_pacing_mode` | string, start | 三种模式共同点：队列空闲（没有积压、没有在途发送、距上一条已过间隔）时第一条立即发。区别在间隔起算点与是否等上一条——finish=上一条发送完成 + 间隔（含本地重建 / 发送 / 降级重试耗时，慢记录把后面整体推后；桶内逐条串行）；start=上一条开始发送（worker 派发）+ 间隔，它耗时超过间隔时下一条在它发完后立即补发（桶内逐条串行）；per_message=每条消息「到达时刻 + 间隔」（`due_at`），到点就派发、**不等上一条是否发完**（同一个桶允许多条同时在发，上一条慢时可能后发先到），队列空闲时 `due_at=0` 立即发；兼容早期别名 legacy（=finish）与已移除的 independent / split（都折算成 per_message） |
| 发送媒体前先下载到本地 | `download_media_before_send` | bool, false | 跨设备转发提示找不到文件时才开启 |
| 转发聊天记录时保留原始发送时间 | `forward_keep_time` | bool, true | 关闭则聊天记录里每条消息显示为转发时的时间 |
| 合并记录的发送方式 | `forward_send_mode` | string, auto | auto=自动（能原生就原生，含可还原卡片时改走重建还原）/ native=优先原生（不因卡片改走重建）/ rebuild=优先重建（逐条重写，卡片尽量还原）；旧开关 `forward_native_relay` / `forward_card_auto_rebuild` 升级时自动折算 |
| 聊天记录卡片预览 | `forward_card_preview` | string, source | source=来源 + 标题（默认，显示卡片原本传递的预览文本，保留「[QQ小程序]」「[分享]」等来源前缀）；title=仅标题（卡片预览行只显示卡片标题）；off=不显示（统一 `[卡片消息]`）；不显示简介 / 上传者 / 跳转链接等其它信息 |
| [增强] 转发聊天记录时获取发送者头像 | `forward_node_avatar` | bool, true | 按发送者昵称从群成员名册反查真实 QQ 号，让 QQ 端显示聊天记录里每条消息的发送者头像；匹配时先做昵称归一化（全半角 / 空格 / Emoji / 大小写），昵称本身是 QQ 号时直接采用，只采用唯一匹配；**仅当整条记录的发送者 QQ 号已被协议端抹平时才改写**（记录自带不同真实 QQ 号则整条跳过，避免把正确值改错）；发送者不在机器人所在的群 / 昵称重名 / 已改名时改不了，这些消息取不到头像；关闭后直接沿用协议端返回的发送者信息，不再拉取群成员列表 |
| 聊天记录最多保留几层 | `forward_total_layers` | int, 3 | 含最外层在内的总层数，默认 3（= 转发这条 + 里面套的两层）。协议端对超过 3 层的处理不同：NapCat 静默丢弃更深记录、SnowLuma 直接报错导致整条失败、LLOneBot 不校验层数，因此 >3 的效果取决于目标协议端；1 = 只保留最外层，内层记录降级为文字占位。内部按「总层数 − 1」传给展开函数 |
| 默认转发的内容类型 | `default_content_types` | list(checkbox) | 键：plain/command/image/face/record/video/file/at/other，默认除 `command`（指令）外全选 |
| [增强] 按昵称反查 @ 对象（默认关闭） | `at_nickname_lookup` | bool, false | 拉取目标群成员列表反查真实成员后精确 @，QQ 系有效 |
| @ 昵称反查的群成员缓存时长（秒） | `at_nickname_lookup_cache_ttl` | int, 300 | 0=每次重新拉取 |
| 额外允许 @ 透传的目标平台 | `at_passthrough_extra_platforms` | list | 默认已含 QQ 系（aiocqhttp/qq_official 等），自建 QQ 适配器在此追加 |
| 平台名称映射 | `platform_names` | list | 每项 `原始平台名=显示名`（如 `aiocqhttp=QQ`），兼容旧版 `platform_name_map` object 格式自动迁移 |

> 分组职责：`queue` 组同时承载**队列与冷却**（两者都是发送节奏控制：队列限速、冷却去重），组名「发送节奏（队列与冷却）」；`enhance` 组收拢次要增强项（媒体先下载 / @ 昵称反查 / @ 透传平台 / 平台名称映射），默认值即可满足多数场景。

**规则模板 `rule`（`rules` 为 template_list，模板键 `__template_key: "rule"`）：**

| 配置项 | key | 类型/默认 | 说明 |
|------|------|------|------|
| 启用此规则 | `enabled` | bool, true | 停用后规则保留但不再转发（`/mf toggle`） |
| 名称（备注） | `remark` | string, "" | 规则展示名称，留空回退为 `source_umo → target_umo` |
| 源 UMO 列表 | `source_umo` | text（每行一条） | 多源：任一命中即触发转发 |
| 目标 UMO 列表 | `target_umo` | text（每行一条） | 多目标：转发到每个会话 |
| 隐藏来源信息头 | `hide_header` | bool, false | |
| 过滤模式 | `filter_mode` | string, inherit | inherit / off / blacklist / whitelist |
| 过滤规则列表 | `filter_patterns` | list | 非空则覆盖全局，留空继承全局；条目支持 `regex:` / 关键词 |
| 用户黑白名单模式 | `sender_filter_mode` | string, inherit | inherit / off / blacklist / whitelist |
| 用户名单 | `sender_filter_list` | text（每行一条） | 非空则覆盖全局名单，留空继承全局；条目同全局用户名单（UID 精确匹配） |
| 转发冷却时间（秒） | `cooldown_seconds` | int, 0 | 0=关闭本规则冷却；不填（删除字段）=继承全局默认 |
| 发送队列间隔（秒） | `queue_interval_seconds` | int, 0 | > 0 且 `queue_enabled` 时进入队列模式；不填=继承全局默认 |
| 发送队列长度（条） | `queue_max_size` | int, 0 | 本规则独立积压上限（一条多目标转发会计入多次）；0 或不填=不限制（仅受全局总上限约束） |
| 发送媒体前先下载到本地 | `download_media_before_send` | string, inherit | inherit / true / false 三态，强制覆盖全局 |
| 转发的内容类型 | `content_types` | list(checkbox) | 非空覆盖全局默认（含 `command`=指令）；全部不勾选=继承全局；勾上 `command` 才转指令消息 |
| [增强] 按昵称反查 @ 对象 | `at_nickname_lookup` | string, inherit | inherit / true / false 三态 |
| 媒体下载是否走代理 | `use_proxy` | bool, false | |
| 媒体下载代理地址 | `proxy_url` | string, "" | 仅 `use_proxy` 开启时生效 |

### 5.2 数据文件（data_dir = `StarTools.get_data_dir("msg_forward_cc")`）

| 文件/目录 | 用途 | 说明 |
|------|------|------|
| `pending.json` | 绑定码暂存 | 原子写入；绑定码一次性（pop 即删） |
| `queue.json` | 发送队列持久化 | 入队消息同步落盘，重启/重载后 `_restore_persisted_queue` 恢复；条目记录 `rule_key`（稳定规则标识）与序列化链 |
| `media/` | 队列媒体缓存 | 重启/重载不丢；按 `queue_media_retention_hours` 定期清理（每小时），重启时全清 |

> 本项目存储层是**单进程无锁简化**（见 2.6）：数据量小、单写者。若未来出现跨任务并发写同一文件，必须加 `asyncio.Lock`，并保持原子写入与 `encoding="utf-8"` + `ensure_ascii=False`。

### 5.3 配置读取模式

- 统一 `self.config.get(key, default)` 读取，防御式转换（`int(...)` 包 `(TypeError, ValueError)`）
- 只读已知字段、丢弃未知字段：`settings = {k: self.config.get(k, v) for k, v in DEFAULT_SETTINGS.items()}`（本项目的配置读取分散在多个专有方法里，规则级字段逐个走下方列出的解析方法，不做整体重写）
- 全局开关类字段也走专有方法：`_card_preview_mode()`（`forward_card_preview`，返回归一化后的模式字符串）、`_forward_avatar_enabled()`（`forward_node_avatar`）、`_forward_total_depth()`（`forward_total_layers`，总层数含最外层，钳制 1~10）、`_forward_max_depth()`（= 总层数 − 1，内部展开函数用的「还能再展开几层」）、`_forward_send_mode()`（`forward_send_mode`，返回 auto / native / rebuild；键缺失时按旧两开关推导）、`_native_forward_enabled()`（是否为 auto/native）、`_forward_card_auto_rebuild()`（是否为 auto/rebuild，即重建时是否尝试还原卡片）、`_queue_localize_mode()`（`queue_localize_media`，返回 auto / always / off，未知值回退 auto；auto 下原生转发条目入队前不本地化）、`_queue_pacing_mode()`（`queue_pacing_mode`，返回 finish / start / per_message，早期别名 legacy / split 会归一化——independent / split 折算成 per_message，未知值回退 start）、`_queue_due_at()`（某队列桶队首条目的可发送时刻：per_message 只取条目自带的 `due_at`（不参与桶级下限），其余只读桶级 `_rule_next_send`，无记录=0=立即可发）与 `_queue_pacing_label()`（状态展示）、`_conf_bool()`（布尔配置解析，兼容字符串 false）；唤醒词走模块级 `_global_wake_prefixes()`（只读 AstrBot 全局 `wake_prefix`）
- 规则级字段解析统一走专有方法：`_cooldown_for(rule)`（未设置=继承全局、显式 0=关闭）、`_queue_interval_for(rule)`、`_rule_queue_max_size(rule)`、`_should_download_media(rule)`、`_should_at_lookup(rule)`、`_at_lookup_ttl()`；内容类型走模块级 `_content_types_for(rule, config)`

---

## 6. 指令注册与命令清单

### 6.1 指令注册模式

顶层命令组用 `@filter.command_group("mf")`，嵌套子组用 `@mf.group("queue")`，命令用 `@mf.command("xxx")` 或 `@queue.command("xxx")`：

```python
@filter.command_group("mf")
def mf(self):
    pass

@mf.group("queue")
def queue(self):
    pass

@filter.permission_type(filter.PermissionType.ADMIN)
@queue.command("status")
async def cmd_queue_status(self, event: AstrMessageEvent):
    yield event.plain_result("...")
```

事件监听用 `@filter.event_message_type(filter.EventMessageType.ALL)`。

### 6.2 命令表（全部命令除 help 外均为 ADMIN 权限）

| 命令 | 权限 | 功能 |
|------|------|------|
| `mf help` | 全部 | 按分组树状显示帮助（绑定/规则/冷却/过滤/内容类型/发送队列） |
| `mf add` | 管理员 | 生成 6 位绑定码存入 pending.json，目标会话用 `bind` 接受 |
| `mf bind <code>` | 管理员 | 弹出绑定码创建规则（当前会话为目标），默认 `hide_header` 取自 `default_hide_header` |
| `mf bindraw [源平台] 源ID [目标平台] 目标ID` | 管理员 | 直接建规则（见 6.3） |
| `mf del <编号>` | 管理员 | 删除规则（1-based 索引，与 `/mf list` 显示一致） |
| `mf list` | 管理员 | 列出当前会话（source_umo 匹配）的规则；标记：🟢/⛔ 启停、🔒/🔓 隐藏、❄冷却、⏳队列间隔、📮队列上限、🔔@反查、📦内容类型 |
| `mf listall` | 管理员 | 列出所有规则（同上标记） |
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
| `mf queue status` | 管理员 | 查看发送队列状态：总开关/消费状态(暂停/运行)/默认间隔/总上限/媒体保留/当前积压 + 各规则队列（间隔/长度上限/当前积压）表格 |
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
| `mf queue clear` | 管理员 | 清空积压队列与媒体缓存 |
| `mf queue pause` / `resume` | 管理员 | 暂停/恢复队列消费 |

**README 命令表格式**：README 的命令表至少包含「指令 / 说明」两列；同一组命令存在权限差异时加「权限」列（取值：全部 / 管理员）。新增或修改命令时，本表、`/mf help` 树与 README 命令表三处同步。

**已移除的命令（不要再实现或引用）**：`mf at` 指令组（`at` / `at on|off` / `at <编号>` / `at cache` / `at test`）、`/mf filter cmd …` 与 `/mf filter prefix …` 子命令已于 2026-11-03 移除——@ 昵称反查（`at_nickname_lookup` 等）只在 WebUI 配置页设置；指令是否转发改由内容类型「指令」控制（见 6.7）；唤醒词只跟随 AstrBot 全局 `wake_prefix`，插件不提供前缀设置。

**`hide` 与 `hidelist` 说明**：`hidelist` / `hidelistall` 命令已在 v0.4.6 移除（来源信息状态由 `/mf list` / `/mf listall` 的 🔒/🔓 标记覆盖），**不要再实现或引用它们**。

### 6.3 bindraw 解析逻辑（`build_umo`）

- 平台简写表：`df=default`、`qq=aiocqhttp`、`wx=weixin_oc`、`tg=telegram`、`dc=discord`
- plat 小写化，以 `s` 结尾 → FriendMessage 并去掉 `s`；`default` 或空 → `default` 平台；`len(plat_key) > 3` 时直接用原字符串作为平台标识（如 `aiocqhttp`、`weixin_oc`）
- ID 末尾 `s` 且平台无 `s` 后缀时也转私聊（如 `/mf bindraw 654321 123456s`）
- 参数省略形式：2 参（源ID 目标ID，平台均 default）、3 参（源ID 目标平台 目标ID 或 源平台 源ID 目标ID）、4 参（完整）

### 6.4 UMO（Unified Message Origin）

格式 `平台名:消息类型:会话ID`，消息类型为 `GroupMessage`（群聊）/ `FriendMessage`（私聊）。规则中 `source_umo` / `target_umo` 为**每行一条的多值文本**（兼容旧 list 格式，见 `_umo_list` / `_migrate_legacy_umo_lists`）。

`_rule_key(rule)`：由规则自身 source_umo/target_umo 内容派生的稳定标识（`src=>dst`），用于队列积压按规则归集统计——规则增删/排序/重启恢复后已入队消息仍能正确归属。

### 6.5 主转发逻辑 `forward_message`（事件监听）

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
3. 队列分支：`queue_interval > 0` 且 `queue_enabled` 时消息不直接发送而是入队 `_enqueue_send`（**先于冷却检查**），由后台 worker 按间隔依次发送；入队前两级上限检查——先全局 `queue_max_size`（总上限），再规则级 `queue_max_size`，任一达到即丢弃并记录 error 日志。入队前的媒体本地化按 `queue_localize_media` 策略（`_queue_localize_mode`）：auto 下命中原生转发的记录跳过本地化（worker 成功时用不到重建链），其余只拷贝可能失效的媒体；always 全部本地化；off 完全不本地化
4. 冷却检查 `_cooldown_for(rule)`：规则显式值优先（0=关闭本规则冷却），未设置时继承 `default_cooldown_seconds`；冷却期间跳过（冷却表纯内存，key = `source_umo|target_umo`）
5. 主链：默认透传 `sanitized_chain`（媒体交给目标端自行下载）；`download_media_before_send` 开启时先 `_prepare_chain_for_forward` 本地化
6. 逐目标：At 策略（反查开启且选中 @ 类型 → `_sanitize_at_chain_for_target` + `_resolve_at_mentions` 精确 @；默认 → `_textify_at_chain` 转文本）；`_degrade_forward_for_target` 在目标平台不支持 `Nodes` 时把合并转发降级为 `[聊天记录]` 文本；`_should_attach_header` 判定后前置来源头（末尾 `\n\n\u200b` 零宽空格避免连续换行问题）
7. `self.context.send_message(target, event.chain_result(new_chain))` 发送，成功后写入冷却时间戳；单目标失败不影响其他目标
8. 失败三级兜底：① 超时类失败（`_is_send_timeout`）先用 `_send_with_timeout_retry` 原链短延迟（3s）重发至多 2 次；② 仍失败 → AstrBot 核心重新本地化所有媒体重试；③ 仍失败且含媒体 → `_prepare_chain_fallback`（远程 URL 本地化，走规则级代理三态）重试；仍失败记录错误

**队列模式下的冷却（有意设计，非 bug）**：队列分支先于冷却检查 `continue`，冷却判断与写入只在即时发送路径执行、后台 worker 不读 `_cooldowns`，因此规则同时配置冷却与队列间隔时冷却**实际失效**，只有队列间隔在限流；`_cooldown_ignored(rule)` 判定（`queue_enabled` 开启且规则队列间隔 > 0），`_format_rules` / `cmd_filter_list` 显示 `❄失效(队列中)` / `❄Ns（队列中失效）` 标记，`forward_message` 按 `_cooldown_warned`（rule_key 去重）只告警一次。

**队列 worker（`_queue_worker` / `_send_queue_item` / `_send_queued_item`）**：按规则（`rule_key`）分桶，worker 只做派发；finish / start 桶内逐条串行（同一时刻最多一个在途发送），per_message 不等上一条、到点就派发（同一个桶可多个在途，`_queue_tasks` 是任务集合），不同规则之间始终并行。计时有三种模式（`queue_pacing_mode`）：finish 按「发送完成 + 间隔」、start（默认）按「开始发送 + 间隔」（`_queue_next_send_at`，发送耗时超过间隔时结束后立即补发）、per_message 按条目自带的 `due_at`（事件到达时刻 + 间隔，`_queue_due_at` + `_PacedQueue.head_due`）派发，**不等上一条是否发完**——队首到点就发，同一个桶允许多条同时在发，因此上一条慢时后面的消息可能先到（后发先到）；`_rule_next_send` 对 per_message 只用于判断「队列是否真正空闲」，队列空闲时的第一条记 `due_at=0`，立即发。发送前若 `has_media` 则实时注册文件服务 URL（`_prepare_chain_for_media_urls`），失败走同样的超时重试与两级媒体降级；`_queue_paused` 时停止消费；发送成功/丢弃后 `_remove_persisted_item` 并从 `_queue_rule_counts` 减计数。队列持久化条目记录 `rule_key`、序列化链、header_text、has_media、代理三态。

**三种节奏的实际发出时刻（间隔 1s、每条发送调用很快时实测；finish / start 桶内串行，per_message 可并发）**：

| 场景 | finish | start | per_message |
|---|---|---|---|
| 队列空闲来一条 | 0s | 0s | 0s |
| 两条紧随到达（0s / 0.05s） | 0s、1.0s | 0s、1.0s | 0s、1.05s |
| 首条本地重建 1.5s（> 1s）、第二条 0.05s 到 | 1.5s、2.5s | 1.5s、1.5s | 第二条 1.05s 先到、首条 1.5s |
| 三条连发（0s / 0.2s / 0.4s） | 0s、1.0s、2.0s | 0s、1.0s、2.0s | 0s、1.2s、1.4s |
| 上一条发出后 0.5s 又来一条 | 0s、1.0s | 0s、1.0s | 0s、1.5s |
| 空闲 3s 后来一条 | 0s、3.0s | 0s、3.0s | 0s、3.0s |
| 首条发送调用本身耗时 1.5s | 0s、2.5s | 0s、1.5s | 0s、1.05s |

finish 与 start 只在「上一条发送任务本身耗时超过间隔」时不同：finish 会把这段耗时额外叠加一个间隔（下一条被推后），start 则在它发完后立即补发；两者桶内逐条串行、顺序有保证。per_message 每条按自己的「到达 + 间隔」到点就发、不等上一条（同一个桶可并发），所以上一条慢时后面的消息可能先到（表里首条重建 1.5s 的行就是后发先到）；队列空闲时的第一条立即发。

### 6.6 过滤系统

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

### 6.7 内容类型筛选与 @ 转发

- 内容类型键：`plain` 文字 / `command` 指令 / `image` 图片 / `face` 表情（仅 QQ 内置表情 Face 组件）/ `record` 语音 / `video` 视频 / `file` 文件 / `at` @提及 / `other` 其他；QQ 收藏的表情/表情包以图片形式到达，归入「图片」
- **「指令」是消息级类型**：以唤醒词开头的整条消息（`_command_name(event)` 命中）归入 `command`，`_filter_chain_by_types(chain, allowed, is_command=True)` 直接按「是否勾选 `command`」整体保留或整体丢弃；`default_content_types` 与规则级 `content_types` 默认都不含它，因此**指令消息默认不转发**，勾上才转
- 合并转发（聊天记录，`Nodes`）归入「其他」类型：勾选「其他」才会转发聊天记录；目标平台不支持合并转发（非 `aiocqhttp` / `satori`）时降级为 `[聊天记录]` 文本
- 纯媒体转发（未选中「文字」）时不附带来源信息头（`_should_attach_header`）
- @ 转发默认策略：At 一律转为文本 `@昵称`（不发送真实 At 组件，彻底规避协议端解析/群成员查询超时）
- @昵称反查（可选增强，默认关闭，**只在 WebUI 配置**：`at_nickname_lookup` / `at_nickname_lookup_cache_ttl` / 规则级 `at_nickname_lookup`）：开启后按目标群成员列表把 `@昵称` 反查为目标群真实 `qq` 再精确 @；反查顺序「qq 精确匹配优先，昵称兜底」；群成员列表按群缓存（默认 300s），昵称重名跳过反查，拉取失败/无 QQ 协议端/目标非 QQ 群时静默降级，不影响转发

---

## 7. 文档维护规范（强制，不可省略）

> 本项目的**硬性要求**：任何改动在合并前，必须同步维护 `README.md` 与 `CHANGELOG.md`。未同步文档 = 任务未完成。这里的「同步」= 追加 / 合并 / 删除条目，按改动性质选择：新增改动追加条目，同一变化合并成一条，发版前被撤销的改动删掉其条目（见 7.1 流程）。

**细则页索引**（v0.2.3 起通用细则拆到 `docs/`，本项目已随模板同步；改对应文档前先读该页）：

| 你要做的事 | 先读 |
|---|---|
| 写 / 改 `CHANGELOG.md`（流程、写作视角、版本号时机、多会话并行） | `docs/changelog.md` |
| CHANGELOG 分组格式、加粗、破坏性标记、老版本折叠 | `docs/changelog-format.md` |
| 提交与发布流程（提交信息、版本号、测试要求） | `docs/commit.md` |
| `_conf_schema.json` 字段格式与 WebUI 呈现 | `docs/config.md` |
| 代码注释、PR 描述 | `docs/notes.md` |
| 写 / 改 `README.md`（写作视角、何时必须更新、双语） | `docs/readme.md` |
| README 头部表头与四大板块结构 | `docs/readme-structure.md` |
| `views/` 目录结构、bridge 通信、脚本加载与兜底 | `docs/views.md` |

> `docs/` 须整个带走：上表任一文件缺失时，对应细则与「多会话并行」等协议即失效（AGENTS 里的摘要只是提醒，不是完整规则）。

### 7.1 CHANGELOG 维护

#### 流程

- 日常改动先记在 `## [Unreleased]` 段（顶部固定）。**发版时**再把内容移动到带版本号的新段。
- **先记后合**：记录阶段同一工作周期内的改动各自独立记入 `[Unreleased]`（同一功能的多处调整也先各记一条，避免遗漏）；提交或发版前的整理阶段统一过一遍，把描述同一件事的多条合并成一条，不相关改动保持独立（判断标准：用户会不会把它当成同一件事）。
- **「上一版」= 上一次发布**：本文件所说的「上一版」指 `CHANGELOG.md` 中最新的 `## vX.Y.Z` 段，即用户当前实际在用的版本；**不是上一个 commit、也不是 HEAD**。条目只需回答「这个版本和上一版比变了什么」，与中间经历过几次提交无关。
- **发版前被撤销的改动不留痕**：某改动只在 `[Unreleased]` 里记过、发版前又被移除时，整理阶段**删掉对应条目**即可，不写「新增后又移除」「已取消」「原计划作废」这类叙述——那是开发过程，不是用户能感知的差异。`### 移除` 只用于删除**上一版已发布**过的功能（该情形属破坏性变更，按 SemVer 升 major/minor）。想在中间过程留痕就写 commit message（如 `revert: 移除 X`）和 PR 描述，CHANGELOG 不是 git log。
- **发版日期**：版本段日期 `(YYYY-MM-DD)` 填**当前日期**（以发版当天的系统时间为准）。
- **老版本折叠**：每次发版把 `[Unreleased]` 落成新版本段后，顺手把超出「最近 3 个」的最早版本段折进 `<details>`（规则与形态见下方「老版本折叠」），这是发版动作的一部分，不是可选项。

#### 格式

统一使用 **分组式**（与远端模板 scaffold 的 `CHANGELOG.md.template` 一致）：按分类用 `###` 子标题分组，条目用「标题 + 冒号 + 说明」，**仅重点条目/重点内容才加粗**：

```markdown
# Changelog

## [Unreleased]

> 一句话总结这个版本（可选）

### 新增
- 功能 A：说明
- **功能 B**：说明

### 修复
- 问题 C：说明

## v0.5.3 (2026-09-22)

> 一句话总结这个版本（可选）

### 新增
- 功能 D：说明
```

分组子标题分类：`新增` / `修复` / `变更` / `移除` / `性能`（只保留本次有内容的分类，无内容的分类不写空标题）

**加粗规则**：条目默认不加粗；写 changelog 时先识别本次改动中的**重点改动**（核心新功能、重要修复、破坏性变更等），只对重点改动用 `**加粗**` 标题强调，其余条目一律不加粗。

**版本总结**：版本标题（`## [Unreleased]` / `## vX.Y.Z (YYYY-MM-DD)`）与分类子标题之间，可加一行 `> 引用` 形式的一句话总结（概括该版本/该批改动的主旨），可选，不强制。

**老版本折叠（按版本段数量，不按日期）**：CHANGELOG 在插件详情页与 GitHub 都是整篇渲染，版本段攒到十几个以后，用户要滚很久才看到「上一版」的差异。因此老版本段默认折叠，阈值按**版本段数量**判定——每次发版只需把「第 4 个」折起来，动作固定，不随发版频率漂移（按日期判定会让长期停更的项目永远全展开、高频发版的项目把刚发的版本也折掉）。

- **保持展开**：`## [Unreleased]` 与**最近 3 个**已发布版本段（`## vX.Y.Z`）——用户最可能回查的差异留在首屏。
- **破坏性变更永不折叠**：含 `### ⚠️ 破坏性变更` 的版本段无论排到第几个都保持展开（折叠会让升级注意事项静默消失）。
- **折叠更早的**：第 4 个及更早的版本段整段包进 `<details>`；已折叠的保持折叠，不必每次重新判断。
- **`<summary>` 自解释**：版本号 + 日期 + 该版本的一句话总结（没有总结就只写版本号与日期），例如 `<summary>v0.2.0 (2026-05-01) — 支持消息转发</summary>`；summary 里不写「点击展开」这类废话。
- **折叠是发版动作**：把 `[Unreleased]` 落成新版本段时顺手折，见上方「流程」；日常提交不动折叠结构。
- **只折叠不删改**：折叠只是收起，不删版本段、不改条目文字；也不要把 `[Unreleased]` 或最近 3 个版本折起来图省事。

形态（`<details>` 紧贴版本段、内部照常分组，`</details>` 后空一行再接下一个版本段）：

```markdown
## v0.4.0 (2026-08-01)
...

## v0.3.0 (2026-07-06)
...

## v0.2.0 (2026-06-01)
...

<details>
<summary>v0.1.0 (2026-05-01) — 首个版本</summary>

### 新增
- 功能 A：说明

</details>
```

> **折叠在 WebUI 会降级**：与 README 配置表的折叠同一套渲染（见 7.2.3），AstrBot 插件详情页内嵌渲染会过滤 `details` / `summary`，折叠块在那里变成普通文字、版本段照常显示——所以折叠只是缩短首屏，不能当成隐藏信息的手段。

#### 写作视角（面向用户）

CHANGELOG 的读者是**插件使用者**（服务器管理员、群成员），不是开发者。条目只写「用户能感知到的变化」，不写内部实现：

- **写用户视角的结果**：用户能做什么、会看到什么、行为/默认值/配置有什么不同。
- **禁止内部实现细节**：类名/函数名、方法拆分、数据结构、算法、缓存与并发策略、日志埋点、依赖升级、重构过程，一律不写。
- **禁止出现代码标识符与文件路径**；用户直接接触的**命令名**、**配置项 key** 除外。
- **无用户感知的改动不记入 CHANGELOG**：纯内部重构、格式化、注释与测试调整等，写了用户也读不懂、也用不上。
- **只写相对上一版的变化**：每条回答「这个版本和用户手上的版本比，变了什么」，只讲差异；不复述仍然有效的旧功能，不写「继续优化」「体验更好」这类没有信息量的空话。
- **同一个变化合并成一条**：同一功能的多处调整、跨多个提交的同一件事，在提交或发版前的整理阶段合并为一条；同一内容不要在不同分类或不同版本段里重复出现。
- **一句话说清改了什么**：按「做了什么 + 用户得到什么」写，不加背景、动机与实现过程；用户扫一眼就能对上自己关心的功能。
- 判断标准：使用者读完一条，能决定「要不要升级、升级后有什么不同」。

正反例：

```markdown
### 修复
- ✅ 协议端调用超时自动重试：发送超时后短延迟重发原消息，不再直接重下载媒体、加重协议端负担
- ❌ 新增 `_send_with_timeout_retry` 并在发送路径接入 `_is_send_timeout` 判定
```

> ⚠️ 现状说明：本项目 `CHANGELOG.md` 存量条目为早期扁平式（`- 新增：xxx` 前缀风格），属于历史记录；**新增条目一律按分组式书写**。若整体迁移历史格式，需逐条保留他人记录、另行确认，严禁整文件覆盖。

#### 版本号（准备发布时才确认）

- **日常开发不碰版本号**：只往 `[Unreleased]` 追加条目，`metadata.yaml` 的 `version` 保持原值；每个功能、每个修复各自是一次独立提交，提交里不带版本号变更。
- **准备发布时才确认并递增一次**：一次发版汇总多个独立的功能 / 修复提交，在把 `[Unreleased]` 内容移入 `## vX.Y.Z (YYYY-MM-DD)` 的同一次操作里确认版本号（SemVer 见 8.2）、写进唯一版本源，同步辅助位置并打 `git tag vX.Y.Z`。**不能每改一点就递增**——否则版本号会随提交次数突进，与实际发布节奏脱节。
- **唯一版本源**：`metadata.yaml` 的 `version` 字段（`vX.Y.Z` 格式，AstrBot 读取的插件版本）。

| 版本源文件 | 位置 |
|------|------|
| `metadata.yaml` | `version` 字段（`vX.Y.Z` 格式） |

下列位置属于**辅助信息，不是版本源**，不决定版本号：`main.py` 中 `@register` 传入的版本号、`README.md` / `README_en.md` 的版本徽章与正文版本字样、`.astrbot-plugin/i18n` 中的版本文案。**日常提交不动它们；准备发布时必须逐个同步到同一个新版本号**，不得残留旧版本号或自相矛盾的版本字样。也不要新增此类重复版本号——需要展示版本时从 `metadata.yaml` 读取，不手写。

#### 多会话并行开发（并行修改协议，适用于所有共享文件）

**触发条件**：只有出现下列情况才启用本节，否则按普通流程走，**不增加任何额外动作**——① 仓库里存在他人未提交或进行中的改动；② 用户明确要求并行工作；③ 任务板上存在他人 `in_progress` 任务，或与本会话写域重叠。

1. **先划写域**：动手前列出本会话要改的文件，与并行方比对；有重叠就**停下来问用户**，不自行决定谁先写。
2. **按冲突面选手段**：不同文件 → 直接并行；同模块下不同文件 → 各自分支、收口时合并；同一文件的同一区块 / 版本号 / schema 变更 → 指定**唯一写者**，其余排队等。
3. **共享单文件先认领**：改动前在任务板置 `in_progress`，或落 `.locks/<文件名>.lock` 写明会话与时间，写完即释放；未认领就改共享文件 = 违规。`.locks/` 只存本地、**不提交**，发版前清理。
4. **记录类文件只追加**：CHANGELOG / TODO / 注册表 / 路由表这类文件只做定位式追加，**禁止整文件重写**（整文件写回会连带盖掉他人条目）。
5. **收口单一 owner**：合并由一个会话执行，其他人只产出分支或 patch，不各自往主干合。
6. **提交前自查**：`git status --short` 确认只碰本会话写域内的文件；看到别人的改动就停下来问，不顺手清理。

**CHANGELOG 专项**（条目写法见上方「流程」与「写作视角」）：更新 `CHANGELOG.md` 前必须先读取当前文件内容，识别并保留其他会话已写入的既有条目（含 `[Unreleased]` 下未提交的内容），只追加自己的条目，**严禁整文件覆盖或删除他人记录**。边界：本条保护的是**仍然有效**的记录；条目已被撤销、或已在本次发版中并入版本段，可以删除或移动，但删除前须能说清「谁被撤销 / 归并到哪」，不得顺手清理看不惯的内容。

### 7.2 README 维护

#### 7.2.1 写作视角（面向用户）

README 的读者是**插件使用者**（服务器管理员、群成员），不是开发者。只写用户能直接用到的东西：

- **该写的**：能做什么（能力清单）、怎么装（默认一句话：插件市场 / WebUI 安装页安装）、怎么配（配置表）、怎么用（指令表与示例）、确有需要提前告知的限制（版本、协议端只在有明确限制时才写，见 7.2.3）。
- **不该写的**：实现原理与设计理念、架构分层与模块划分、算法与数据结构、内部调用流程、类名/函数名/文件路径、性能优化手段、依赖内部实现。
- **代码只贴用户要用的最小片段**：安装命令、配置项、指令示例；不贴内部实现代码。
- **技术细节翻译成用户语言**：不写「用 `asyncio.Queue` 做 FIFO 消费」，写「发送队列按设定间隔逐条发送，可暂停 / 恢复」。
- 判断标准：使用者只读 README，就能独立完成安装 → 配置 → 使用 → 排障。
- **常见问题按需写**：只有用户真的踩到、并且会反复问的排障问题才补「常见问题」小节，一条给一个结论；没有这类问题就不建该小节，也不为凑结构造条目。

正反例：

```markdown
- ✅ 支持转发语音、视频、文件，并可勾选需要转发的内容类型
- ❌ 媒体组件经 `_rebuild_media_component` 重建为 dataclass 节点后由队列 worker 发送
```

#### 7.2.2 头部表头格式

每个插件维护 **两个** README（中文 `README.md` + 英文 `README_en.md`），**中文版为权威版本（源）**，任何修改先落中文版、再同步到英文版（方向规则见 7.2.5）。表头格式如下（**元素间不留空行**）：

**中文版（`README.md`）：**

```html
<div align="center">
<img src="logo.png" alt="跨平台消息转发" width="160" />
<h1>跨平台消息转发</h1>
<p><strong>在不同聊天平台及群聊之间自动转发与同步消息</strong></p>
<!-- sub 行只挑插件真正的重点功能（数量不限，可为 metadata tags 的变体），全量标签留在 metadata.yaml 的 tags -->
<p><sub>消息转发 &nbsp;&nbsp; 跨平台 &nbsp;&nbsp; 群聊桥接 &nbsp;&nbsp; 聊天 &nbsp;&nbsp; 消息 &nbsp;&nbsp; 同步 &nbsp;&nbsp; 转发 &nbsp;&nbsp; 过滤 &nbsp;&nbsp; 工具</sub></p>
<p><strong>中文</strong> &nbsp;/&nbsp; <a href="README_en.md">English</a></p>
</div>
```

**英文版（`README_en.md`）：**

```html
<div align="center">
<img src="logo.png" alt="Msg Forward Cc" width="160" />
<h1>Msg Forward Cc</h1>
<p><strong>Plugin description</strong></p>
<!-- list only the plugin's headline features here (no fixed count; wording may be a variant of the metadata tags); the full tag list lives in metadata.yaml -->
<p><sub>tag1 &nbsp;&nbsp; tag2 &nbsp;&nbsp; tag3</sub></p>
<p><a href="README.md">中文</a> &nbsp;/&nbsp; <strong>English</strong></p>
</div>
```

命名规则：
- **Logo**：头部第一行固定放插件图标 `<img src="logo.png" alt="插件名" width="160" />`——`logo.png` 与本 README 同目录、用相对路径引用（不写 GitHub raw 绝对链接、不复用 `metadata.yaml` 的远程图标地址）；`alt` 必填（中文版写 `display_name`，英文版写英文插件名），宽度固定 `160`，不加圆角 / 阴影等额外样式；中英两版都要有（本项目当前只有中文版，建立 `README_en.md` 时同步补）
- **中文版 h1**：取 `metadata.yaml` 的 `display_name`（当前为「跨平台消息转发」）
- **英文版 h1**：取插件名 `astrbot_plugin_xxx` 中 `xxx` 部分，拆分单词后每个首字母大写（`astrbot_plugin_msg_forward_cc` → `Msg Forward Cc`；若觉得不自然，建立英文版时可改用 `Message Forward`，并在 `README_en.md` 内保持一致）
- **desc**：中文版用 `metadata.yaml` 的 `desc`；英文版做地道翻译
- **tags**：`metadata.yaml` 的 `tags` 是**全量关键词清单**（供市场分类与搜索），**不因为 README 头部放不下就删减**；并且**每个标签只放一个概念**——复合词要拆开（「消息转发」→「消息」「转发」，「状态检测」→「状态」「检测」），不写「A+B」式复合词、不写整句，这样一个词条能被独立检索命中。README 头部的 `<sub>` 行只挑**插件真正的重点功能**当标签，**数量不硬性限定**（重点少就两三个，重点多可多列），按重要性排序，用 `&nbsp;&nbsp;` 分隔；README 的标签**可以写成 `tags` 的变体**（措辞更短、更面向用户，允许复合短语，如「消息转发」对应 `tags` 里的「消息」「转发」），不必逐字照抄，但必须是插件真实具备、用户能感知的能力，**不虚构、不夸大**。中文版用中文标签，英文版用英文标签

> 现状：本项目**当前只有中文版 `README.md`**，头部已是上面的居中式表头（已含 `logo.png`，无语言切换链接，因为 `README_en.md` 尚未建立）；建立英文版时按本节与 7.2.5 执行，并补上双向语言切换链接。

#### 7.2.3 README 四大结构

正文按 4 大板块组织（本项目 README 已拆为「一、功能介绍 / 二、指令 / 三、配置 / 四、其它」，平台兼容性测试独立成文并在「其它」给出指向），新增内容按所属板块归位：

| 板块 | 内容 |
|------|------|
| 一、功能/介绍 | 功能介绍、特性列表、用户使用场景 |
| 二、指令 | 命令表格（命令、权限、说明）、使用示例 |
| 三、配置 | 配置项表格（配置项、类型、默认值、说明）、`_conf_schema.json` 说明；配置项多时按类别分小节、长尾表折叠（见下方「配置板块怎么写」） |
| 四、其它 | 依赖要求、常见问题、平台兼容性、鸣谢等；确有限制需要提前告知时（某功能要求更高版本、只支持某几个协议端）才补「前提」 |

注意点：
- 板块 4 是兜底区域，不强制子标题顺序。**默认不写分步「安装 / 快速开始」**：插件从插件市场或 WebUI 安装页装完即用，依赖由 AstrBot 自动安装，AstrBot 版本由 `metadata.yaml` 的 `astrbot_version` 在安装 / 加载时拦截。确实需要手动安装时才补步骤（例如插件未上架插件市场）。
- **版本与协议端都不是必写项**：能由 `metadata.yaml` 的 `astrbot_version` 表达的最低版本要求，不在 README 重复；只有 metadata 表达不了的**明确限制**才写，一两句说完；没有这类限制就不建「前提」小节。
- **板块一 / 板块四只写用户视角**：写「运行环境与依赖要求」而非框架选型理由、架构分层、模块职责；实现原理一律不进 README（写作视角见 7.2.1）。
- **「常见问题」是可选子标题**：只有真的出现用户会踩的排障问题才补，默认不建空标题（见 7.2.1）。
- **纯参考内容单独成文**：平台兼容性测试这类又长又只查不读的内容放 `docs/` 下的独立文件（当前为 `docs/platform-compatibility.md`），README 只保留一句说明 + 相对链接，不把长表格塞回正文。
- ⚠️ **本项目例外（许可证）**：上游要求 README 不写许可证章节；本项目因 AGPL-3.0 派生关系**保留**许可证说明（不删、也不扩张），其余板块按上述规则执行。
- 安装只写一句话（插件市场 / 安装页安装）；「快速上手」小节写的是**建规则的使用步骤**（`/mf add` + `/mf bind` 或 `/mf bindraw`），不是部署步骤，两者不要混。
- 更新后通读一遍 README，确保与新行为一致（默认值、超时说明、数据目录等）。

**配置板块怎么写（板块三）**：

- **配置表是备查资料，不是配置入口**：用户在 WebUI 插件详情页的设置里直接改配置、改完即时生效，很少专门翻 README 找配置项——所以阈值放低（能折叠就折叠），说明列写短，只讲「这一项控制什么」。
- 配置少就不分类：**≤ 4 项**直接一张表，不为了对称硬拆小节。
- 更多就按类别分组：每类一个 `###` 子标题 + 该类一张表，顺序按用户上手顺序（基础 / 常用在前，进阶 / 排障在后）；分类要与 `_conf_schema.json` 的真实结构对得上（顶层 key 与 `object` 分组），不要写出 WebUI 里根本不存在的分组。
- **单类 ≥ 4 项就折叠**（不必等到单类 > 10 行），或属于纯参考内容（逐字段明细、平台对照表、模板变量）时，把该类整表包进 `<details>` 折叠，`<summary>` 自解释（类别名 + 项数）。

```markdown
<details>
<summary>高级设置（12 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 并发上限（`max_concurrency`） | int | 3 | 同时处理的任务数量上限，超出后排队 |

</details>
```

- **关键配置不进折叠**：首次使用必须填的（必填地址、功能总开关）留在外面；折叠只装「不读也能用」的参考内容。
- **折叠在 WebUI 会降级**：AstrBot 插件详情页内嵌的 README 会过滤 `details` / `summary` 标签，折叠块在那里变成普通文字、表格照常显示——因此折叠内容必须自洽可读，不能靠折叠藏必要信息。
- **单个配置项的深度说明可再折叠一层**：某个配置项需要较长原理 / 限制说明（如「聊天记录最多保留几层」的 3 层上限依据）时，在该分组 `<details>` 内部再嵌一层 `<details><summary>…（技术细节）</summary>`，紧跟在它那一行表格之后；`</details>` 必须成对闭合、内层完全落在外层块内。这类内嵌说明同样受 WebUI 降级影响（在那里会展开成普通段落），所以正文必须能独立读懂。
- 表格列固定「配置项 / 类型 / 默认值 / 说明」；配置项写「中文名（`key`）」（见 5.1），类型全篇统一（写 schema 的 `type`，或写 WebUI 里的中文类型），不要一张表里混用两种写法。
- 现状：README 配置表已按「基础设置 / 过滤与指令 / 冷却与队列 / 内容与媒体 / 高级 @」五类分组（覆盖 `_conf_schema.json` 全部 21 项），`rules` 字段表（17 项）用 `<details>` 折叠；新增配置项时归入对应分组，不要重新堆回一张长表。

#### 7.2.4 何时必须更新 README

| 改动类型 | 必须更新的板块 |
|----------|--------------|
| 功能新增/删除 | 一、功能/介绍 |
| 使用方式/命令变化 | 二、指令 |
| 配置项变化 | 三、配置（定位到对应类别小节，必要时拆分类或调整折叠） |
| 依赖/版本要求变化 | 四、其它（确有限制需要提前告知时才补「前提」），能明确最低版本时同步改 `metadata.yaml` 的 `astrbot_version` |
| 已知问题/行为变化（用户会踩到时） | 四、其它（常见问题部分，按需新增） |

**何时不需要更新 README**：纯内部重构（行为完全不变）、样式调整、bug 修复（除非修复改变了用户可见行为）。

#### 7.2.5 双语文档同步

- 中文版用 `README.md`，英文版用 `README_en.md`。
- **中文为主（单向同步）**：中文版是**权威版本（源）**，英文版跟随中文版。所有改动**先落中文版，再从中文同步到英文版**；**禁止反向**——不得先改英文版再回填中文，不得用英文版覆盖中文版。
- 章节结构必须保持一致，新增章节两个文件都要加。
- 中文版使用自然中文，英文版使用地道英文，**禁止**逐字机翻、禁止留下半翻译的句子。
- 头部的语言切换链接互相指向对方文件。
- 修改时逐条 diff，确保无内容遗漏或错位。

> 现状：本项目当前只有中文版 `README.md`，`README_en.md` 待建立（建立后按上述规则单向同步）。

#### 7.2.6 格式与多会话约束

- 配置项在 README/CHANGELOG 中引用时统一写成「中文名（`key`）」形式：中文名取 `_conf_schema.json` 的 `description`（`hint` 只作问号提示），`key` 用反引号包裹（规则见 5.1）
- **禁止无意义的换行**：HTML 头部区块内元素间不留空行；正文一段文字保持一行；空行只用于分隔标题、表格、列表、代码块等结构性区块
- **多会话并行修改**：`README.md` / `README_en.md` 属共享单文件，按 7.1「多会话并行开发（并行修改协议）」执行——先认领，动手前读当前内容，只做定位式修改，不整文件覆盖

### 7.3 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置冷却时间为 30 秒`（代码已写 `cooldown = 30`）
  - 好：`# 队列模式下冷却检查会被跳过，这里只告警一次，避免每条消息刷屏`
- **禁止残留中间状态**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- 方法级 docstring 用中文说明用途/参数/返回（`_` 开头私有方法用途足够明显可省略）
- 代码分区用 `# ---- 分区名 ----` 分隔条

### 7.4 PR 描述规范

- **PR 描述只写最终行为**：描述最终完成了什么，而不是过程中尝试了什么
- 禁止提及：尝试过的方案、被否定的设计、从未合入的中间状态
- 只写 diff 里看不出来的取舍理由（如「选用方案 A 因为性能比 B 高 20%」）

---

## 8. 提交与发布流程

### 8.1 提交信息标准（Conventional Commits）

格式是 `<type>(<scope>): <subject>` + 可选正文 + 可选 footer。**格式只规定「长什么样」，本节规定「写什么」**——每个字段都有内容标准，不靠临场发挥。

#### type：按「使用者得到什么」选，不按改了哪些文件

| type | 用在哪 | 不要用在哪 |
|---|---|---|
| `feat` | 新增用户可感知的能力、配置项、指令、视图 | 纯内部重构、补测试 |
| `fix` | 修正用户可感知的错误行为 | 代码风格、文档笔误 |
| `docs` | README / CHANGELOG / AGENTS / 注释等纯文档 | 顺带改了运行行为 |
| `refactor` | 不改外部行为的结构调整 | 顺手加了新能力（用 `feat`） |
| `perf` | 可测量的性能改善 | 只是「感觉更快」的微调 |
| `test` | 只增删改测试 | 为通过测试而改产品代码 |
| `build` | 依赖、打包、构建脚本 | 运行时逻辑 |
| `ci` | CI 配置与流水线 | 本地一次性脚本 |
| `chore` | 版本号、脚手架、杂务 | 上表任一能装下的改动 |
| `style` | 仅格式（空格、引号、排序） | 有语义变化的改写 |
| `revert` | 回滚既有提交，正文写被回滚的 hash | 用新方案替代旧方案（用 `refactor`/`feat`） |

#### scope：一个词，取模块名

- 小写单词，取受影响模块或目录名：`config`、`views`、`i18n`、`log`、`docs`、`deps`。
- 全项目同性质、无明确模块的改动**省略 scope**，不要硬凑。
- 禁止 `misc`、`update`、`all`、`various`、`fix` 这类无信息量的 scope，也不要把文件名当 scope（写 `views` 而不是 `app.js`）。

#### subject：一句话说清做了什么

- 中文动宾短句，开头用 `新增` / `修复` / `调整` / `移除` / `重命名` 等动词；不加句号、不加 `[标签]`、不写版本号与日期。
- 只写**做了什么**；为什么这么改（确有取舍要交代时）放进可选正文，不塞进 subject。
- 整行宽度 ≤ **72 字符**（ASCII 记 1、中文记 2），subject 本身 ≤ **28 个汉字**；超了先删修饰词，仍超就把细节移进正文。
- 一条只讲**一件事**：出现「、」「并」「同时」「以及」连接两个互不依赖的改动，就拆成两个提交。
- 禁用空话：`优化`、`完善`、`调整一下`、`更新代码`、`修复若干问题`、`杂项`、`提交`、`更新文档`。

#### 正文与 footer：可选，只写 diff 看不出来的

- **正文不是必填项**：没有值得交代的内容就不写正文，`subject` 一行就是完整提交信息，不要为凑格式硬写。
- 需要写的情形：① 有取舍或副作用必须交代；② 用户需要动手迁移/重配；③ 破坏性变更。除此之外不必写。
- 要写就空行后每行以 `- ` 开头，一句一条，**最多 5 条**，只讲与本次改动直接相关的事，不复述改了什么（diff 已经说明）。
- **禁止写与本次改动无关的内容**：验证/自测过程、影响面盘点（影响谁、波及哪些模块）、版本号递增流水、后续计划与 TODO、过程叙述（「先试了 A 又改成 B」「调试半天」）、情绪。
- footer 按需：`BREAKING CHANGE: <不兼容点与迁移方式>`、`Refs: #123`、`Co-authored-by: ...`。issue / PR 编号只进 footer，不进 subject。
- 破坏性变更同时支持 `type!:` 写法；`!` 与 footer 二选一即可，不要两处都写。

#### 粒度：一个提交一件事

- 一个提交 = 一个能单独描述、单独回滚、单独 review 的完整变更；不提交半成品与多轮迭代的中间态。
- 文档与对应代码**同一提交**（不单独拆「补文档」提交）。
- **禁止**把未完成的功能、被废弃的方案写进提交信息；版本号不随提交（见 8.2）。
- 推荐顺序：完成功能代码 → 跑通验证 → 更新 CHANGELOG 与 README → 提交。

#### 正反例

```
✅ feat(config): 新增超时配置项
✅ fix(views): 修复 bridge 未就绪时的白屏
✅ refactor(log): 统一日志前缀写法
❌ feat: 新增超时配置项并重构配置加载逻辑，顺便修了日志格式   # 三件事挤一条，且超长
❌ update: 一些优化                                          # 无 type 信息 + 空话
❌ fix: 修复 #42 的问题                                      # 编号进 footer，subject 要写现象
```

自查：`git log --oneline -10` 读一遍，不看你写的 diff 也能知道每个提交做了什么，且相邻提交没有重复描述同一件事。

#### 提交前展示与授权

- **提交前必须先向用户展示，等用户确认后再执行 commit**，展示内容缺一不可：
  - 待提交文件清单
  - 改动概要（如 `git diff --stat`）
  - **提交标题，尽量给 2–3 个候选**（同一改动的不同侧重点：做了什么 / 为什么改 / 是否带 scope），逐条注明侧重供用户挑选并标出推荐项；确实只有一种合理写法时才只给一个
  - 用户选定标题（或自拟）后才 commit；涉及推送时另附提交 hash、提交信息、目标分支与改动概要
- 只有用户明确要求时才 commit / push
- **授权一次性，不延续**（「上一轮说过推送」≠ 本轮可以提交）：
  - 用户的确认**只对当次动作生效**；下一次改动必须重新展示改动内容与提交标题，重新确认
  - 展示后改动内容又变了（用户提了新要求、你又改了文件，哪怕只改一行），**原确认立即失效**，必须重新展示并再次确认
  - 下列情形**都不算授权**：上一轮 / 上一个任务 / 上一个会话说过「提交」「推送」；会话恢复（resume / fork）后继承的历史授权；用户对功能或代码表示满意；用户正在讨论其它需求；用户未回复
  - 授权范围逐项独立：确认 commit ≠ 授权 push；确认推送某分支 ≠ 授权后续继续提交或推送；确认一个提交 ≠ 授权 `--amend` 或追加提交
  - 执行前自检：能指出用户**本轮**对**本次改动**的明确同意原话；指不出来就先问，不要执行

### 8.2 版本号规范

- 采用 **SemVer**：新功能 → `minor` 递增；bug 修复 / 小改进 → `patch` 递增
- **只在准备发布时递增**（规则见 7.1）：单个功能 / 修复提交不碰版本号；一次发版汇总多个独立提交、合并到指定版本时才确认版本号，改 `metadata.yaml` 的 `version`，并把 `@register`、README 徽章、i18n 等辅助位置同步到同一版本号——逐次递增会让版本号突进
- 发版一致性：`metadata.yaml` version = CHANGELOG 新版本段号 = `git tag vX.Y.Z`，tag 推送同样需用户确认

### 8.3 测试与验证

- 项目无强制测试框架，**改动后自检语法与逻辑即可**：`python -c "import main"` 无语法错误；若项目已补充单测，改动后需保证测试通过
- 本机没有 AstrBot 运行时依赖时，可在系统临时目录搭一个最小 `astrbot` 桩模块（不进仓库、不提交）跑逻辑单测
- 格式检查：`python -m ruff format .`（如果项目历史有 ruff 提交）
- 修改后对照 `/mf help` 的树状帮助确认命令出入（命令表有新增/删除时同步更新本文件 6.2 节）

---

## 9. 最终检查清单（每次任务完成前）

- [ ] 架构：所选风格（单文件 / 分层多文件）与既有代码一致；本项目为单文件，新工具函数放在模块级分区
- [ ] 注释：只写 non-obvious reason，无残留中间状态、无被注释掉的旧代码
- [ ] 类型：新增/修改函数完整类型注解，禁止 `Any` 与 `# type: ignore`
- [ ] 日志：来源只有 `astrbot.api` 的 logger（无 `import logging` / `logging.getLogger` / 第三方日志库），`logger.info/error/warning` + ❌/⚠️ emoji，新增 / 修改的日志带 `[astrbot_plugin_msg_forward_cc]` 前缀；异常分类记录；无空 catch
- [ ] CHANGELOG 折叠：`[Unreleased]` 与最近 3 个版本段保持展开，第 4 个及更早的已用 `<details><summary>版本号 (日期) — 一句话总结</summary>` 折起（发版时顺手折，日常提交不动折叠结构；折叠不删条目、不改文字）
- [ ] CHANGELOG：`[Unreleased]` 已同步（新增则追加、同一变化则合并、发版前被撤销则删除对应条目，不残留相对上一版不成立的内容），分组式条目，**只写相对上一版（上一次发布）的变化**、同一变化已合并为一条（无重复条目），条目面向用户（无内部实现细节、无复杂形容），保留了他人的既有记录（含扁平式历史条目）
- [ ] README：涉及用户可见变更时已同步更新（4 大板块），且面向用户书写（无实现原理与内部细节）
- [ ] README 配置板块：> 4 项时已按类别分组，单类 ≥ 4 项已用 `<details>` 折叠且 summary 自解释，首次必填的关键配置没被藏进折叠（配置表是备查资料，宁折叠勿铺长）
- [ ] README 头部：首行是 `<img src="logo.png" alt="插件名" width="160" />`（当前只有中文版，建立英文版时照此补），`alt` 已填，头部元素间无空行
- [ ] 标签：`metadata.yaml` 的 `tags` 是全量关键词且**一个标签一个概念**（复合词已拆开，未因 README 只显示重点而删减）；README 头部只列插件真正的重点功能（数量不限，可为 `tags` 的变体，但不虚构能力）
- [ ] README 安装：未新增分步「快速开始 / 安装」；版本与协议端仅在确有明确限制时才写，最低版本能明确时写进 `metadata.yaml` 的 `astrbot_version`
- [ ] 许可证：本项目按 AGPL 派生关系保留 `LICENSE` 与 README 许可证说明（上游「许可证按需、README 不写许可证」不适用），且不新增其它许可证声明
- [ ] 视图（改动或新增 `views/` 时，本项目当前无视图）：通信只走 bridge、脚本是外部 `type="module"`、拿 bridge 有兜底、未用 `localStorage` 与 `target="_blank"`、上传自限大小、标题已进 i18n 的 `views.<name>`
- [ ] 版本号：日常任务不递增版本号；仅发版任务改 `metadata.yaml` 的 `version`（与 CHANGELOG 新版本段、`git tag` 一致）
- [ ] 配置：新增配置项已按扁平 `{key: {...}}` 格式写进 `_conf_schema.json`（含 `description` / `default` / `options` + `labels`），代码中同步读写并调用 `save_config()`，README 配置表已同步
- [ ] 命令：新增/修改命令已同步本次 `mf help` 树与本文件 6.2 命令表
- [ ] 本地测试：`python -c "import main"` 无语法错误（或 ruff 格式通过）
- [ ] 提交信息：Conventional Commits 格式 + 8.1 内容标准——type 按「使用者得到什么」选（不是按改了哪些文件）、scope 是一个模块词或无、subject ≤ 28 汉字且只讲一件事、正文只在确有 diff 看不出来的内容时才写（无则留空）且不含无关内容、footer 按需已补、空话与过程描述已删
- [ ] 提交粒度：一个提交只做一件事，文档与代码同提交，无半成品 / 中间态 / 被废弃方案
- [ ] 提交前展示：已给出待提交文件清单、`git diff --stat`、2–3 个候选提交标题（逐条注明侧重并标出推荐项），并取得用户对本次改动的明确确认（一次性授权，未沿用上一轮）
- [ ] 提交/推送：已取得用户对本次改动的明确确认（一次性授权，未沿用上一轮）

### 按需检查（只在改动涉及该区域时才看）

- [ ] 改了 `views/`：通信只走 bridge、脚本外部 `type="module"`、bridge 有兜底、不用 `localStorage` / `target="_blank"`、上传自限大小、视图标题进 i18n（细则见 `docs/views.md`）
- [ ] 发版：只改 `metadata.yaml` 的 `version`（与 CHANGELOG 版本段、`git tag` 一致），并同步 `@register`（本项目无）、README 徽章、i18n
- [ ] 新建项目：未自行创建 `LICENSE`、README 无许可证章节（本项目按 AGPL 派生关系属既定偏差，见 2.1，不按这条改）
- [ ] 改了 `metadata.yaml`：`tags` 全量且一标签一概念；README 头部只列重点
- [ ] 改了 README：头部首行 `<img src="logo.png" alt="插件名" width="160" />`（中英两版都有、`alt` 已填）；配置 > 4 项时按类别分组、单类 ≥ 4 项折叠；未写分步安装
- [ ] 改了 CHANGELOG 折叠：`[Unreleased]` 与最近 3 段展开，第 4 段起各自 `<details>`；含 `⚠️ 破坏性变更` 的版本段永不折叠（细则见 `docs/changelog-format.md`）
- [ ] 首次进入项目：§1 的项目特定内容已回填，无残留占位

---

## 附录：已知设计细节与注意点

- 绑定流程：`add` 生成码 → 目标会话 `bind`，绑定码一次性（pop 即删），未绑定的码存在 pending.json
- `bind`/`bindraw` 创建的规则自动带 `__template_key: "rule"`（WebUI 正确渲染模板列表）与 `remark` 编号（`规则 #N`）
- 冷却表是纯内存的，重启后冷却状态丢失（不持久化）
- 同一来源会话的转发按到达顺序串行（`_forward_order_locks`，见 6.5）：AstrBot 每条消息事件一个 task，聊天记录展开 / 媒体本地化较慢，不串行化时后到的消息会先入队、先发送。三种模式入队顺序一致；`finish` / `start` 桶内逐条串行、顺序有保证，`per_message` 到点就发、不等上一条（同一桶可并发，上一条慢时可能后发先到），队列真正空闲时第一条立即发。不同来源仍并发处理；存储层注释「无锁简化」（单写者）
- 媒体转发默认不下载（`download_media_before_send=false`），跨设备转发提示找不到文件时才开启；NapCat 等容器场景读不到源端本地路径时依赖 File URL + 文件服务
- 队列模式下媒体默认按需本地化（`_prepare_chain_for_queue` + `queue_localize_media`，不受 `download_media_before_send` 影响）：auto（默认）下原生转发的记录入队前不下载，其余媒体只拷贝可能失效的本地临时路径 / 远程 URL，已在插件缓存或自带 base64 的跳过；设为 always 恢复「全部本地化」，设为 off 则完全不本地化（最快，但队列延迟后源端临时文件被清理 / URL 过期会导致发送失败，失败后仍走重下与占位兜底）。发送前用文件服务实时注册 URL（NapCat 跨容器 + 短效 token 双重问题）
- 队列持久化恢复（`_restore_persisted_queue`）在 `initialize()` 中执行，恢复后按 `rule_key` 重算规则级积压计数，上限判断保持有效；无法还原的空条目（旧版未序列化合并转发）从 `queue.json` 清除，避免永久残留
- 合并转发（聊天记录）：`Forward` 组件只携带源会话的 resId，直接透传会在目标端生成打不开的卡片（并露出 `#000000`、`34` 等模板字段），因此必须要么让协议端原生转发、要么拉取内容重建 `Nodes` 再发送；只有 `aiocqhttp` / `satori` 目标能发送 `Nodes`，其他平台降级为文本
- 合并转发的发送方式（`forward_send_mode`）：auto（默认）/ native / rebuild；auto 与 native 都允许原生快路径，rebuild 强制逐条重建。升级时由 `_migrate_forward_mode()` 把旧的 `forward_native_relay` / `forward_card_auto_rebuild` 折算过来（原生关 → rebuild；原生开 + 卡片重建关 → native；都开 → auto）。原生快路径：整条消息恰好只有一个 `Forward`、规则勾选了「其他」类型（聊天记录归入该类型）、目标 UMO 的平台 ID 与 `event.get_platform_id()` 相同（同一协议端实例）、双方都是 `aiocqhttp`、能取到 `message_obj.message_id`、目标会话 ID 是数字时，直接调 `forward_group_single_msg`（群）或 `forward_friend_single_msg`（私聊）让协议端搬运源消息，完全跳过拉取与重建——记录内容、发送者身份、嵌套层数与内嵌卡片都原样保留。任一前提不满足或 action 抛错就静默回退到重建链路，所以它只是快路径，不是唯一路径。判断「单条记录」用的是**原始**消息链（`sanitized_chain`）而不是内容类型筛选后的链：原生转发搬的是整条源消息，混排了文字 / 图片时即使筛选后只剩一条 `Forward` 也不能走这条路；「其他」类型同理必须显式检查，否则会绕过重建链路的类型筛选。**原生模式下，记录里含「聊天记录」卡片时是否让路，由「能不能还原」决定**（`_forward_card_auto_rebuild()`，即 auto/rebuild 为 true）：`_record_card_state` 先用 `get_msg` 取 `forward.id`、再 `get_forward_msg` 拿到节点，对每张卡片的 `m_resid` / `m_fileName` 各试一次 `get_forward_msg`——全部能取回才返回 `restorable`，此时才放弃原生转发、改走重建并还原卡片（协议端原生转发会把 xml 段原样搬到目标群，QQ 客户端不解析记录里的 xml 段，只显示 `[XML消息]` 且点不开）；任一张取不回就返回 `unresolvable`，**保留原生转发**（重建同样还原不了，只会把卡片降级——SnowLuma 对只剩 `m_fileName` 的卡片一律 `retcode=100`，实测 6/6 取不回）。配置关闭时直接返回 `none`，不探测卡片、一律走原生转发。**注意「放弃原生转发」与「重建时还原卡片」是两件事**：因卡片回退时用 `_native_card_blocked` 标记，展开时 `rebuild_card` 跟随配置（队列路径由入队时备好的 `card_rebuilt_chain` 兜底）。重建时卡片确实取不回，`_resolve_forward_cards` 会把占位换成 `_RawXmlCard` 原样发 XML 卡片（保住外观 / 标题 / 条数），只有原始 XML 为空才退回 `_forward_card_text` 文字占位。注意 `get_forward_msg` **只认记录 ID，不认 message_id**，直接传 message_id 会返回「download forward message payload is empty」。队列模式同样优先尝试：入队时把「协议端实例 ID + 源消息 ID」记进队列条目（`native_forward` 字段，随 `queue.json` 持久化），worker 到点后先试原生转发，记录已被撤回或 `message_id` 失效时静默回退重建（`_send_queued_native`，来源头仍须先发出去，否则回退）。由于展开结果现在按需计算（`_expanded_chain` / `_filtered_chain` / `_message_chain` 三级惰性缓存），命中快路径时 `get_forward_msg` 一次都不会被调用。**内容类型筛选的语义不能变**：原始链里的一条 `Forward` 归「其他」，展开失败后会变成「文字」占位——两者命中不同类型，所以链里有 `Forward` 时必须等展开之后再筛，不能提前按原始链判定（`tests/test_forward_regress.py::TestContentTypeWithForward` 用 6 组「类型 × 展开成败」矩阵锁住这一点）
- 合并转发的时间与嵌套：AstrBot 内置 `Nodes.to_dict` 丢弃节点时间、也表达不了嵌套记录，故用 `_ForwardNodes` 子类覆写 `to_dict`（aiocqhttp 适配器对 `Nodes` 正是调 `to_dict()`）；节点时间来自 `get_forward_msg` 每条消息的 `time`，配置 `forward_keep_time=false` 时不写 `time`（目标端统一显示转发时间）；嵌套记录只有被协议端返回为带 resId 的 `forward` 段时才能递归展开（重建为嵌套 node 数组，协议端上限 3 层，本项目取 2），若源记录里的嵌套卡片只是预览 xml（无 resId，例如旧版坏卡片）则只能降级为 `[聊天记录]` 文本
- 合并转发的卡片预览：协议端自动生成预览时，嵌套聊天记录节点因没有可预览的消息段会显示成 `[消息]`、JSON 卡片显示成 `[JSON消息]`，因此 `_ForwardNodes.to_dict()` 显式携带 OneBot 扩展参数 `news`（前 4 行，文本截断），嵌套节点额外携带内层卡片的 `news`；NapCat 与 SnowLuma 均支持该参数，不支持的实现会忽略，不影响发送。卡片预览行默认显示卡片原本传递的 `prompt`（`forward_card_preview=source`，保留「[QQ小程序]」「[分享]」等来源前缀，`prompt` 为空时回退标题），配置 `forward_card_preview=title` 时只读标题字段（`meta.news.title` → `prompt` 正文 → 其它 `meta.<类型>.title`，简介 / 来源 / 上传者 / 跳转链接一律不读），`forward_card_preview=off` 时统一显示 `[卡片消息]`；`_ForwardNodes.card_preview_mode` 保存该决定，`_map_chain_components` 与队列序列化 / 反序列化（`_serialize_chain` / `_deserialize_chain`）都会保留 / 重新按当前配置注入，避免重建链时丢失
- 合并转发头像：QQ 端只按节点里的 QQ 号渲染头像（节点的 `avatar` 字段被忽略），而部分协议端（SnowLuma）读取聊天记录时所有节点都返回同一个占位 QQ 号，导致清一色默认头像；配置 `forward_node_avatar=true`（默认）时按发送者显示名反查真实 QQ 号——记录来源群名册优先，其次机器人所在全部群的名册（同名在不同群指向不同 QQ 号时丢弃、同一群里同名多人也丢弃，只采用唯一匹配）；名册复用 `@` 昵称反查的群成员缓存（`at_nickname_lookup_cache_ttl`，名册本身不短于 300s），机器人不在的来源群按昵称查不到就保持原值（取不到头像）。只在整条记录的身份已被抹平时才反查（`_forward_record_identity_lost`：节点没带号、或所有节点共用一个占位号）；各节点自带不同真实 QQ 号时整条跳过，避免改名 / 昵称恰为他人 QQ 号时把正确的发送者改错，改用 NapCat / LLOneBot 等能给出真实 QQ 号的协议端则无需依赖此反查
- 合并转发头像的不可解边界：QQ 客户端自己转发聊天记录是服务端对象搬移，记录里的发送者身份原样保留；而 OneBot 侧只能「读出来重建」，部分协议端（SnowLuma）读取时不给真实 QQ 号，身份就在这一层丢掉，昵称反查只能补回名册里能唯一匹配的那部分。协议端有 `forward_group_single_msg` / `forward_friend_single_msg`（按源消息 ID 让服务端直接转发），本项目在 auto / native 下优先走它（`forward_send_mode`，见下一条）；但实测 SnowLuma 直转出来的记录仍取不到头像，头像要彻底解决仍需换用能给出真实 QQ 号的协议端（NapCat / LLOneBot）
- 合并转发节点的内容形态：节点内容只能是「纯嵌套 node 数组」或「普通消息段数组」，同一节点里混排文本与嵌套记录无法表达（`_component_to_onebot_segment` 会把嵌套记录降级为文本占位）；节点内媒体仍由 `_component_to_onebot_segment` 转 base64 内嵌
- 合并转发节点内媒体：直接发送由 AstrBot `Node.to_dict()` 转 base64 内嵌；队列模式由 `_prepare_chain_for_queue` 递归本地化，发送前 `_prepare_chain_for_media_urls` 递归注册文件服务 URL
- `/mf queue pause` 暂停 worker 消费（`_queue_paused`），持久化条目不被删除；`resume` 恢复
- 媒体缓存清理：启动时全清 + 每小时按保留时长清理；`queue clear` 立即清空（积压 + 媒体 + 持久化）
- 自定义下载器把媒体写入媒体缓存目录（`media/` 或系统临时目录兜底），与 AstrBot 自身临时文件行为一致
- group 嵌套：`@mf.group("queue")` 注册子命令组（AstrBot filter API 支持），queue 命令均为 `@queue.command(...)`