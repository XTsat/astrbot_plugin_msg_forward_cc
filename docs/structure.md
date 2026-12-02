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
| `main.py` | ✅ | 插件主体，全部逻辑（单文件风格） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（扁平 `{key: {…}}` 字典，字段见 [`config.md`](config.md)） |
| `metadata.yaml` | ✅ | 插件元数据（v0.8.4，支持 19 个平台） |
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

### 架构风格：单文件 + 分区注释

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
