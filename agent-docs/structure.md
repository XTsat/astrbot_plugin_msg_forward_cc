# 目录结构与架构

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：核心文件清单、标准目录树、两种架构风格与各层职责。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 核心文件清单

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件主体，全部后端逻辑 |
| `metadata.yaml` | ✅ | 插件元数据（字段规则见 [`metadata.md`](metadata.md)） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（见 [`config.md`](config.md)） |
| `README.md` | ✅ | 中文文档 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `logo.png` | ✅ | 插件图标（1:1，推荐 256×256） |
| `LICENSE` | 可选 | 仅在用户明确指定许可证时创建 |
| `requirements.txt` | 可选 | 运行时依赖 |
| `.gitignore` | 可选 | Git 忽略规则 |
| `.astrbot-plugin/` | 可选 | i18n 目录（`i18n/<locale>.json`） |
| `views/` | 可选 | WebUI 视图（原生 JS + bridge，见 [`views.md`](views.md)） |
| `agent-docs/` | ✅ | **模板细则页**（随模板复制而来，不是项目文档）；项目自己的额外文档另放 `docs/` |

## 项目结构

插件以目录形式存放于 AstrBot 的 `data/plugins/` 目录下，目录名即插件名（AstrBot 4.x；`addons/` 是 3.x 旧路径，已废弃）。

```
astrbot_plugin_xxx/
├── main.py                 # 全部后端逻辑（单文件优先，复杂项目可拆分为多文件）
├── metadata.yaml           # 插件元数据
├── _conf_schema.json       # 插件配置 Schema
├── CHANGELOG.md            # 变更日志
├── README.md               # 中文文档
├── LICENSE                 # 许可证（可选，用户明确指定时才创建）
├── logo.png                # 插件图标
├── requirements.txt        # 运行时依赖
├── .gitignore
├── .astrbot-plugin/i18n/   # 可选：插件 i18n（zh-CN.json / en-US.json：metadata / config / views）
└── views/<view>/           # 可选：WebUI 可视化视图（原生 JS + bridge，零构建）
    ├── index.html          # 唯一入口（AstrBot 只认这个文件名）
    ├── app.js              # 外部 type="module" 脚本（不用内联脚本）
    ├── style.css           # 主题变量 + 组件样式
    └── assets/             # 相对路径引用的静态资源
```

## 架构倾向

AstrBot 插件有两种主流架构风格，**新建项目时二选一，全程保持一致**：

| 风格 | 适用场景 |
|---|---|
| **单文件** | 逻辑简单（< 1500 行） |
| **分层多文件** | 逻辑复杂，需模块化 |

**单文件风格**：

- 所有逻辑在 `main.py` 一个文件中，通过注释分隔条组织：`# 内部工具方法 → # Web API → # 数据持久化 → # 执行与调度 → # 聊天命令 → # 生命周期`
- 新增方法按职责放入对应分区

**分层多文件风格**：

- 依赖方向严格单向：`main.py → core → utils / domain`；`utils → domain`；`domain` 不依赖任何人
- `domain/`：数据定义层（constants、config、schemas），最底层，无内部依赖
- `utils/`：通用工具层（font、image、hash 等），禁止 import core/ 或 main
- `core/`：核心业务层（analyzer、renderer、worker），纯 Python 逻辑
- 新增常量 → 放 `domain/constants.py`，禁止散落硬编码
- 新增配置项 → 改 `domain/config.py` 的 dataclass 字段 + 兜底逻辑 + `_conf_schema.json`

---

## 本项目结构

### 文件清单

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件入口：`MsgForward(star.Star)`、指令组 `/mf`、事件监听、生命周期；业务实现委托给 `core/` |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（扁平 `{key: {…}}` 字典，字段见 [`config.md`](config.md)） |
| `metadata.yaml` | ✅ | 插件元数据（支持 19 个平台，字段见 [`metadata.md`](metadata.md)） |
| `README.md` | ✅ | 中文文档（功能 / 指令 / 配置 / 其它四大板块，只写用户视角） |
| `docs/` | ✅ | 本文件的细则页；`docs/platform-compatibility.md` 记录平台 × 消息类型实测结果 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `LICENSE` | ✅ | AGPL-3.0 |
| `logo.png` | ✅ | 插件图标 |
| `AGENTS.md` | ✅ | agent 工作说明书（入口） |
| `domain/` | ✅ | 数据定义层：`constants.py`（MIME 映射、内容类型、合并转发上限、平台集合等常量与正则） |
| `utils/` | ✅ | 通用工具层：`jsonio.py`（读写 JSON / 绑定码）、`media.py`（下载 / 重建 / 本地化 / 文件服务 URL） |
| `core/` | ✅ | 核心业务层：见下方「本项目分层落点」 |
| `views/` | ✅ | WebUI 视图：`forward_panel/`（转发面板，原生 JS + bridge，见 [`views.md`](views.md)） |
| `.astrbot-plugin/` | ✅ | 插件 i18n：`i18n/{zh-CN,en-US}.json`（`views.forward_panel.title` / `description`） |
| `tests/` | ✅ | pytest 回归用例（合并转发、原生转发、队列节奏与媒体本地化） |

> 无 `requirements.txt`：全部依赖已由 AstrBot 运行时自带或按需惰性 import。
> 插件目录位于 AstrBot 4.x 的 `data/plugins/`（`addons/` 是 3.x 旧路径，已废弃）。
> `_conf_schema.json` 是扁平 `{key: {type, description, default, ...}}` 字典，没有 `fields` 数组之类的自造外壳。
> 本项目使用 `views/forward_panel/`（WebUI 转发面板）与 `.astrbot-plugin/i18n/`（视图标题多语言）；不使用旧的 `pages/` 兼容目录。面板的接口、页面约束见 [`views.md`](views.md)，`metadata.yaml` 的 `views` 声明与 `astrbot_version` 下限见 [`metadata.md`](metadata.md)。
> ⚠️ **有意偏差（许可证）**：上游模板要求「许可证按需创建、README 不放许可证章节」。本项目派生自 AstrBot（AGPL）与 `astrbot_plugin_msg_transfer`，**必须**保留 AGPL-3.0：`LICENSE` 文件与 README 的许可证说明都是必需的，不按上游删除。

### 架构风格：分层多文件

本项目采用**分层多文件**风格，依赖方向严格单向：`main.py → core → utils / domain`。

```
astrbot_plugin_msg_forward_cc/
├── main.py                  # Star 子类：__init__ / 指令 / 事件监听 / initialize / terminate
├── domain/
│   └── constants.py         # 常量与正则（MIME、内容类型、合并转发上限、平台集合、队列默认值）
├── utils/
│   ├── jsonio.py            # load_json / save_json / gen_code
│   └── media.py             # 媒体下载、重建、本地化、文件服务 URL、媒体缓存目录
├── core/
│   ├── commands.py          # 唤醒词与指令识别（模块级工具）
│   ├── content.py           # 内容类型筛选、来源信息头
│   ├── filters.py           # 关键词过滤 + 用户黑白名单
│   ├── chain.py             # 消息链清洗（@ / File）、@ 透传平台、schema 默认值
│   ├── serialize.py         # 队列消息链序列化 / 反序列化
│   ├── queue.py             # _PacedQueue、三种发送节奏、超时重试
│   ├── digest.py            # 定时汇总（定时队列池）：攒一批按周期合并成一条记录
│   ├── store.py             # MsgForwardStore（pending.json）
│   ├── forward.py           # 合并转发展开与重建（节点、卡片、嵌套、头像反查）
│   ├── config.py            # 配置读取与旧配置迁移
│   ├── rules.py             # 规则增删改查与展示
│   ├── forward_flow.py      # 原生转发、目标平台降级、群成员名册、@ 反查、顺序锁
│   ├── event_flow.py        # _forward_event：逐规则 / 逐目标的主流程
│   ├── tracker.py           # 转发记录追踪（内存环形缓冲、消息链摘要）
│   └── panel.py             # WebUI 转发面板后端：状态汇总、记录查询、操作分发、路由注册
├── views/
│   └── forward_panel/       # 转发面板：index.html / app.js / style.css / logo.png（零构建）
├── .astrbot-plugin/i18n/    # 视图标题多语言：zh-CN.json / en-US.json
└── tests/                   # conftest 以包形式导入（见下）
```

**本项目分层落点（新增代码放哪）**：

- 新常量 / 正则 → `domain/constants.py`，禁止散落硬编码。
- 新配置项 → `domain/constants.py`（默认值如有）+ `core/config.py`（读取）+ `_conf_schema.json` + README 配置表。
- 纯工具（文件读写、文本处理、媒体）→ `utils/`；不得 import `core/` 或 `main`。
- 业务逻辑（转发、队列、过滤、规则）→ `core/`。
- WebUI 转发面板：后端接口与操作分发放 `core/panel.py`，转发记录追踪放 `core/tracker.py`；前端只放 `views/forward_panel/`（原生 ES module + bridge，不引入构建工具），确认 / 输入用页面自建弹窗（沙箱没有 `allow-modals`）。
- 指令方法与事件监听**必须留在 `main.py`**（AstrBot 依赖类体扫描注册）；非指令的辅助方法一律下沉到 `core/`，`main.py` 只留一行委托。

**import 规则**：

- 跨文件 import 一律用相对形式（`from .core.forward import ...` / `from ..utils.media import ...`）：AstrBot 以 `data.plugins.<目录名>.main` 导入插件，插件目录本身即包；禁止裸 `import core.xxx`，禁止把插件目录塞进 `sys.path`。
- `main.py` 里对 `core` 各模块的引用用模块别名（`from .core import queue as _queue`），委托方法写作 `return _queue.xxx(self, ...)`。
- 需要 `MsgForward` 类型注解的 `core` / `utils` 模块用 `if TYPE_CHECKING: from ..main import MsgForward`，避免运行时循环 import。
- 模块内用到仓库根的文件（如 `_conf_schema.json`）用 `Path(__file__).resolve().parent.parent / ...`，不要再用 `with_name()`。

**测试导入**：插件按包导入，测试在 `tests/conftest.py` 里把仓库的**父目录**加入 `sys.path`，用 `import astrbot_plugin_msg_forward_cc.main as m`。手工自检同理：

```bash
cd .. && python -c "import astrbot_plugin_msg_forward_cc.main"
```

**模块级状态**：`_MEDIA_CACHE_DIR`（媒体缓存目录）定义在 `utils/media.py`，由 `MsgForward.__init__` 写入；`_SCHEMA_DEFAULTS_CACHE` 定义在 `core/chain.py`。
