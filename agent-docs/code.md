# 代码规范

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：技术栈与依赖、插件骨架、命名、类型、注释、日志、错误处理、并发、回复与权限，以及指令注册与配置读取的写法。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 技术栈与依赖

- **Python 3.12+**（AstrBot ≥ v4.14.7 的运行要求；更早的 4.x 曾是 3.10，现版本已不支持）
- **AstrBot API**：`astrbot.api.star`（Context, Star, register, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）
- **依赖管理**：`requirements.txt` 中声明，复杂依赖优先 **惰性 import**（在方法内 import，避免启动时强制加载）
- **禁止引入**：不引入与原功能无关的依赖；非必要不新增 `requirements.txt` 声明
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由与分层项目的写法见下文「日志」
- AstrBot 运行时已自带的依赖（如 `aiohttp`、`certifi`）可在惰性 import 中引用，import 失败时优雅降级

## 插件骨架

最小骨架见 `scaffold/main.py.template`（复制即用）。要点：

- 入口是 `Star` 子类，用 `@register(PLUGIN_NAME, 作者, 描述, 版本)` 注册；`__init__` 收 `Context` 与 `AstrBotConfig`。
- 命令用 `@filter.command_group` / `@xxx_group.command` 注册；管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`。
- `@register` 的版本参数**不是版本源**——插件版本以 `metadata.yaml` 的 `version` 为准（见 [`changelog.md`](changelog.md)）。

## 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`DEFAULT_TIMEOUT`、`MAX_CONCURRENCY`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_rebuild_media_component`） |
| Web API 方法 | `api_` 前缀 |
| 命令方法 | `cmd_` 前缀 |
| 类名 | `PascalCase`（`MsgForward`、`ModelStatusPlugin`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

## 类型与语法

- Python 3.12+ 现代联合类型写法（`dict \| None`、`list[dict]`、`tuple[str, str]`）
- 函数签名**必须完整类型注解**（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 禁止 `Any` 作为类型注解（除非调用方签名强制要求）
- 禁止 `# type: ignore`（无理由的类型作弊）

## 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置超时时间为30秒`（代码已写 `timeout = 30`）
  - 好：`# 30秒超时，因为上游API的SLA承诺P99为25秒`
- **禁止残留 intermediate attempts**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- **不按列宽折行**：一句话写一行，不为 79/88/100 列硬折——`ruff format` 不重排注释、默认 lint 也不查 E501，硬折只会把限定从句切到下一行，读上半句容易把前提当结论。软上限 **200 字符**，超过才折，只折在 `。；，` 之后，不拆术语与引号内的串。
  - ❌ `# ... target_id 仍是` + 下一行 `# 真实群号/QQ, 不能当作 group_openid 使用`
  - ✅ `# ... target_id 仍是真实群号/QQ，不能当作 group_openid 使用`
- **多行只按语义拆**：多个并列事实拆成多行分点，每行一个完整语义单元；**禁止句子中途断行、由下一行补完**。自查：下一行以连接词或补语开头接着上句说 = 不合格。
- **注释有长度上限**：行内 `#` 连续块 ≤ **4 行**；方法 docstring 首行一句话摘要、正文（不含 `Args`/`Returns`）≤ **3 行**、整块 ≤ **8 行**。判据「删掉后半段还影响理解吗」——不影响就删。
- **设计论证不进代码**：上游实现与长篇推演压成一句结论，完整论证写进 PR 描述（[`notes.md`](notes.md)）或项目文档；docstring 只写用途、参数、返回与调用方须知。
- 方法级 docstring 用中文说明用途/参数/返回（`_` 开头且用途明显的私有方法可省）
- 代码分区用 `# ---- 分区名 ----` 分隔条（分层后按模块划分，不再在单文件内堆分区）

## 日志

- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），**禁止** `loguru` 等第三方库——它按调用位置路由到 `astrbot.plugin.<插件名>`，自建 logger 会让插件详情页的独立日志等级与筛选失效。
- **存量同样受检**：老代码、fork 带进来的代码没有豁免。`tools/sync-check.sh <项目路径>` 会扫全仓 `.py`（跳过 `.git`、`__pycache__`、`venv`/`.venv`、`node_modules`、`site-packages`、`build`/`dist`），要求至少一处 `from astrbot.api import logger`，且全仓没有 `import logging` / `logging.getLogger(` / `loguru`；输出「代码」栏为 `❗日志存量` 即不合格，与版本落后无关。改到哪一段就迁哪一段，直到该栏变 ✅。
- **要脱离 AstrBot 单测的层**：留一个可注入出口（如 `core/logger.py` 的 `get_logger()`/`set_logger()`），由 `main.py` 在 `initialize()` 注入，未注入时写 stderr 兜底。这条规则靠 `tools/sync-check.sh` 的「代码」栏巡检守住，**不写测试**去锁。
- 统一 `logger.info/warning/error`，**必须带 `[{PLUGIN_NAME}]` 前缀**
- 错误信息带 emoji 前缀（`❌`、`⚠️`）
- 精确捕获异常类型（`asyncio.TimeoutError`），禁止空 `except: pass`（除非注释说明理由）
- 异常分类记录：ValueError = 非法参数，OSError = 文件/IO 错误；单规则失败不影响其它规则

## 错误处理与防御性编程

- 面对不规范的输入必须优雅 fallback（参考 `_get_safe_plugin_info` 风格）
- 外部 IO 必须 try/except 并记录日志，**不允许静默吞异常**
- 配置值防御式校验：`max(1, int(...))`、`(TypeError, ValueError)` → 默认值
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本

## 并发

- 异步方法使用 `async/await`，**禁止阻塞事件循环**
- 并发限制用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，`finally` 中取消未完成任务
- 渲染/计算重活必须走 `asyncio.to_thread` 或子进程
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

## 生图与中文字体

插件自己画图（Pillow / matplotlib / 本地渲染成图片再发送）时：

- **不得假定系统里有中文字体**：官方镜像与精简容器常常没有中文字体，缺字体时 Pillow 会把汉字画成方块且**不报错**，只在用户那边看到豆腐块。字体文件必须**随插件走**（如 `assets/fonts/`），用 `ImageFont.truetype(<插件内绝对路径>)` 加载；不要写死 `/usr/share/fonts/...` 这类宿主机路径（容器里通常不存在），也不要靠 `fc-list` 能查到某款字体。
- **加载失败要可诊断**：`truetype` 用 try/except 包住，记 `logger.warning` 后回落 `ImageFont.load_default()`——图能出、日志能看出是字体问题，不因缺字体直接抛异常。
- **优先推荐精简中文字体，不强制**：体积敏感时优先用 [TTF-Min](https://github.com/XTsat/TTF-Min)，它把思源黑体 / 思源宋体 / 更纱黑体 / 阿里巴巴普惠体按《通用规范汉字表》（8105 字 + 常用英文与标点）子集化，体积为原字体的 15%~25%（思源黑体 19 MB → 4.7 MB，最小的阿里巴巴普惠体 Regular OTF 约 1.9 MB）。**已有可用中文字体的项目不必替换**，只要不出现豆腐块即可。
- **知道精简字体的边界**：不含 8105 字表外的生僻字（部分人名、地名用字）、繁体、日文假名与 emoji。用户内容可能出现这些字符时改用完整字体，或在 README 写明不支持范围。
- **许可证随字体一起带走**：分发字体时把原字体 LICENSE 放到同一目录（思源黑体 / 思源宋体 / 更纱黑体为 SIL OFL 1.1），README 注明字体名称、来源与许可证；阿里巴巴普惠体体积最小，但再分发条款须按官方授权页核对后再打包。
- **字体路径可配置**：提供「字体文件路径」配置项，默认指向内置字体（留空 = 用内置），用户想换字体不必改代码；路径不存在时按上面的方式记日志并回落。

## 回复消息

- 统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格

## 权限控制

- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`

## 指令注册

```python
@filter.command_group("pfx")           # 指令前缀 /pfx
def pfx_group(self) -> None:
    pass

@pfx_group.command("sub")              # 子命令 /pfx sub
@filter.permission_type(filter.PermissionType.ADMIN)
async def cmd_sub(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    yield event.plain_result("结果")
```

## 事件监听

```python
@filter.event_message_type(filter.EventMessageType.ALL)
async def on_message(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    # 处理全部消息（若不 yield，则标注 -> None）
    pass
```

## 命令表格式（README 中呈现）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/pfx help` | 全部 | 显示帮助 |
| `/pfx sub` | 管理员 | 子功能说明 |
| `/pfx sub <参数>` | 管理员 | 带参说明 |

## 配置读取模式

```python
DEFAULT_SETTINGS = {
    "timeout": 30,
    "max_retries": 3,
}

# 合并：只保留已知字段，丢弃未知字段
settings = {k: self.config.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
```

---

## 本项目补充规范

### 类型与语法

- Python 3.12+ 现代联合类型写法（`str | None`、`list[dict]`、`tuple[str, str]`）
- 函数签名完整类型注解（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 现有历史代码部分命令方法未标注返回类型（现状差距）；**新增/修改代码严格执行完整注解，不主动大规模重构旧代码**
- 不 yield 的事件监听方法标注 `-> None`；`AsyncGenerator[MessageEventResult, None]` 只用于真正 yield 的命令 / 事件处理方法
- 禁止 `Any` 作为类型注解（调用方签名强制要求时除外），禁止 `# type: ignore`
- `@register` 传入的版本号、README 版本徽章、i18n 版本文案**都不是版本源**；需要「插件版本」时一律以 `metadata.yaml` 的 `version` 为准（发布时同步，见 7.1）

### 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`_MIME_EXT_MAP`、`_DEFAULT_MEDIA_EXT`、`_QQ_TARGET_PLATFORMS`） |
| 模块级工具函数 | `snake_case`，下划线前缀区分内部实现（`_download_url_to_local`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_should_forward`） |
| Web API 方法 | `api_` 前缀（本插件无 Web API，未来加 `register_web_api` 处理器时遵循） |
| 命令方法 | `cmd_` 前缀（`cmd_bindraw`、`cmd_queue_status`） |
| 类名 | `PascalCase`（`MsgForward`、`MsgForwardStore`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

### 注释与日志

- 注释只写 non-obvious reason；docstring 用中文说明用途/参数/返回（私有方法用途明显可省略）；禁止残留被注释掉的旧代码与调试输出
- 代码分区用 `# ---- 分区名 ----` 分隔条（分层后按模块划分，不再在单文件内堆分区）
- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库 logging」这类降级分支），也**禁止** `loguru` 等第三方日志库——AstrBot 官方插件文档原文是「请务必使用 `from astrbot.api import logger` 来获取日志对象，而不是使用 `logging` 模块」。`astrbot.api.logger` 按**调用位置**路由到本插件专属 logger（`astrbot.plugin.<插件名>`），插件内任意模块直接 import 即自动归属，无需自建或层层传递；自建 logger 的名字对不上这条链路，日志没有插件归属、插件详情页的独立日志等级与面板按插件筛选都不生效
- 日志统一 `logger.info/error/warning`，错误信息带 ❌/⚠️ emoji 前缀；分类记录（ValueError = 非法参数/非法 session，OSError = 文件/IO 错误）；单规则失败不影响其他规则；禁止空 `except: pass`（除非注释说明理由）
- **新增 / 修改的日志必须带 `[astrbot_plugin_msg_forward_cc]` 前缀**（对齐远端模板）；历史日志未带前缀，不强制回改
- 精确捕获异常类型（`asyncio.TimeoutError`、`OSError`、`ValueError` 等）；确需 `except Exception` 兜底时在注释里写明理由（历史代码已有此写法，不强制回改）
- **可脱离 AstrBot 单测的层**（本项目已分层，但各层仍直接 `from astrbot.api import logger`；若要脱机单测 `core/`：留一个可注入的 logger 出口（如 `core/logger.py` 的 `get_logger()` / `set_logger()`），由 `main.py` 在 `initialize()` 注入，未注入时写 stderr 兜底；并用一条 AST 测试守住「全仓无 `import logging` / `loguru`」

### 错误处理与防御性编程

- 面对不规范输入必须优雅 fallback：配置值防御式校验（`max(1, int(...))`、`(TypeError, ValueError)` → 默认值/降级）
- 外部 IO 必须 try/except 并记录日志，不允许静默吞异常
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本（媒体下载失败 → `Plain` 占位）

### 并发

- 异步方法使用 `async/await`，禁止阻塞事件循环
- 后台任务用 `asyncio.create_task`（队列 worker、定期清理），`terminate()` 中取消
- 队列用 `asyncio.Queue`；冷却表/积压计数为纯内存 dict，无跨线程访问
- 新增代码里的阻塞型 / CPU 密集操作（图片处理、大 payload 编解码、批量文件写入）走 `asyncio.to_thread`，禁止在事件循环里同步阻塞（历史的小文件同步写入不强制回改）
- 需要限制并发时用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，并在 `finally` 中取消未完成任务
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

### 回复消息与权限

- 回复消息统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格
- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`；本项目除 `help` 外**全部命令均为 ADMIN 权限**（v0.4.7 起）

### 配置文件操作

- 配置文件改动后必须调用 `self.config.save_config()`
- 数据文件写操作走 `save_json`（原子写入），不在业务代码里直接 `open().write()`

### WebUI 视图（`views/`）

本项目提供 `views/forward_panel/`（WebUI 转发面板），后端接口与操作分发放 `core/panel.py`，页面约束全文见 [`views.md`](views.md)。关键约束：
- 目录 `views/<view>/index.html` 是唯一入口，不新建 `pages/`（旧兼容别名）；新增 / 删除视图或改路由后需重载插件，只改静态资源刷新视图即可
- 前端零构建（原生 ES module + 自己的 CSS），通信只走 `window.AstrBotPluginView ?? window.AstrBotPluginPage` bridge，**禁止裸 `fetch` / `new EventSource`**（沙箱 iframe 拿不到 Dashboard 会话，必然 401）；拿不到 bridge 要短轮询等待并抛中文兜底提示；初始化先 `await bridge.ready()`
- 后端用 `context.register_web_api(f"/{PLUGIN_NAME}/<action>", ...)`，路由带插件名前缀、视图侧 endpoint 不带；处理器内惰性 import `astrbot.api.web`，旧版 AstrBot 没有 `register_web_api` 时用 `getattr` 判空、记日志后跳过，不能让插件加载失败
- 服务端自己校验入参（编号范围、UMO 形态、备注长度、动作白名单），视图数据一律不可信；写配置后调用 `save_config()`
- 沙箱没有 `allow-same-origin` / `allow-popups` / `allow-modals`：不能用 `localStorage` / `cookie` / `window.open` / `target="_blank"`，也不能用 `window.confirm` / `prompt`（确认与输入用页面自建弹窗）
- 外部字符串进 DOM 前一律 `escapeHtml`；轮询时用请求序号丢弃过期响应（连续输入搜索的场景）
- 结构色跟宿主 `--astrbot-color-*`，功能状态色定在 `--view-*` 并给 `[data-theme="dark"]` 一套；标题 / 描述写 `metadata.yaml` 的 `views` 与 `.astrbot-plugin/i18n/<locale>.json` 的 `views.<view_name>.*`
- 实现前先通读 [`views.md`](views.md) 全文（bridge 就绪时机、沙箱限制、自检清单）

### 技术栈（本项目口径）

- **Python 3.12+**（AstrBot ≥ v4.14.7 的运行要求），现代联合类型写法（`dict | None`、`list[dict]`）。
- **AstrBot API**：`astrbot.api.star`（star, Context, Star, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）、`astrbot.core.message.components`（At, Plain, Image, Record, Video, File, Face, Forward, Json, Node, Nodes）、`astrbot.core.message.message_event_result`（MessageEventResult）。
- **依赖管理**：不引入新依赖，纯标准库（json/re/secrets/time/pathlib/string/tempfile/ssl/socket/urllib）+ AstrBot API；`aiohttp` / `certifi` 在 `_download_url_to_local` 内惰性 import（AstrBot 运行时已自带，仅用于兜底媒体下载，import 失败时降级为占位文本，不影响其余功能）；`astrbot.core.astrbot_config` / `astrbot.core.file_token_service` 在文件服务函数内惰性 import。
- **禁止引入**：不引入与原功能无关的依赖，非必要不新增 `requirements.txt`（本项目无 `requirements.txt`）。

### 指令组约定

顶层命令组 `@filter.command_group("mf")`，嵌套子组 `@mf.group("queue")`，命令 `@mf.command("xxx")` / `@queue.command("xxx")`；除 `mf help` 外全部命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`。命令表见 [`behavior.md`](behavior.md)。
