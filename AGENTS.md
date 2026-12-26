# AGENTS.md — astrbot_plugin_msg_forward_cc（跨平台消息转发）

> 本文件是任何 AI 编码代理（agent）进入本项目时的**必读入口**：身份、必须遵守的硬规则、细则索引。规范正文按主题外置在 `agent-docs/`，**动手前按索引读对应页**（不在自动注入范围内，`read` 打开）。
> 适用项目：`astrbot_plugin_msg_forward_cc`（AstrBot 跨平台消息转发插件，Python 分层多文件）。
>
> **模板版本**：v0.4.17（2026-12-25） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本（派生自 v0.4.17），并按本项目实际情况回填；最新版见该仓库 `main` 分支。
> 用户说「更新 AGENTS」时：加载 skill `agent-templates-update-agents`（仅适用于本模板派生项目）；没有该 skill 时按来源仓库最新模板逐节合并：跑 `tools/sync-check.sh <本项目路径>` 拿缺失清单、核对 `check-anchors.txt` 与 `agent-docs/` 全部页，保留项目已回填内容（不得改回占位）、**禁止整文件覆盖**，展示 diff 确认后落盘并把「模板版本」改到合并到的版本。
> **版本自检（只在落后时提醒）**：本会话**首次要写文件或准备提交前**做一次（每会话最多一次）——取上游 `https://raw.githubusercontent.com/XTsat/agent-templates/main/templates/astrbot-plugin/AGENTS.md` 头部的「模板版本」行（有 `web_fetch` 用 `web_fetch`，否则 `curl -fsSL --max-time 8 <URL>`），按段比较与本文件的版本行（忽略括号日期）。**只有上游版本比本文件新（major/minor/patch 任一更高）时**，才在本轮回复**末尾**加一句提醒：`astrbot-plugin 模板 vX.Y.Z → 上游 vA.B.C，说「更新 AGENTS」可合并`。**已是最新一律不提**（不得写「已是最新」「已检查更新」之类结论——没提醒 = 无需动作），取不到（离线/无网/404）同样静默跳过。**不得因此中断任务，也不得自动改文件或提交**。**更新提醒里顺带一问（只在这一轮）**：本项目是上游 fork 时（`git remote -v` 有 `upstream` 远端，或 GitHub 上本仓库是 fork），在提醒后加一句：`要不要加上游 fork 版本检测（说「加上游检测」写进本文件；想先看结果就说「查上游」，现在就检测一次）？`。同意后加载 skill `agent-templates-fork-pr` 的「加上游检测」节写进本文件（离线兜底见 [agent-docs/upstream-fork.md](agent-docs/upstream-fork.md)）——加进去的检测与版本自检同一时机，**每会话一次**，有上游新提交才提醒。

---

## 1. 项目概览

基于 **AstrBot** 框架的跨平台消息转发插件（AGPL-3.0），用于在不同聊天平台（QQ、微信、Telegram、Discord 等）之间同步消息、桥接群聊。由 [Siaospeed/astrbot_plugin_msg_transfer](https://github.com/Siaospeed/astrbot_plugin_msg_transfer) 修改而来，作者 XTsat。

核心能力：通过「转发规则」把 A 会话的消息自动同步到 B 会话，支持来源信息标注、规则启停与备注、多源多目标规则、消息过滤、用户黑白名单（按发送者 UID）、转发冷却、发送队列、定时汇总（定时队列池：攒一批按周期合并成一条聊天记录）、内容类型筛选、@ 转发与昵称反查、媒体本地化转发、媒体下载代理三态；WebUI 另提供「转发面板」页面（`views/forward_panel/`）管理与追踪规则、发送队列、定时汇总池与最近转发记录。

最小依赖：AstrBot 4.x 运行时 + 纯 Python 标准库 + AstrBot API。文件清单与目录树见 [`agent-docs/structure.md`](agent-docs/structure.md)。

## 2. 目录结构与架构

两种架构风格的取舍、各层职责、新增常量与配置项的落点见 [`agent-docs/structure.md`](agent-docs/structure.md)。硬约束：依赖方向单向（`main.py → core → utils / domain`），`domain` 不依赖任何人。

本项目采用**分层多文件**：`main.py` 只放 `MsgForward(star.Star)`（指令方法、事件监听、生命周期），业务实现下沉到 `core/`，通用工具在 `utils/`，常量在 `domain/`；依赖方向 `main.py → core → utils / domain`，禁止反向。模块落点、相对 import 规则与测试导入方式见 [`agent-docs/structure.md`](agent-docs/structure.md) 的「本项目结构」。模块级函数清单、存储层、插件生命周期、核心数据流与已知设计细节见 [`agent-docs/architecture.md`](agent-docs/architecture.md)。

## 3. 技术栈与依赖

Python **3.12+**（AstrBot ≥ v4.14.7 的运行要求）。依赖只进 `requirements.txt`、复杂依赖惰性 import；禁止无关依赖，禁止把日志库写进 `requirements.txt`。**本项目无 `requirements.txt`**：全部依赖已由 AstrBot 运行时自带或按需惰性 import（`aiohttp` / `certifi` 仅在兜底媒体下载里惰性 import）。细则见 [`agent-docs/code.md`](agent-docs/code.md)。

## 4. 核心代码规范

硬规则（不可让步，细则见 [`agent-docs/code.md`](agent-docs/code.md)）：

- **日志唯一来源** `from astrbot.api import logger`：禁止 `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），禁止 `loguru` 等第三方日志库；日志必须带 `[astrbot_plugin_msg_forward_cc]` 前缀。**存量代码同样受检**：不因「历史遗留 / fork 带进来的旧写法」豁免，跑 `tools/sync-check.sh <项目路径>` 的「代码」栏，`❗日志存量` 即不合格。
- **类型**：函数签名全量注解；禁止 `Any`；禁止 `# type: ignore`。
- **并发**：禁止阻塞事件循环；渲染/计算重活走 `asyncio.to_thread` 或子进程。
- **视图**：页面对后端只走 bridge，禁止裸 `fetch` / `new EventSource`（沙箱 iframe 里必然 401）；切 tab 不得因滚动条出现 / 消失而横向跳动——所有 tab 共用一个滚动容器并写 `scrollbar-gutter: stable`；视图本身不放状态徽章——徽章只标外部服务的连接 / 同步状态。本项目视图在 `views/forward_panel/`，细则见 [`agent-docs/views.md`](agent-docs/views.md) 与 [`agent-docs/views-style.md`](agent-docs/views-style.md)。
- **错误**：外部 IO 必须 try/except 并记录日志；禁止静默吞异常、禁止空 `except: pass`。
- **生图自带中文字体**：插件自己画图时**不得假定系统里有中文字体**（精简镜像常缺，缺了 Pillow 会把汉字画成方块且不报错）；字体文件随插件放（如 `assets/fonts/`）并按绝对路径加载，加载失败记日志并回落。选哪款字体是**推荐、不强制**：体积敏感时优先精简子集字体（[TTF-Min](https://github.com/XTsat/TTF-Min)），已有可用字体不必换。
- **模型调用**：取 Provider 走「异步优先、同步回退」；`text_chat` 失败（超时 / 取不到模型 / 不支持图像）**禁止静默当作成功或放行**，必须显式报错或按配置降级；独立问答要隔离会话（`contexts=[]`）。细则见 [`agent-docs/llm.md`](agent-docs/llm.md)。
- **插件间调用**：跨插件只走 AstrBot 4.30.4+ 的服务接口（`@service_contract` / `ctx.service.provide` / `require` / `attach`），**禁止 import 其他插件目录**；用了就在 `astrbot_version` 写下限 `>=4.30.4`。细则见 [`agent-docs/plugin-services.md`](agent-docs/plugin-services.md)。
- **分层落点**：新增常量放 `domain/constants.py`，纯工具放 `utils/`，业务逻辑放 `core/`；`main.py` 只留指令方法与事件监听，其余方法一行委托（细则见 [`agent-docs/structure.md`](agent-docs/structure.md)）。

命名、类型细节、注释、错误处理与降级、并发写法、回复消息、权限、指令注册示例、配置读取模式：见 [`agent-docs/code.md`](agent-docs/code.md)（含「本项目补充规范」）；PR 描述另见 [`agent-docs/notes.md`](agent-docs/notes.md)。

## 5. 配置与数据文件

- `metadata.yaml` 的字段、`category` 市场分类、改动后的同步动作：见 [`agent-docs/metadata.md`](agent-docs/metadata.md)（含「本项目 metadata」）。
- `_conf_schema.json` 的字段格式、分组与折叠、默认值：见 [`agent-docs/config.md`](agent-docs/config.md)（含「本项目配置项」全表）。
- **schema 是扁平字典**：顶层 key 即配置项 key，禁止 `fields`/`schemaVersion` 之类自造外壳——套错外壳 = 一个配置项都不生成，也不报错。
- **用户数据只能落插件数据目录** `astrbot/data/plugin_data/msg_forward_cc/`（`StarTools.get_data_dir("msg_forward_cc")`）；**禁止写进插件自身目录**——更新/重装会覆盖插件目录，数据直接丢。
- 新增或修改配置项必须**三处同步**：`_conf_schema.json` + 代码读取 + README 配置表；配置改动后调用 `self.config.save_config()`。
- **`hint` 只写用户必须知道的事**：填这一项前非知道不可的就写全（占位符表、格式示例、取值后果都在这里，别让人去翻 README），不是非知道不可的原理、依据、变更历史一概删掉——长度跟着必要性走，不以字数论。
- 让用户选模型用 `_special: "select_provider"`，**留空 = 当前会话的对话模型**；解析见 [`agent-docs/llm.md`](agent-docs/llm.md)。
- 依赖新版才有的字段或能力（如 `views` 的 ChatUI target）时，必须在 `metadata.yaml` 的 `astrbot_version` 写下限——旧版对未知字段**静默忽略**，填了不生效且不报错。
- 依赖其他插件：在 `metadata.yaml` 的 `dependencies` 写小写 `author/name` 与带引号的 PEP 440 范围（4.30.4+）；必须依赖才写，可降级的走 `probe()` / `require(timeout=0)` 回落。细则见 [`agent-docs/plugin-services.md`](agent-docs/plugin-services.md)。
- **页面显示名**：独立插件页的侧边栏 / 悬停卡片 / 详情页标题只认 `metadata.yaml` 的 `views[].title`，**不声明就回落成页面目录名**；目录名不像给人看的名词时声明一条最小 `views`（`name` 必须等于目录名）。`title` 写插件名或它的短变体（去英文副名、去修饰词、截短或换核心词），不写成描述句，页面里有什么写 `description`。`views` 自 AstrBot 4.30.0 起才被读取，更早版本静默回落、页面与功能照常，属纯显示降级，不必因此抬高 `astrbot_version`。细则见 [`agent-docs/metadata.md`](agent-docs/metadata.md)。本项目已提供 `views/forward_panel/` 并在 `metadata.yaml` 声明 `views` 显示名「转发面板」；新增页面照此声明。
- **改分组 / 合并分组的硬约束**：AstrBot 在插件 `__init__` **之前**按 schema 裁剪配置，schema 里没声明的键会被丢弃并写回磁盘。改分组时必须先把旧键保留为 `invisible: true`（当前 `media` / `at` / `platform`、旧开关 `forward_native_relay` / `forward_card_auto_rebuild` / `forward_max_depth`、以及 `queue` 里平铺的 5 个 `digest_*` 即如此），启动时由 `_migrate_config_groups()` / `_migrate_forward_mode()` / `_migrate_forward_layers()` / `_migrate_digest_subgroup()` 搬到新位置；迁移判据是「旧值 ≠ 旧分组默认值 且 新分组仍是新分组默认值」。确认所有用户升级完毕后，才能在下个大版本删掉隐藏旧项。

## 6. 指令注册与命令清单

指令组 / 子命令 / 事件监听的注册示例、README 命令表格式：见 [`agent-docs/code.md`](agent-docs/code.md)。硬约束：**管理类命令必须加** `@filter.permission_type(filter.PermissionType.ADMIN)`。**LLM 工具不继承命令权限**：把功能注册成 `@filter.llm_tool` 时，写操作必须在函数体内自己 `event.is_admin()` 判权，细则见 [`agent-docs/llm-tools.md`](agent-docs/llm-tools.md)。

本项目顶层指令组为 `/mf`，除 `mf help` 外**全部命令均为 ADMIN 权限**；命令表、bindraw 解析、UMO 格式、主转发逻辑（`forward_message`）、过滤系统与内容类型筛选见 [`agent-docs/behavior.md`](agent-docs/behavior.md)。新增 / 修改命令时，`agent-docs/behavior.md` 命令表、`/mf help` 树与 README 命令表三处同步。

## 7. 文档维护规范（强制）

**未同步 `README.md` 与 `CHANGELOG.md` = 任务未完成。** 细则按主题外置，动手前读对应页：

| 你要做的事 | 先读 |
|---|---|
| 写 / 改 `CHANGELOG.md`（流程、写作硬标准、版本号时机、本项目现状） | [`agent-docs/changelog.md`](agent-docs/changelog.md) |
| CHANGELOG 分组格式、加粗、破坏性标记、老版本折叠 | [`agent-docs/changelog-format.md`](agent-docs/changelog-format.md) |
| 发版（版本段、版本号同步、老版本折叠、tag） | 加载 skill `agent-templates-release`；离线兜底 [`agent-docs/changelog.md`](agent-docs/changelog.md) |
| 写 / 改 `README.md`（写作视角、表头与四大板块、双语、本项目现状） | [`agent-docs/readme.md`](agent-docs/readme.md) |
| 写 / 改 `metadata.yaml`（`category` 分类等） | [`agent-docs/metadata.md`](agent-docs/metadata.md) |
| 写 / 改 `_conf_schema.json`（字段、分组折叠、本项目配置全表） | [`agent-docs/config.md`](agent-docs/config.md) |
| 写 / 改 `views/`（目录、bridge、后端接口、沙箱） | [`agent-docs/views.md`](agent-docs/views.md) |
| 视图样式与文案（布局、配色、徽章、滚动条、标题、i18n 文案） | [`agent-docs/views-style.md`](agent-docs/views-style.md) |
| 写代码（命名、日志、并发、指令、配置读取）、生图与中文字体 | [`agent-docs/code.md`](agent-docs/code.md) |
| 调用大模型 / Provider（取模型、text_chat、流式、多模态、失败语义） | [`agent-docs/llm.md`](agent-docs/llm.md) |
| 让模型调用插件功能（`@filter.llm_tool`、工具描述、权限、命名冲突） | [`agent-docs/llm-tools.md`](agent-docs/llm-tools.md) |
| 提供 / 调用插件间服务、声明插件依赖（AstrBot 4.30.4+） | [`agent-docs/plugin-services.md`](agent-docs/plugin-services.md) |
| 定目录结构、分层、新文件放哪 | [`agent-docs/structure.md`](agent-docs/structure.md) |
| 查模块级函数清单、核心数据流、已知设计细节 | [`agent-docs/architecture.md`](agent-docs/architecture.md) |
| 查命令表、主转发逻辑、过滤与内容类型 | [`agent-docs/behavior.md`](agent-docs/behavior.md) |
| 查平台兼容性实测结果 | [`agent-docs/platform-compatibility.md`](agent-docs/platform-compatibility.md) |
| 写 PR 描述 | [`agent-docs/notes.md`](agent-docs/notes.md) |
| 提交信息（type / scope / subject / 正文 / 粒度）、版本号与验证 | [`agent-docs/commit.md`](agent-docs/commit.md) |
| 加 / 查 上游 fork 版本检测（fork 判定、查上游新提交、写进项目的规则） | 加载 skill `agent-templates-fork-pr`；离线兜底 [`agent-docs/upstream-fork.md`](agent-docs/upstream-fork.md) |
| 定 fork 模式（跟随上游 / 自己维护）、向上游提 PR 的 PR 分支流程 | 加载 skill `agent-templates-fork-pr`；离线兜底 [`agent-docs/pr-flow.md`](agent-docs/pr-flow.md) |
| 收尾自查（每次改动 / 提交前 / 按需） | [`agent-docs/checklist.md`](agent-docs/checklist.md) |

> **CHANGELOG 硬标准（写在这里，不必翻页）**：每条必须能回答「使用者手上的版本到这个版本，他**感知到**什么不同」。出现类名/函数名/模块名、文件路径、源码后缀、缓存与并发策略、日志埋点、重构或依赖升级 = **不合规——格式再对也不合规**。纯内部改动不记入。**上一版用户没见过的行为改动只能记「新增」**——它下面的修复 / 变更只是这个新功能的组成部分，标成修复 / 变更 / 性能 = 不合规。逐条判据、正反例与 30 秒自检见 [`agent-docs/changelog.md`](agent-docs/changelog.md) 的「写作硬标准」。

**本项目文档现状**：README 只有中文版（`README_en.md` 未建立）；AGPL-3.0 的 `LICENSE` 与 README 许可证说明按派生关系保留（上游「README 不写许可证」不适用）；CHANGELOG 存量条目为早期扁平式，新增条目按分组式书写；提供 WebUI 转发面板（`views/forward_panel/`，`metadata.yaml` 的 `views` + `.astrbot-plugin/i18n` 标题）。

**多会话并行**：改 `CHANGELOG.md` / `README.md` 这类共享文件前必须先读取当前内容，只做定位式追加，**严禁整文件覆盖**（会盖掉他人条目）。完整协议见 [`agent-docs/changelog.md`](agent-docs/changelog.md) 的「多会话并行开发」节——**该文件缺失时本句只是残缺提醒，协议本身失效**（上表任一文件缺失同理，`agent-docs/` 须整个带走）。

## 8. 提交与发布流程

- **功能完整做完就主动展示提交方案**：任务目标全部达成、验证命令跑通、README / CHANGELOG 已同步、改动可单独描述与回滚时，**不等用户先开口**：待提交文件清单 + `git diff --stat` + **2–3 个候选提交标题**（注明侧重并标出推荐项）。
- **功能未完整就不提提交**：中间态、验证未过、有未完成子项或待用户拍板取舍时，只汇报进度与下一步，不提示提交、也不问「要不要提交」；禁止用「需要提交的话告诉我，我给候选提交标题」被动等待。判定口径见 [`agent-docs/commit.md`](agent-docs/commit.md)「何时展示提交方案」。
- **用户选定标题（或自拟并确认）后才 commit**；**禁止自动推送**：commit 后停手汇报，不得顺势 push；推送须复述用户本轮原话、展示待推提交（hash + 标题）与目标分支/tag，取得本轮确认后才推；授权一次性，不延续（确认 commit ≠ 授权 push）。
- **版本号只在准备发布时递增**：日常提交不碰 `metadata.yaml` 的 `version`；用户说「发版」「打 tag」时加载 skill `agent-templates-release` 执行（版本段、版本号同步、老版本折叠、tag；离线兜底见 [`agent-docs/changelog.md`](agent-docs/changelog.md)）；一次发版汇总多个提交后才确认版本号，并把 README 徽章、i18n 等辅助位置同步到同一新号。
- **fork 项目先定 fork 模式**：目标是上游 fork（`git remote -v` 有 `upstream` 远端，或 GitHub 上本仓库是 fork）时，**首次提交前**加载 skill `agent-templates-fork-pr` 定「跟随上游 / 自己维护」并写进本文件（判定不出先按跟随）；分支模型、提 PR 与自查见该 skill（离线兜底 [agent-docs/pr-flow.md](agent-docs/pr-flow.md)）。
- **测试默认不写**：不主动新建测试文件、不为每次改动补测试、不把测试当提交门槛——只有用户明确要求「写测试 / 加单测」时才写。**禁止为「防止某实现被改回去」写测试**锁死内部细节（函数名、日志字符串、私有结构），那会让正常重构变红；验证靠 `python -c "import main"` 与格式检查跑通，不靠断言实现。本项目已有离线测试（`./run_tests.sh`，容器内 pytest）属于既有资产：改动后跑它是验证手段，但**不因改动顺手新增/改写用例**（除非用户要求）。
- 提交信息的内容标准（各 type 用法、scope、subject 长度、正文与 footer、提交粒度、正反例）、SemVer 档位与提交前验证命令见 [`agent-docs/commit.md`](agent-docs/commit.md)（含「本项目验证命令」）。

## 9. 最终检查清单

三档清单（每次改动完成时 / 提交前 / 按需）见 [`agent-docs/checklist.md`](agent-docs/checklist.md)（含「本项目检查清单」）。每次收尾至少自查三条：日志来源只有 `astrbot.api`、README 与 CHANGELOG 已同步、`cd .. && python -c "import astrbot_plugin_msg_forward_cc.main"` 无报错（插件按包导入，不能在插件目录里 `import main`）；有测试改动时 `./run_tests.sh` 全绿。
