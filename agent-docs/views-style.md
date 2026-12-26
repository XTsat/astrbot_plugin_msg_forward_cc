# 插件视图样式与文案（views/）

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：`views/` 的布局宽度、配色与暗色、徽章、切 tab 与滚动条、标题 / i18n 文案、HTML 转义。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 布局与宽度

- **默认铺满 iframe**：页面跑在撑满的 iframe 里，不给整页套 `max-width` + `margin: 0 auto`；`scaffold/views/example/` 只是最小可运行示例，不是版式模板；确实要版心才自己收窄。

## 配色与主题

- **配色先按功能定，再谈跟随**：视图本身带明确视觉语义时（数据系列色、图片预览底色、品牌色…）**自己定色**，收进 `:root` 的 `--view-*` 变量；只有「没有固定颜色或风格」的容器型页面（表单、列表、日志面板）才去用宿主注入的 `--astrbot-color-*`（`primary`/`on-primary`/`text`/`text-secondary`/`background`/`surface`/`border`/`error`）——它们随用户的主题配色与深浅色自动更新。
- **不论哪种，结构色跟宿主**：背景、正文、次要文字、边框优先用宿主 token，只把真正的功能色写死，否则在暗色主题下容易发白或与宿主撞色。
- **亮暗两套都要给**：AstrBot 在 `<html>` 上同步 `data-theme="light|dark"` 并设置 `color-scheme`；自己定的功能色必须在 `[data-theme="dark"]` 里给出对应取值，别只写亮色那套。JS 需要知道当前主题时用 `bridge.onContext(({ isDark, themeColors }) => …)`，纯 CSS 能覆盖就不要监听。
- 颜色/间距一律走 CSS 变量，类名 kebab-case；不 import 外部 UI 框架，也不把颜色散落写进组件规则。

## 徽章

- **视图本身不放状态徽章**：徽章只标**外部服务的连接 / 同步状态**（已连接、连不上、同步中…）；页面自己的保存、就绪、可用、计数这类状态用文字、表头说清，不做成 badge / pill / tag，也不当推荐语或装饰。

## 切 tab 与滚动条

- **整页固定一屏、滚动在卡片内部**：`html / body` 与 `.app-shell` 固定 100vh 且 `overflow: hidden`，页面本身不滚动；`.page` 是 flex 列，当前 tab 的 `.pane` 占满剩余高度（`flex: 1 1 auto; min-height: 0`），由各自的卡片 / 列表容器内部滚动（记录中心左侧列表与右侧详情、队列 / 汇总的联系人与对话列表、全局设置的分组、节点图画布等），卡片铺满到页面底部。
- **切 tab 不得横向跳动**：内部滚动容器宽度由父容器固定，切换 tab 不改变页面宽度，页面级滚动条不再出现；支持 `scrollbar-gutter` 时滚动容器可写 `stable` 防止内容出现滚动条时重排，旧 Safari 不支持时退回 `overflow-y: scroll` 常显。

## 标题与文案

- **`views[].title` 写插件名或它的短变体**：去英文副名、去修饰词、截短或换核心词，长度不设硬限制（4–10 字都正常）；✅ `内存观测`、`百度网盘`、`转发面板`，❌ `查看下载任务与网盘文件`、`数据面板`。页面里有什么写 `description`。声明位置与解析顺序见 [`metadata.md`](metadata.md) 的「views 与页面显示名」。
- 视图标题/描述的**默认值**写在 `metadata.yaml` 的 `views[].title` / `description`；多语言覆盖写 `.astrbot-plugin/i18n/<locale>.json` 的 `views.<view_name>.title` / `.description`，页面内文案用 `bridge.t("views.<view_name>.<key>", fallback)`；改 locale 文件后要重载插件。旧的 `pages.<view_name>.*` 只是兼容键——迁移期可以两个键都写（老 WebUI 不丢标题），稳定后只留 `views.*`。

## 转义

- 插入 DOM 的外部文本必须先转义（页面内自备 `escapeHtml()`），不要把后端字符串直接塞进 `innerHTML`。
