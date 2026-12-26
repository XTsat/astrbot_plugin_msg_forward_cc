# 配置 Schema（_conf_schema.json）

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：`_conf_schema.json` 的字段格式、类型取值与 WebUI 呈现规则。
> 不在自动注入范围内，需要时用 `read` 打开。

---

- 新增配置项 → 先在 `_conf_schema.json` 补 schema，再在代码中实现读写；schema 里有的项必须在 README 配置表中出现（漏写 = 文档不全）
- **格式是扁平字典**：顶层 key 就是配置项 key，值是该配置项的 schema 节点（见下方示例）。**没有 `fields` 数组、没有 `schemaVersion` 之类的自造外壳**——AstrBot 直接把整个 JSON 当「key → 节点」解析，套错外壳等于没有配置项
- 常用节点字段：`type`（必填，`string`/`text`/`int`/`float`/`bool`/`object`/`list`/`dict`/`template_list`）、`description`（WebUI 显示的配置名）、`hint`（右侧问号里的补充说明）、`default`、`options`+`labels`+`subtitles`（下拉选项）、`slider`（`{"min","max","step"}`，仅 int/float）、`secret`（密钥类字符串遮罩显示）、`invisible`、`items`（`object`/`dict` 的子 schema）、`_special`（用户/会话选择器、`select_provider` 模型选择器等）
- **`hint` 只写「用户必须知道、又看不到」的事，够用就删短**：填这一项前非知道不可的就写全（占位符与变量表、格式示例、取值后果都放在这里，用户不用去翻 README）；不是非知道不可的行业原理、实现依据、变更历史、上游行为推演、内部提示词全文一律删掉。长度跟着必要性走——一句话够就一句话，确实需要列 10 个占位符就列 10 个，**不以字数论好坏**。判据：假设用户只点开这一条问号，能不能把值填对？能就是够用，多的都是噪音。
  - ✅ 需要就留全：`"hint": "支持占位符：{window} 周期、{count} 条数、{user} 触发者、{top} 排行前三……（确有十来个变量就全部列出）"`
  - ❌ 不需要就别写：`"hint": "该功能基于上游 OpenAPI 的 read-Cursor 语义实现，日志里每次翻页都会重打 debug 信息，因此并发调大并不会更快……"`
- 让用户选模型：`"provider_id": {"type": "string", "description": "用哪个提供商", "default": "", "_special": "select_provider", "hint": "留空 = 用当前会话的对话模型"}`。**留空必须能用**（回落当前会话模型）；解析与失败处理见 [`llm.md`](llm.md)。
- 配置分组用 `object` 嵌套表达（子 schema 放 `items`），WebUI 会按层级展示；**不要在 schema 里发明分组字段**。什么时候分组、怎么折叠见下方「分组与折叠」
- 配置项在文档（README 配置表、CHANGELOG）中引用时，**中文名在前、英文 key 在后**：统一写成「中文名（`key`）」形式，例如「超时时间（`timeout`）」「转发图片到其它群（`forward_image`）」；中文名取自 `_conf_schema.json` 的 `description` 字段（`hint` 是问号提示，不要用它当配置名），`key` 用反引号包裹。
- 配置持久化：`self.config["rules"]` 读写 → `self.config.save_config()` 保存
- 数据文件存于 `astrbot/data/plugin_data/<插件名>/`（通过 `StarTools.get_data_dir("插件名")` 获取路径）。**不要写进插件自身目录**：插件目录在更新/重装时会被整体覆盖，用户数据会直接丢失
- 写操作持 `asyncio.Lock`，读写用 `encoding="utf-8"` + `ensure_ascii=False`
- 原子写入：先写 `.tmp` 再 replace

最小可用示例（`_conf_schema.json`；≤4 项且单一用途时平铺即可，不必为了分组而分组）：

```json
{
  "timeout": {
    "type": "int",
    "description": "请求超时时间（秒）",
    "hint": "超过该时长未响应即判定失败并重试",
    "default": 30,
    "slider": {"min": 1, "max": 300, "step": 1}
  },
  "api_key": {
    "type": "string",
    "description": "API Key",
    "secret": true,
    "default": ""
  },
  "rules": {
    "type": "template_list",
    "description": "规则列表",
    "default": []
  },
  "notify_admin": {
    "type": "bool",
    "description": "失败时通知管理员",
    "default": true
  }
}
```

## 分组与折叠

**每个类别单独成一个 `object` 组**——组是分类的载体，不是布局技巧：

- **组名与 README 配置表的分类标题同名、一一对应**，不同名即 bug。词表收敛在 `基础` / `触发` / `输出` / `数据` / `高级` / `调试`，别每个插件自创：每个组都要多一份 `config.<组名>.description` 的 i18n。
- **单组 ≥2 项才成组**：1 项的类别并入相邻组；≤4 项且单一用途的插件直接平铺，不必为了分组而分组。
- **嵌套最多 3 层**（类别 → 子类别 → 子子类别）：实测每层只占 16–30px（AstrBot 的 `.nested-object` 是 `padding-left: 16px`，`.nested-container` 是 12px 内边距 + 1px 边框），900px 宽的配置对话框放得下。
  **第 3 层只放「取默认值即可正常工作、基本不用改」的纯设置组**（无凭据、无开关、无目标 / 会话选择器）；需要常改的项留在第 1/2 层，不要为了压缩往下塞。第 3 层还必须是可折叠的 `object` 组，宁可少收一层也不要把一项单独塞进去。
- **默认全部展开**。只有组内全是调数值 / 无副作用项的组才写 `"collapsed": true`，且折叠组 ≤3 个——折叠状态只在当前页面实例内记住，重开对话框回到 schema 默认，「默认折叠」是**每次打开都要重新点一次**，收得越多成本越高。
- 折叠组里每一项取默认值时插件都必须能正常工作：凭据（`api_key` / `token`）、目标对象选择器（群 / 会话 / 模型）、功能开关属于「必须为非空 / 为真 / 选中」才可用，落进折叠组说明**分类错了**——先把该类别独立成展开组，其次让整组保持展开，不要为了折叠去挪项。
- 加 `enabled` 之类的总开关前，先确认平台级插件启停（插件卡片上的开关）是否够用；够用就别加——没有这个配置项，才没有「开关放哪」的问题。
- 组标题取 `description`、副标题取 `hint`（`obvious_hint: true` 让 hint 前置 ‼️）；`invisible: true` 是彻底隐藏，**不能代替折叠**。

**`collapsed` 的生效范围（写错静默失效）**：

| 位置 | 可折叠 |
|---|---|
| `type: "object"` 的组（第二层及以下） | ✅ `collapsed: true` 默认收起，点标题展开 |
| 最外层 / 根对象 | ❌ 不可 |
| 叶子项（`string` / `int` / `float` / `bool` / `text` / `secret`） | ❌ 写了无效 |
| `template_list` / `dict` / `list` | ❌ 不可 |

> AstrBot 自己的 `astrbot/core/config/default.py` 里有大量写在**叶子项**上的 `collapsed: true`，那是核心设置页「更多配置」折叠区的机制（搜索时还会自动展开），**对插件配置不适用**——照抄会静默无效。

示例（基础展开、高级默认收起、高级下再嵌一层网络）：

```json
{
  "basic": {
    "type": "object",
    "description": "基础",
    "items": {
      "api_key": {"type": "string", "description": "API Key", "secret": true, "default": ""},
      "timeout": {"type": "int", "description": "超时时间（秒）", "default": 30}
    }
  },
  "advanced": {
    "type": "object",
    "description": "高级设置",
    "hint": "通常无需修改",
    "collapsed": true,
    "items": {
      "max_concurrency": {"type": "int", "description": "并发上限", "default": 3},
      "network": {
        "type": "object",
        "description": "网络",
        "collapsed": true,
        "items": {
          "proxy": {"type": "string", "description": "代理地址", "default": ""},
          "verify_ssl": {"type": "bool", "description": "校验 SSL 证书", "default": true}
        }
      }
    }
  }
}
```

验收：只看组标题能说出插件有哪些能力 / 每个折叠组里没有决策项 / README 分类名与 schema 组名一致 / 叶子项上没有 `collapsed`。

## README 配置板块怎么写

- **配置表是备查资料，不是配置入口**：用户在 WebUI 插件详情页的设置里直接改配置、改完即时生效，很少专门翻 README 找配置项——所以阈值放低（能折叠就折叠），说明列写短，只讲「这一项控制什么」。
- 配置少就不分类：**≤ 4 项**直接一张表，不为了对称硬拆小节。
- 更多就按类别分组：每类一个 `###` 子标题 + 该类一张表，顺序按用户上手顺序（基础/常用在前，进阶/排障在后）；分类要与 `_conf_schema.json` 的真实结构对得上（顶层 key 与 `object` 分组），不要写出 WebUI 里根本不存在的分组。
- **单类 ≥ 4 项就折叠**（不必等到单类 > 10 行），或属于纯参考内容（逐字段明细、平台对照表、模板变量）时，把该类整表包进 `<details>` 折叠，`<summary>` 自解释（类别名 + 项数）：

```markdown
<details>
<summary>高级设置（12 项）</summary>

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 并发上限（`max_concurrency`） | int | 3 | 同时处理的任务数量上限，超出后排队 |

</details>
```

- **关键配置不进折叠**：首次使用必须填的（API Key、必填地址、功能总开关）留在外面；折叠只装「不读也能用」的参考内容。
- **折叠在 WebUI 会降级**：AstrBot 插件详情页内嵌的 README 会过滤 `details`/`summary` 标签（README 弹窗与 GitHub 正常折叠），折叠块在那里变成普通文字、表格照常显示——因此折叠内容必须自洽可读，不能靠折叠藏必要信息。
- 表格列固定「配置项 / 类型 / 默认值 / 说明」；配置项写「中文名（`key`）」（规则见本文「配置 Schema」节），类型全篇统一（写 schema 的 `type`，或写 WebUI 里的中文类型），不要一张表里混用两种写法。

---

## 本项目配置项

### 配置 Schema（_conf_schema.json）

所有配置项中文名取自 `_conf_schema.json` 的 `description`（`hint` 是右侧问号里的补充说明，不作配置名），引用格式：中文名（`key`）。配置持久化在 AstrBot 插件配置 `self.config`，`save_config()` 保存。

新增配置项的固定顺序：先补 `_conf_schema.json`，再在代码里实现读写，最后同步 README 配置表与 CHANGELOG；**schema 里有的项必须在 README 配置表中出现**（漏写 = 文档不全）。

> ⚠️ **改分组名 / 合并分组的硬约束**：AstrBot 在插件 `__init__` **之前**就按 schema 裁剪配置——schema 里没有声明的键会被直接丢弃并写回磁盘。因此**不能**靠「插件启动时读旧分组再迁移」保住存量值（那时旧键已被删）。要改分组，必须先在新 schema 里把旧分组继续声明为 `invisible: true`（如当前 `media` / `at` / `platform`；合并进 `forward_send_mode` 的旧开关 `forward_native_relay` / `forward_card_auto_rebuild`、被改成总层数的旧键 `forward_max_depth` 同理保留为 invisible），值才会被保留，插件再在 `_migrate_config_groups()` / `_migrate_forward_mode()` 里搬到新位置；**确认所有用户升级完毕后**，才能在下个大版本删掉这些隐藏旧项。迁移判据是「旧值 ≠ 旧分组默认值 且 新分组仍是新分组默认值」——不能只看「新分组有没有这个键」，AstrBot 会把新分组填成默认值。

`_conf_schema.json` 是**扁平字典**：顶层 key 就是配置项 key，值是该配置项的 schema 节点——没有 `fields` 数组、没有 `schemaVersion` 之类的自造外壳（AstrBot 直接把整个 JSON 当「key → 节点」解析，套错外壳等于没有配置项）。常用节点字段：`type`（必填，`string` / `text` / `int` / `float` / `bool` / `object` / `list` / `dict` / `template_list`）、`description`（WebUI 显示的配置名）、`hint`（问号提示）、`default`、`options` + `labels` + `subtitles`（下拉选项）、`slider`（`{"min","max","step"}`，仅 int / float）、`secret`（密钥遮罩）、`invisible`、`items`（`object` / `dict` 的子 schema）、`_special`（用户 / 会话选择器）。配置分组用 `object` 嵌套表达（子 schema 放 `items`），不要发明分组字段。

**全局配置：**（schema 按类别用 `object` 分组：`basic` / `forward` / `filter` / `queue` / `enhance`，分组顺序即 WebUI 展示顺序，越常用越靠前；`rules` 为顶层 template_list。代码读取统一走 `_conf_get(key)` / `_conf_set(key, value)`，它们按 `_CONFIG_GROUPS` 映射到分组路径，并兼容旧扁平结构与已合并的旧分组（`media` / `at` / `platform` → `enhance`，由 `_migrate_config_groups` 在启动时搬迁））

| 配置项 | key | 类型/默认 | 说明 |
|------|------|------|------|
| 默认隐藏来源信息头 | `default_hide_header` | bool, false | 新建规则默认隐藏来源头；面板新建规则表单按它预勾选，`rule_add` 未传 `hide_header` 时也按它兜底 |
| 来源信息头模板 | `header_template` | text | 变量 `{sender_name}` 发送者昵称、`{sender_id}` 发送者 ID、`{platform}` 平台名称、`{msg_type}` 消息类型（群组 / 私聊）、`{conversation_id}` 会话 ID、`{time}` 发送时间（HH:MM）；默认填入内置格式，可直接修改，留空同样回退内置格式 |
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
| 队列发送节奏 | `queue_pacing_mode` | string, start | 计时对象是「批」（一批 = 同一条源消息的全部目标，见 `queue_batch_targets`）：finish=上一批发送完成 + 间隔（含本地重建 / 发送 / 降级重试耗时，慢记录把后面整体推后；桶内逐批串行；空闲时第一批立即发）；start=上一批开始发送（worker 派发）+ 间隔，它耗时超过间隔时下一批在它发完后立即补发（桶内逐批串行；空闲时第一批立即发）；per_message=**队列空闲满一个间隔时直接发**（从没发过、或距上一批已够久），否则 `due = max(到达时刻, 上一批计划时刻 + 间隔)`；同批各目标共用同一时刻，连发即 90s、180s、270s…；计划时刻入队时定死（`_PacedQueue.last_due` + `last_batch`），重建 / 发送耗时多久都不改它，桶内仍逐批串行（顺序不变）；兼容早期别名 legacy（=finish）与已移除的 independent / split（都折算成 per_message） |
| 多目标同批发送 | `queue_batch_targets` | bool, true | 开：同一条源消息发往多个目标时算一批，worker 到点把整批连续发出（批内不再各等一个间隔），间隔只在批与批之间生效——3 个目标不再分别等 0s / 90s / 180s；关：条目不带批次标识，一批只有一条，即旧行为「每个目标各占一次间隔」（同时向多个群发消息更容易触发协议端风控时选它，代价是多目标到达时间明显错开）；`/mf queue status` 展示当前值 |
| 定时汇总总开关 | `digest_enabled` | bool, true | 规则设了汇总周期即进入定时汇总（周期内消息攒着不发，到点合并成一条聊天记录）；关闭后所有规则按普通流程（队列 / 立即）转发，可作紧急刹车 |
| 默认定时汇总周期（分钟） | `default_digest_interval_minutes` | int, 0 | 规则未显式设置 `digest_interval_minutes` 时继承；0=关闭定时汇总 |
| 定时汇总合并门槛（条） | `digest_merge_min_count` | int, 2 | 攒下的条数达到该值才合并成一条聊天记录；少于该值逐条单独发；1=总是合并 |
| 汇总提示怎么显示 | `digest_summary_mode` | string, inside | inside=「📦 定时汇总 · …」作为记录内第一个节点，不额外发消息（默认）；separate=单独先发一条；off=不显示 |
| 汇总提示的自定义文案 | `digest_header_template` | string, 空 | 聊天记录里第一行汇总提示的模板，支持 `{window}`（周期，如「近 30 分钟」）/ `{count}` 条数 / `{rule}` 规则名 / `{sources}` 来源会话 / `{part}` 分批序号，字面量 `\n` 换行；默认填入内置格式，可直接修改；空=用内置「📦 定时汇总 · …」；`off` / `-`=不加这一行（等同 `digest_summary_mode=off`） |
| 合并记录卡片顶部标题 | `digest_forward_source` | string, 空 | 传协议端 `source`，即合并出的聊天记录卡片内部顶部标题；空=不传、协议端默认「群聊的聊天记录」 |
| 合并记录外部文案 | `digest_forward_prompt` | string, 空 | 传协议端 `prompt`，即这条聊天记录在会话里「外面」显示的那行文案；空=不传、协议端默认「[聊天记录]」 |
| 合并记录里统一的昵称 | `digest_forward_nickname` | string, 空 | 合并记录中所有节点（含汇总头）都显示成该昵称；空=保留原发送者昵称 |
| 合并记录里统一的 QQ 号（决定头像） | `digest_forward_uin` | string, 空 | 合并记录中所有节点都用该 QQ 号，头像由协议端按 QQ 号取（不能直接传图片）；空=保留原发送者（只填昵称时头像仍为各自原来的）；`default` / `0` / `-`=统一用默认头像、不引用真实账号（uin=0 时 SnowLuma 回退机器人自身头像，NapCat 一般显示 QQ 默认头像） |
| 定时汇总保留原有聊天记录 | `digest_preserve_forward` | bool, false | 开启后池里本身是聊天记录（合并转发）的条目原样单独发、不塞进汇总记录，其余普通消息仍合并成一条；默认关闭=全部塞进汇总记录 |
| 发送媒体前先下载到本地 | `download_media_before_send` | bool, false | 跨设备转发提示找不到文件时才开启 |
| 转发记录展开聊天记录内容 | `record_chat_preview` | bool, true | 转发聊天记录时把内部消息摘要（发送者 + 文字 / 媒体占位，限 30 条 × 500 字）存进 `forward_preview` 供记录详情展开；只占 `records.json`，不额外保存媒体文件 |
| 转发聊天记录时保留原始发送时间 | `forward_keep_time` | bool, true | 关闭则聊天记录里每条消息显示为转发时的时间 |
| 合并记录的发送方式 | `forward_send_mode` | string, auto | auto=自动（能原生就原生，含可还原卡片时改走重建还原）/ native=优先原生（不因卡片改走重建）/ rebuild=优先重建（逐条重写，卡片尽量还原）；旧开关 `forward_native_relay` / `forward_card_auto_rebuild` 升级时自动折算 |
| 聊天记录卡片预览 | `forward_card_preview` | string, source | source=来源 + 标题（默认，显示卡片原本传递的预览文本，保留「[QQ小程序]」「[分享]」等来源前缀）；title=仅标题（卡片预览行只显示卡片标题）；off=不显示（统一 `[卡片消息]`）；不显示简介 / 上传者 / 跳转链接等其它信息 |
| [增强] 转发聊天记录时获取发送者头像 | `forward_node_avatar` | bool, true | 按发送者昵称从群成员名册反查真实 QQ 号，让 QQ 端显示聊天记录里每条消息的发送者头像；匹配时先做昵称归一化（全半角 / 空格 / Emoji / 大小写），昵称本身是 QQ 号时直接采用，只采用唯一匹配；**仅当整条记录的发送者 QQ 号已被协议端抹平时才改写**（记录自带不同真实 QQ 号则整条跳过，避免把正确值改错）；发送者不在机器人所在的群 / 昵称重名 / 已改名时改不了，这些消息取不到头像；关闭后直接沿用协议端返回的发送者信息，不再拉取群成员列表 |
| 聊天记录最多保留几层 | `forward_total_layers` | int, 3 | 含最外层在内的总层数，默认 3（= 转发这条 + 里面套的两层）。协议端对超过 3 层的处理不同：NapCat 静默丢弃更深记录、SnowLuma 直接报错导致整条失败、LLOneBot 不校验层数，因此 >3 的效果取决于目标协议端；1 = 只保留最外层，内层记录降级为文字占位。内部按「总层数 − 1」传给展开函数 |
| 默认转发的内容类型 | `default_content_types` | list(checkbox) | 键：plain/command/image/face/record/video/file/at/forward/other，默认除 `command`（指令）外全选 |
| [增强] 按昵称反查 @ 对象（默认关闭） | `at_nickname_lookup` | bool, false | 拉取目标群成员列表反查真实成员后精确 @，QQ 系有效 |
| @ 昵称反查的群成员缓存时长（秒） | `at_nickname_lookup_cache_ttl` | int, 300 | 0=每次重新拉取 |
| 额外允许 @ 透传的目标平台 | `at_passthrough_extra_platforms` | list | 默认已含 QQ 系（aiocqhttp/qq_official 等），自建 QQ 适配器在此追加 |
| 平台名称映射 | `platform_names` | list | 每项 `原始平台名=显示名`（如 `aiocqhttp=QQ`），兼容旧版 `platform_name_map` object 格式自动迁移 |

> 分组职责：`queue` 组同时承载**队列、冷却与定时汇总**（三者都是发送节奏控制：队列限速、冷却去重、定时汇总攒一批合并发送），组名「发送节奏（队列、冷却与定时汇总）」，其中定时汇总相关项收进 `digest_settings`（「定时汇总」，第 2 层、默认展开）子组，再往下的 `digest_appearance`（「合并记录外观」，第 3 层、`collapsed: true`）只放 5 项纯外观、全部留空即可正常工作；旧位置（queue 平铺）的 5 个 `digest_*` 键保留为 `invisible`，供 `_migrate_digest_subgroup()` 在启动时把存量值搬进子组；`enhance` 组收拢次要增强项（媒体先下载 / @ 昵称反查 / @ 透传平台 / 平台名称映射），默认值即可满足多数场景。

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
| 定时汇总周期（分钟） | `digest_interval_minutes` | int, 0 | > 0 且 `digest_enabled` 时进入定时汇总模式；0=关闭该规则汇总；不填=继承全局默认。同时设了队列间隔 / 冷却时以汇总为准（后两者被跳过，日志告警一次） |
| 每日定点汇总时刻 | `digest_daily_at` | string, "" | `HH:MM`（如 `23:00`）= 每天该时刻汇总一次；空=不用。与「定时汇总周期」同时设置时以本项为准（周期被忽略，日志告警一次） |
| 进汇总池的内容类型 | `digest_content_types` | list, [] | 空=规则转发的内容全部进池（默认）；勾选后只有这些类型进池，其余类型照常立即 / 按队列发出（例：只勾文字与图片，聊天记录直接发出去）；与 `content_types` 取交集。可选项含独立的 `forward`（聊天记录） |
| 汇总同时照常转发 | `digest_also_send` | bool, false | on=消息仍照常立即 / 按队列转发，同时再攒一份进汇总池，到点再发一遍（同一条会出现两次）；默认关=汇总期间不单独转发 |
| 发送媒体前先下载到本地 | `download_media_before_send` | string, inherit | inherit / true / false 三态，强制覆盖全局 |
| 转发的内容类型 | `content_types` | list(checkbox) | 非空覆盖全局默认（含 `command`=指令、`forward`=聊天记录）；全部不勾选=继承全局；勾上 `command` 才转指令消息 |
| [增强] 按昵称反查 @ 对象 | `at_nickname_lookup` | string, inherit | inherit / true / false 三态 |
| 媒体下载是否走代理 | `use_proxy` | bool, false | |
| 媒体下载代理地址 | `proxy_url` | string, "" | 仅 `use_proxy` 开启时生效 |

### 数据文件（data_dir = `StarTools.get_data_dir("msg_forward_cc")`）

| 文件/目录 | 用途 | 说明 |
|------|------|------|
| `pending.json` | 绑定码暂存 | 原子写入；绑定码一次性（pop 即删） |
| `queue.json` | 发送队列持久化 | 入队消息同步落盘，重启/重载后 `_restore_persisted_queue` 恢复；条目记录 `rule_key`（稳定规则标识）与序列化链 |
| `media/` | 队列媒体缓存 | 重启/重载不丢；按 `queue_media_retention_hours` 定期清理（每小时），重启时全清 |
| `digest.json` | 定时汇总池持久化 | 入池消息落盘（`{"pools": {pool_key: {target, rule_key, due_at, interval_minutes, items}}}`），写入按 `_DIGEST_SAVE_MIN_INTERVAL`（2s）节流、由 worker 每轮补写，flush / 清空 / 恢复时强制落盘；重启/重载后 `_digest_restore` 恢复，过期的池子保留原 `due_at`，worker 启动后立刻补发 |

> 本项目存储层是**单进程无锁简化**（见 2.6）：数据量小、单写者。若未来出现跨任务并发写同一文件，必须加 `asyncio.Lock`，并保持原子写入与 `encoding="utf-8"` + `ensure_ascii=False`。

### 配置读取模式

- 统一 `self.config.get(key, default)` 读取，防御式转换（`int(...)` 包 `(TypeError, ValueError)`）
- 只读已知字段、丢弃未知字段：`settings = {k: self.config.get(k, v) for k, v in DEFAULT_SETTINGS.items()}`（本项目的配置读取分散在多个专有方法里，规则级字段逐个走下方列出的解析方法，不做整体重写）
- 全局开关类字段也走专有方法：`_card_preview_mode()`（`forward_card_preview`，返回归一化后的模式字符串）、`_forward_avatar_enabled()`（`forward_node_avatar`）、`_forward_total_depth()`（`forward_total_layers`，总层数含最外层，钳制 1~10）、`_forward_max_depth()`（= 总层数 − 1，内部展开函数用的「还能再展开几层」）、`_forward_send_mode()`（`forward_send_mode`，返回 auto / native / rebuild；键缺失时按旧两开关推导）、`_native_forward_enabled()`（是否为 auto/native）、`_forward_card_auto_rebuild()`（是否为 auto/rebuild，即重建时是否尝试还原卡片）、`_queue_localize_mode()`（`queue_localize_media`，返回 auto / always / off，未知值回退 auto；auto 下原生转发条目入队前不本地化）、`_queue_pacing_mode()`（`queue_pacing_mode`，返回 finish / start / per_message，早期别名 legacy / split 会归一化——independent / split 折算成 per_message，未知值回退 start）、`_digest_interval_for(rule)`（`digest_interval_minutes`：缺键继承全局、显式 0=关闭、总开关 `digest_enabled` 关闭时恒 0、结果夹在 1~1440 分钟）、`_digest_daily_at_for(rule)`（`digest_daily_at`：`_normalize_daily_at` 归一化为 HH:MM，空/非法/总开关关闭时为空串）、`_digest_next_daily_ts(hhmm, now=None)`（下一次到达该时刻的 wall-clock 时间戳，今天已过顺延到明天）、`_digest_also_send(rule)`（`digest_also_send`，兼容字符串 false）、`_digest_summary_mode()`（`digest_summary_mode`，inside / separate / off，未知值回退 inside）与 `_digest_summary_mode_label()`（状态展示）、`_digest_header_template()` / `_digest_header_disabled()`（`digest_header_template`，空=内置文案，`off` / `-` / `none` / `false`=取消这一行）、`_digest_forward_source()` / `_digest_forward_prompt()`（`digest_forward_source` / `digest_forward_prompt`，空=不传给协议端）、`_digest_forward_identity()`（返回 `(昵称, QQ号)`，空项沿用原发送者）、`_comp_content_type(comp)`（组件 → 内容类型键，聊天记录 `Forward` / `Nodes` / `Node` 归 `forward`）、`_digest_types_for(rule, allowed)`（`digest_content_types`：空=全部选中类型都进池；配置了则与 `allowed` 取交集，结果为空表示这类消息不进池）、`_digest_merge_min_count()`（`digest_merge_min_count`，0/负数视为 1）、`_digest_merge_min_label()`（状态展示）、`_queue_batch_targets()`（`queue_batch_targets`，默认 true：同一条源消息的多个目标是否算一批一起发出）与 `_queue_batch_label()`（状态展示）、`_queue_due_at()`（某队列桶队首条目的可发送时刻：per_message 只取条目自带的 `due_at`（不参与桶级下限），其余只读桶级 `_rule_next_send`，无记录=0=立即可发）与 `_queue_pacing_label()`（状态展示）、`_conf_bool()`（布尔配置解析，兼容字符串 false）；唤醒词走模块级 `_global_wake_prefixes()`（只读 AstrBot 全局 `wake_prefix`）
- 规则级字段解析统一走专有方法：`_cooldown_for(rule)`（未设置=继承全局、显式 0=关闭）、`_queue_interval_for(rule)`、`_digest_interval_for(rule)`、`_rule_queue_max_size(rule)`、`_should_download_media(rule)`、`_should_at_lookup(rule)`、`_at_lookup_ttl()`；内容类型走模块级 `_content_types_for(rule, config)`
