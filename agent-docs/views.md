# 插件可视化视图（views/）

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：WebUI 视图的目录结构、bridge 通信、后端接口、沙箱限制与错误兜底（布局、配色、徽章、标题等样式与文案见 [`views-style.md`](views-style.md)）。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 什么时候做视图

表单复杂、需要状态面板 / 日志 / 文件上传下载 / SSE 实时流 / 图表时做（`views/`）；只是让用户填几个配置项，就用 `_conf_schema.json`，不要为了好看写页面。

### 目录与启用
- `views/<view_name>/index.html` 是唯一入口，没有 `index.html` 的目录会被忽略；`view_name` 用简单目录名（`panel`、`settings`），不要 `.`、`..`、点开头或含 `/`、`\`。
- **页面被发现不需要声明**：把 `views/<view_name>/` 放好就会被自动发现为**独立插件页面**（默认 `target: plugin_page`）——`views` 不是「让页面生效」的开关。旧 `pages/` 目录仅作兼容别名，新项目一律用 `views/`。新增/删除视图目录后要**重载插件**；只改静态资源刷新视图即可。
- **WebUI 显示名要显式钉住**：侧边栏、悬停卡片与详情页标题只认 `metadata.yaml` 的 `views[].title`，**不声明就回落成页面目录名**；`name` 必须等于页面目录名。声明形态、i18n 覆盖、生效版本门槛与 `astrbot_version` 取舍见 [`metadata.md`](metadata.md) 的「views 与页面显示名」。
- **其余能力越出默认范围时才声明**（漏写 = 静默不生效）：
  - 要把视图挂到 ChatUI 消息卡片或右侧工作台：`target: chat_message` / `chat_workbench` / `chat_workbench_with_launcher`（不声明就只会是独立页面，永远进不了聊天消息）；
  - 要允许视图提交交互动作：`actions: [...]` 动作白名单（**独立页面不要声明**，声明了加载直接报错）；
  - 要指定契约版本：`version`（默认 `1`）。

  声明形态（`name` 匹配 `^[a-zA-Z0-9_-]+$` 且插件内唯一，入口固定 `views/<name>/index.html`，不声明 `entry`）：

  ```yaml
  views:
    - name: dashboard
      title: 内存观测
      description: 系统、容器、插件与进程的内存占用
  ```

  要挂工作台再加 `target: chat_workbench_with_launcher`。
- 前端**零构建**：原生 ES module + 自己的 CSS，不引入打包器、npm 依赖与第三方 UI 框架。
- **`views/` 与 `pages/` 同时存在时只认 `views/`**：把旧页面从 `pages/` 迁到 `views/` 时整目录搬过去，别两处各留一份。

### 通信只走 bridge
- 页面拿到的是 `window.AstrBotPluginView`（别名 `AstrBotPluginPage`），可用：`ready()`、`getContext()`、`getLocale()`、`getI18n()`、`t(key, fallback)`、`onContext(handler)`、`apiGet(ep, params)`、`apiPost(ep, body)`、`upload(ep, file)`、`download(ep, params, filename)`、`subscribeSSE(ep, handlers, params)`、`unsubscribeSSE(id)`。
- **禁止裸 `fetch` / `new EventSource`**：视图跑在沙箱 iframe 里，拿不到 Dashboard 会话与 token，`EventSource` 也带不了鉴权头（必然 401）。
- **bridge 何时就绪**：AstrBot 把 SDK 的 `<script>` 注在 `</body>` 之前，也就是**晚于页面里所有内联/同步脚本、早于外部 `type="module"` 脚本**。所以：常规写法用外部 module 脚本；页面首屏就得用 bridge 时，在 `<head>` 里显式写 `<script src="/api/plugin/page/bridge-sdk.js"></script>`。**别在内联脚本里同步读 `window.AstrBotPluginView`**，那一刻它还不存在。
- **取不到 bridge 要有兜底**：不要直接 `window.AstrBotPluginView.apiGet(...)`（undefined 会抛裸错）。用 `window.AstrBotPluginView ?? window.AstrBotPluginPage` 取，取不到时：短轮询等一会儿（例如 20 次 × 100ms）或直接抛一句中文提示「请从 AstrBot 插件详情页打开本视图」。
- 初始化先 `await bridge.ready()` 再渲染；语言/主题变化用 `onContext()` 重新渲染，并在 `beforeunload` 里取消监听与 `unsubscribeSSE`。

### 后端接口
- `context.register_web_api(f"/{PLUGIN_NAME}/<action>", handler, ["GET"], "接口描述")`，路由**必须带插件名前缀**；视图侧 endpoint 不带前缀（`apiGet("stats")`）。动态段用 `<item_id>`、`<path:name>`，以关键字参数传给 handler。
- handler 用 `astrbot.api.web` 的 `request` / `json_response` / `error_response` / `file_response` / `stream_response`，不要向业务代码暴露 FastAPI/Quart 原生对象；`request` 只在 handler 执行期间可用，`request.query.get(...)`、`await request.json(default={})`、`await request.files()` 读取入参。
- 视图专用接口直接返回业务 JSON；需要报错用 `error_response(msg, status_code=400)`（bridge 会 reject）。返回 `{status:"ok",data}` 时 bridge 自动解包成 `data`，别依赖这个兼容行为。
- SSE：后端 `stream_response()`，每帧以 `\n\n` 结尾；视图侧 `subscribeSSE` 接收，超时/断线由 bridge 管理。
- 后端仍要校验视图传来的路径、文件名、数值范围（视图侧数据一律不可信）；落盘用 `get_astrbot_plugin_data_path()` 下的插件数据目录并重命名文件。
- **上传大小自己限**：Dashboard 只对自家聊天上传路由限制体积，插件扩展路由没有统一上限；`upload()` 单文件、字段名固定 `file`，后端要自己按 `upload.content_length` 或 `save_upload_stream(..., max_bytes=...)` 卡一道，再决定报错文案。

### 沙箱限制（写页面之前先认清，别事后返工）
视图由 Dashboard 以 `<iframe sandbox="allow-scripts allow-forms allow-downloads">` 加载，响应头带 `X-Frame-Options: SAMEORIGIN`、`Content-Security-Policy: object-src 'none'; base-uri 'self'`。由此：

- **没有 `allow-same-origin`** → 页面是不透明源：`localStorage` / `sessionStorage` / `indexedDB` / `document.cookie` 一律不可用。页面状态只能放内存或后端；刷新即丢。
- **没有 `allow-popups`** → `window.open()`、`<a target="_blank">` 一律被拦。别设计「新标签页打开」：要在别处使用的链接就复制文本、要走下载就用 `bridge.download()`。
- **不要拿嵌套 `<iframe>` 当主界面**：外层已是受限沙箱，内嵌页面继承同样的限制，目标站还可能用 `X-Frame-Options: DENY` / `frame-ancestors` 直接拒载；需要外部页面时让用户自己开浏览器，或把那个能力做成插件后端接口。
- **不能访问父窗口 DOM / Dashboard 存储**（跨源，`window.parent.*` 会直接抛错，父页面只能经 bridge 与你通信）；`object-src 'none'` 表示别用 `<object>`/`<embed>`，`base-uri 'self'` 表示别用 `<base>` 指外部。
- 页面内容 URL 由 Dashboard 下发（带一次性路径令牌），**不要手动拼内容 URL、不要自己加 `asset_token`、不要用 `..` 跳目录**；SPA 用 hash routing（history routing 刷新时要求该路径真有文件）。

### 样式与文案
- 布局与宽度、配色与暗色、徽章、切 tab 与滚动条、标题 / i18n 文案、HTML 转义：见 [`views-style.md`](views-style.md)。

## 自检

视图没出现 → 检查 `views/<view>/index.html` 是否存在、插件是否启用；侧边栏入口显示成目录名 → 没声明 `views.title` 也没配 i18n 标题；只在聊天消息/工作台里看不到 → 是不是漏了 metadata 的 `views` 声明；bridge 未定义 → 脚本是否外部 module 且在 SDK 之后；接口 404 → 注册路由是否带插件名前缀、endpoint 是否多写了 `/` 或 query；上传为空 → 字段名必须是 `file`；SSE 401 → 是否绕过了 `bridge.subscribeSSE`。

---

## 本项目

- 本项目提供 **WebUI 转发面板**：`views/forward_panel/`（`index.html` / `app.js` / `style.css` / `logo.png`），独立插件页面，`metadata.yaml` 已声明 `views[].title = 跨平台消息转发`（与插件 `display_name` 同名；页面顶部标题也取宿主下发的 `displayName`，两处始终一致），`.astrbot-plugin/i18n/{zh-CN,en-US}.json` 有对应 `views.forward_panel.title` / `description`。顶部左上角的品牌图标用页面目录内的 `logo.png`（`./logo.png` 相对路径，随视图一起被宿主按页面根目录鉴权下发；不引用插件根目录或外部 URL）。不新建 `pages/`。
- 面板分五个标签页：**节点图**（规则的完整管理入口：新建 / 复制 / 删除 / 上移下移、编辑单条规则配置、拖动节点 / 改来源；白板缩放平移）、**发送队列**（状态、暂停 / 恢复、发送队首一条 `queue_send_one` / 全部发送 `queue_flush` / 清空 `queue_clear`；积压按规则分组，每条可删除、可拖动排序）、**定时汇总**（汇总池、单独立即发送 `digest_flush_pool` / 全部发送 `digest_flush` / 清空 `digest_clear`；池内每条消息可删除、可拖动排序）、**转发记录**（记录中心：左侧 `#record-list` 时间列表按状态筛选 / 关键词搜索，点击选中后右侧 `#record-detail` 显示详情；`panel/records` 的 `content_types` 由消息摘要占位符与媒体线索推断，前端在详情里显示命中的内容类型；「清空」只在当前筛选内清空，`records_clear` 带 `status`；`#record-merge-pools` 开关「按汇总池合并」通过 `ui_prefs_update` 存 `records_merge_pools`，打开后前端把同一 `pool_key` 的 `status=pooled` / `via=digest` 记录合并为一条「汇总池」大记录，把同一 `digest_batch` 的合并发送记录（旧数据按同池 + 相同本批说明 + 3 秒内时间窗）归为一条「合并批次」大记录，右侧 `.record-pool-list` 展示池内 / 批次内全部消息与汇总结果；记录带 `forward_preview` 时按原始节点顺序在 `.record-chat-preview` 里逐条渲染 `.record-chat-node`（发送者 + 文字 + 该消息的 `.record-chat-media` 媒体行），同一消息媒体横向排列、不同消息分开；`media` 下标对齐记录 `media` 列表，已挂在消息里的媒体不再在底部重复（`record_chat_preview` 默认开））、**全局设置**（与单条规则无关的全局默认与总开关：左侧 `.settings-side` / `#settings-tabs` 分类导航显示每类字段数、点击滚动到对应分组，右侧 `.settings-main` 顶部标题与保存按钮、下方 `#settings-groups` 滚动展示全部设置分组；开关用 `.setting-switch`，字段说明收进字段名旁 `.field-help`「?」图标（悬浮 / 聚焦时由 `#field-tooltip` 显示），节点图与队列 / 汇总的内联设置也复用同一套 `data-tip` 气泡；hint 含 `{变量}` 的文本字段下方自动列出 `.setting-var-chip` 快捷插入按钮（按钮内为变量名与含义，悬停走 `data-tip` 气泡），点击在光标处插入对应占位符并触发未保存提示；`default_template` 字段在值为空时把内置默认格式填进输入框（用 `data-empty-default` + `data-default-template` 标记，未改动直接保存仍回传空值）；旁边的 `.setting-var-test`「测试」按钮调用 `template_preview` 用示例数据实际替换当前模板，结果展示在 `.setting-preview` 预览块里（含默认文案 / `off` 说明 / 错误提示）；有未保存修改时显示文字提示；保存走 `settings_update`）。面板铺满整个页面、不设最大宽度：宽屏（≥960px）把品牌与五个标签页排在左侧固定边栏，窄屏收成顶部横排（切标签不改变页面宽度）；发送队列与定时汇总的消息区是聊天客户端布局：左侧联系人列表（队列按规则分组、汇总按汇总池，`#queue-entries` / `#digest-pools` 内 `.chat-shell`，联系人只显示会话名与条数、悬停看完整规则与来源 / 目标）点击切换当前会话，右侧只显示当前会话的消息、来源 / 目标与操作（队列间隔显示在对话顶部标题行，每条消息只显示约还有几秒；汇总的来源 → 目标在标题行显示、悬停看完整 UMO）；待发消息与汇总池消息以聊天气泡完整展示消息原文并保留换行，超过 160 字或 4 行的长消息用 `.text-collapse` 折叠为 4 行，下方 `.text-toggle-btn`（`data-text-toggle`）点一下「展开全文」/「收起」，展开状态记在前端 `state.expandedText`（轮询重渲染后保持）；标题右侧按钮切换气泡靠左 / 靠右（`ui_prefs_update` 存 `chat_side`，从 `panel/state` 的 `ui.chat_side` 恢复，默认靠左）；节点图工具栏的 `#panel-mode-switch` 切换精简 / 复杂模式（`body[data-panel-mode]`，只作用于节点编辑卡片）：精简模式隐藏带 `.advanced-only` 的字段，复杂模式全部显示；全局设置页始终可用。原「规则」列表页已移除，其能力全部并入节点图。
- 拖动排序用原生 HTML5 Drag & Drop：队列待发与汇总池的消息整条可拖（`draggable="true"` 在消息行上，按按钮不触发拖动），节点图来源规则仍从 `.drag-handle` 把手开始；只在同一个规则队列桶 / 同一个汇总池内重排；落点后把完整 uid 顺序提交给后端校验，取消则重渲染回状态快照。沙箱里没有 `localStorage`，拖动状态只在前端内存，不持久化。
- 节点图用白板式固定视口：内容装在 `#graph-viewport` 里，靠 `transform: translate(tx,ty) scale(k)` 实现滚轮缩放（0.12–2.4 倍，以光标为锚点）与左键拖空白平移（`touch-action: none`，指针拖动）；默认（未手动缩放/平移前）每次渲染按画布大小自动缩放到能容纳全部节点并居中显示（边距 12px、居中额外最多 16px，出口规则 ≥3 条的组按两列排布，缩放上限 100%、下限 0.12），双击画布空白处可重新适应，用户手动缩放/平移或拖动节点后不再自动改动视图；位移取整、缩放保留 4 位小数并去掉 `will-change` 以保持文字清晰，背景点阵随缩放/平移同步移动；节点与 `<path>` 贝塞尔连线都在白板内容坐标系里（节点绝对定位，连线按节点尺寸与位置实时计算），拖动节点时位移按当前缩放折算；节点拖动/选中用 Pointer Events，位置只存前端内存（`state.graphPositions`），缩放平移也存在前端内存（`state.graphView`，刷新恢复 100% / 原点）；把出口节点拖到另一个来源节点上会弹确认后调 `rule_set_source` 改来源；点击节点在节点旁边弹出悬浮编辑面板（绝对定位于画布内、跟着画布滚动，位置按节点位置左右/上下翻转避让）修改规则（`rule_quick_update`：来源 / 目标（`sources` / `targets`，多行 UMO，面板「会话」区 `#graph-sources` / `#graph-targets`，旁边复用会话选择器）、内容类型、转发方式 / 池子（含未进池内容发送间隔 `digest_unpooled_interval_seconds`）、冷却 / 队列上限 / 过滤与名单 / 汇总设置 / 媒体与高级 @ / 代理、启停、隐藏来源头；也可拖动节点改来源；顶部规则名字 `#graph-rule-title` 是 `contenteditable`，失焦后走 `rule_remark` 改备注；表单用 `<details class="graph-section">` 分「会话 / 基础 / 转发内容 / 转发方式与池子 / 过滤与名单 / 媒体与增强」可折叠；`updateGraphInheritFields` 在继承全局 / 不过滤时隐藏名单与内容类型，未开代理时隐藏代理地址）；点击画布空白处或按 Esc 收起面板。节点图与悬浮编辑器的交互不走 `localStorage`。
- 后端接口在 `core/panel.py`，`main.py` 只保留三个一行委托方法 `api_panel_state` / `api_panel_records` / `api_panel_action`；路由注册见 `_register_view_apis`（`context.register_web_api`，路由前缀 `/astrbot_plugin_msg_forward_cc`；旧版没有 `register_web_api` 时记日志跳过，不影响插件其余功能）：
  - `GET /astrbot_plugin_msg_forward_cc/panel/state` → 统计 + 规则 + 发送队列 + 汇总池；
  - `GET /astrbot_plugin_msg_forward_cc/panel/settings` → 全局设置字段结构、选项与当前值；
  - `GET /astrbot_plugin_msg_forward_cc/panel/umos` → AstrBot 记录过的会话别名 + 当前规则出现的 UMO（新建规则的选择会话弹窗用，支持前端搜索多选、按机器人 `platform` 单独筛选；找不到可手动输入）；
  - `GET /astrbot_plugin_msg_forward_cc/panel/records` → 转发记录（`limit` ≤ 500 / `status` / `keyword` 可选；`media` 只返回索引 / 类别 / 名称，不含本地路径）；
  - `GET /astrbot_plugin_msg_forward_cc/panel/media` → 按 `record`+`index`（转发记录）/ `pool`+`uid`+`index`（汇总池条目）/ `queue`+`uid`+`index`（发送队列条目）取内联预览（本地文件：图片 / 语音 ≤ 6 MB、视频 ≤ 32 MB 返回 base64 data URL，远程 URL 返回 URL，过大 / 失效返回占位标记；路径只取服务端保存的线索，不接受前端传路径）；
  - `POST /astrbot_plugin_msg_forward_cc/panel/action` → 动作白名单，body 为 `{"action": ..., ...}`，写操作逐项校验编号 / 参数，非法返回 400。
- 前端**轮询**（4 秒一次，页面不可见时暂停）而不是 SSE；所有请求走 `bridge.apiGet` / `bridge.apiPost`，服务端字符串一律 `escapeHtml` 后再进 DOM；确认 / 输入用页面自建的弹窗（沙箱无 `allow-modals`，不能用 `window.confirm` / `prompt`）；结构色用宿主 `--astrbot-color-*`，强调与状态色自带亮暗两套 token。
- **会话块（UMO）**：面板把 `平台:消息类型:会话ID` 解析成块——平台（按配置 `platform_names` 换成友好名）、群聊 / 私聊标签、会话名称（群名或对方昵称）+ 会话 ID，悬停显示完整 UMO。名称来自 `context.get_db().get_umo_aliases()`（AstrBot 会话别名，与 /data/trace 同源；`auto_name` 为入站消息带回的群名 / 昵称，`user_alias` 为用户自定义别名），旧版没有该能力或查库失败时降级为只显示会话 ID；别名带 30 秒 TTL 缓存。
- 面板依赖插件页面与插件 Web API，故 `metadata.yaml` 的 `astrbot_version` 下限为 `>=4.29.0`；新增页面或调整路由时同步本页与 README 的「WebUI 转发面板」小节。
