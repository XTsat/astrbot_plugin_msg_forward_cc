# metadata.yaml 字段细则

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：`metadata.yaml` 各字段口径、`category` 分类取值，以及改完元数据要同步什么。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 字段清单

| 字段 | 级别 | 规则 |
|---|---|---|
| `name` | 必填 | 与目录名一致的插件标识符，`astrbot_plugin_` 前缀，全局唯一。市场身份是 `author/name` |
| `desc` | 必填 | 详细描述，支持 Markdown。市场卡片与 WebUI 详情页的默认描述 |
| `version` | 必填 | **唯一版本源**：日常改动不递增，发版时才确认（流程见 [`changelog.md`](changelog.md)） |
| `author` | 必填 | 市场按 `author/name` 构造 `plugin_id`。**改 author 等于换插件身份**，老用户的更新会断掉 |
| `display_name` | 推荐 | 插件市场 / WebUI 展示名；README 中文 `h1` 取这个字段 |
| `repo` | 推荐 | 必须是 `https://github.com/<owner>/<repo>`（HTTPS GitHub 仓库；不许 http / SSH / 子目录 / release / issue URL）。市场据此做来源归属、安装与更新检查 |
| `short_desc` | 可选 | 紧凑 UI（卡片一行摘要）用的短描述 |
| `support_platforms` | 可选 | 列表，元素是 `ADAPTER_NAME_2_TYPE` 的 key（`aiocqhttp`、`telegram`、`discord`…）。**写 key，不写平台中文名或类名** |
| `tags` | 可选 | 搜索与筛选关键词。**全量口径、一个标签一个概念**（「消息转发」拆成「消息」「转发」），不因 README 头部只显示重点而删减 |
| `category` | 可选 | 市场分类归属，见下节 |
| `astrbot_version` | 可选 | PEP 440 版本范围（`>=4.16,<5`），不加 `v` 前缀。满足不了时插件被拦在加载前 |
| `views` | 可选 | 可视化视图的宿主与动作白名单声明。**默认不用写**：`views/<name>/` 放好即自动成为独立插件页面；只有要挂到 ChatUI 消息卡片/工作台、或要开 `actions` 时才声明，详见 [`views.md`](views.md) |

## category：市场分类

`category` 是插件的**单一归属**，决定它出现在市场哪个分类标签下。

**填法**：单个字符串 ID，匹配 `[a-z0-9][a-z0-9_]*`（小写字母、数字、下划线）。不是列表，不写中文名。

**推荐的分类 ID**（按插件主要用途选一个）：

| ID | 中文名称 | 适用插件 |
|---|---|---|
| `utility` | 实用工具 | 通用小工具、生活信息查询 |
| `ai_context` | AI 对话 | 修改模型上下文或对话的插件：知识库、长期记忆、主动回复等 |
| `entertainment` | 娱乐 | 泛娱乐、群内小游戏 |
| `game` | 游戏 | 连接外部游戏 |
| `media` | 媒体 | 图片、音频、视频的处理与生成 |
| `productivity` | 效率 | 待办、日程、笔记、个人工作流 |
| `integration` | 外部集成 | 第三方平台或服务集成 |
| `platform_adapter` | 平台适配器 | 接入消息平台或协议 |
| `provider_adapter` | 提供商适配器 | 接入模型、语音或向量服务 |
| `other` | 其他 | 确实无法归类 |

选择原则：

- **按主要用途选一个**，不是按用到的技术。既是「媒体」又是「游戏」时，选用户找它时会点进去的那类。
- **选不出就不要硬塞 `utility`**——那是最容易被滥用的兜底项；真的跨类、都是次要用途时才用 `other`。
- **`tags` ≠ `category`**：`tags` 是可多值的搜索关键词（全量、单概念），`category` 是单值归属。不要把分类 ID 塞进 `tags` 当代替，也不要指望 `tags` 影响分类标签。

市场侧行为（决定这条要不要认真填）：

- 市场源维护者**在收录/更新索引时读取** `metadata.yaml` 声明的 `category`，填进插件记录的 `category` 字段。
- 记录的 `category` 引用的 ID **必须在同一个市场源的分类表里存在**。引用了未知 ID 的插件**不会报错**：仍可被浏览和安装，只是不出现在任何分类标签下——即「静默未分类」，这是最容易白填的一种失败。
- 插件安装时市场会把分类快照写进本地安装记录。**改了 `metadata.yaml` 的 `category` 不会立刻改变已安装用户看到的分类**，要等市场源重新收录。

**兼容性**：AstrBot 加载插件时只校验必填字段的类型与非空，**未知字段静默忽略**。所以新增 `category` 这类字段不会让旧版本报错，但反过来意味着「填了不生效也没人提醒 you」——凡依赖新版才有的字段或行为（如 `views` 的 ChatUI target），必须在 `astrbot_version` 里写下限，否则旧版本上会静默失效。

**不要自造字段**：`links`、`contributors` 等字段的取值形状以官方开发文档为准，本地拿不到结构就先不写——写错的字段会在所有派生项目里被复制传播，而且不会有任何报错。

## 改动后要同步

- **发版**：`version` 与 CHANGELOG 版本段一致；
- **改了 `display_name` / `desc` / `short_desc`**：README 头部标题、`.astrbot-plugin/i18n` 的 `metadata.*`、README 徽章；
- **改了 `category` / `tags` / `desc`**：市场展示要等市场源重新收录，发布说明里提一句；
- **新增 `support_platforms`**：只写真正跑通过的平台 key，别按 README 宣传口径填。

## 自检

- [ ] 必填四项非空，`name` 与目录名一致
- [ ] `repo` 是合规的 GitHub HTTPS 仓库地址
- [ ] `category` 是上表之一的字符串 ID（单值），没和 `tags` 混用
- [ ] `tags` 全量、一标签一概念
- [ ] 用了新版才有的字段/能力 → `astrbot_version` 已写下限
- [ ] 没有出现官方文档里不存在的自造字段

---

## 本项目 metadata

- `name`：`astrbot_plugin_msg_forward_cc`；`display_name`：跨平台消息转发；`author`：XTsat；`repo`：`https://github.com/XTsat/astrbot_plugin_msg_forward_cc`。
- `version`：当前 `v0.10.2`（唯一版本源，发版时改；日常提交不碰）。
- `astrbot_version`：`">=4.0.0"`（本项目按 AstrBot 4.x 实际部署环境回填，与上游模板的 3.12+ 口径不冲突——那是最低 Python 版本，不是 AstrBot 版本）。
- `support_platforms`：19 项（aiocqhttp / qq_official / qq_official_webhook / telegram / wecom / wecom_ai_bot / lark / dingtalk / discord / slack / kook / vocechat / weixin_official_account / weixin_oc / satori / misskey / line / matrix / mattermost），写 `ADAPTER_NAME_2_TYPE` 的 key。
- `tags`：全量关键词、一个标签一个概念；包含市场检索用的口语词（搬屎 / 搬史 / 搬石），**不因为 README 头部只显示重点就删减**。
- 本项目**不填 `category`**（未声明市场分类）；新增字段前先读本页「字段清单」。
