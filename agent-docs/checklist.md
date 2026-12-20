# 最终检查清单

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：三档检查清单——每次改动完成时、提交前、按需（改动涉及该区域时）。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 每次改动完成时（写完代码就查）

- [ ] 架构：所选风格（单文件 / 分层多文件）与既有代码一致，新文件放对目录（见 [`structure.md`](structure.md)）
- [ ] 注释：只写 non-obvious reason，无残留中间状态、无被注释掉的旧代码；不按列宽硬折整句、docstring 整块 ≤ 8 行（见 [`code.md`](code.md)）
- [ ] 日志：来源只有 `astrbot.api` 的 logger（无 `import logging` / `logging.getLogger` / 第三方日志库），带 `[{PLUGIN_NAME}]` 前缀，异常分类记录，无空 catch；存量文件同样算——跑 `tools/sync-check.sh <项目路径>` 的「代码」栏须为 ✅
- [ ] README：涉及用户可见变更时已同步，且面向用户书写
- [ ] 配置：新增配置项已按扁平 `{key: {...}}` 写进 `_conf_schema.json` 并同步代码读写；`hint` 只留填对值必须知道的部分（占位符等该留的要留全），原理与依据已删（见 [`config.md`](config.md)）
- [ ] 持久化：用户数据写在插件数据目录（`StarTools.get_data_dir()`），没有写进插件自身目录（更新/重装会覆盖）
- [ ] 验证：在仓库父目录 `python -c "import astrbot_plugin_msg_forward_cc.main"` 无报错；`./run_tests.sh`（容器内 pytest）全绿，**本次未新增测试**（除非用户要求）

## 提交前（只在 commit 前查一次，不提交就不用过）

- [ ] CHANGELOG：`[Unreleased]` 已同步且**只写相对上一版的变化**，同一变化合并为一条，保留他人既有记录
- [ ] CHANGELOG 内容合规（不是格式合规）：逐条过 [`changelog.md`](changelog.md) 的「30 秒自检」——反引号遮住后句子仍成立、无类/函数/文件路径/源码后缀/缓存并发/日志埋点/重构依赖等实现细节、读者能据此决定要不要升级；纯内部改动已删除；没在上一版出现过的行为改动只记「新增」，不记修复 / 变更 / 性能
- [ ] 提交信息：Conventional Commits + 内容标准——type 按「使用者得到什么」选、scope 一个模块词或无、subject ≤ 28 汉字只讲一件事、正文只在 diff 看不出来时才写、空话已删（见 [`commit.md`](commit.md)）
- [ ] 提交粒度：一个提交只做一件事，文档与代码同提交，无半成品 / 中间态
- [ ] 提交前展示：已给出文件清单、`git diff --stat`、2–3 个候选标题，并取得本轮明确确认
- [ ] 推送：未在本轮取得 push 授权不得推送，commit 后即停手汇报

## 按需检查（只在改动涉及该区域时）

- [ ] 改了 `views/` → 通信只走 bridge、脚本外部 `type="module"`、bridge 有兜底报错、未用 `localStorage`/`target="_blank"`、上传限了大小、显示名已钉住（metadata `views.title` 或 i18n，别回落成目录名）且 `title` 是插件名或短变体、不是描述句（细则见 [`views.md`](views.md) 与 [`views-style.md`](views-style.md)）
- [ ] 改了生图 / 图片渲染 → 中文字体随插件带（不假定系统有），缺字体时图仍能出、日志能定位；字体许可证与来源已随包并写进 README（细则见 [`code.md`](code.md) 的「生图与中文字体」）
- [ ] 改了 `metadata.yaml` → `category` 是推荐分类 ID、`tags` 全量且一标签一概念、`repo` 合规；用了新版能力已写 `astrbot_version` 下限；README 头部只列重点（细则见 [`metadata.md`](metadata.md)）
- [ ] 跨插件调用 / 声明插件依赖 → 只走 4.30.4+ 服务接口（没 import 对方插件目录；契约类与方法有 docstring、数据可序列化；`provide()` / `attach()` 只在 `initialize()` 内）；必须依赖的提供方已写进 `dependencies`、可降级的按 `ServiceUnavailableError` / `probe()` 回落；`astrbot_version` 下限已写 `>=4.30.4`（细则见 [`plugin-services.md`](plugin-services.md)）
- [ ] 发版 → 只改 `metadata.yaml` 的 `version`（与 CHANGELOG 版本段、tag 一致），并同步 `@register`、README 徽章、i18n
- [ ] 新建项目 → 未自行创建 `LICENSE`、README 无许可证章节
- [ ] 改了 README → 头部首行 `<img src="logo.png" alt="插件名" width="160" />`（中英两版都有、`alt` 已填）；配置 > 4 项时按类别分组、单类 ≥ 4 项折叠；未写分步安装
- [ ] 改了 CHANGELOG 折叠 → `[Unreleased]` 与最近 5 段展开，第 6 段起各自 `<details>`，每个 `<summary>` 是「版本号 (日期) — 一句话重点」（不只有日期、不罗列全部条目），带 `⚠️ 破坏性变更` 的永不折叠（细则见 [`changelog-format.md`](changelog-format.md)）
- [ ] 首次进入项目 → 项目特定内容已回填，无残留占位

---

## 本项目检查清单

### 每次任务完成前

- [ ] 架构：新代码落在正确层（常量→`domain/`、工具→`utils/`、业务→`core/`、指令与事件监听→`main.py`），跨文件 import 用相对形式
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
- [ ] 视图（改动或新增 `views/` 时，本项目已有 `views/forward_panel/`）：通信只走 bridge、脚本是外部 `type="module"`、拿 bridge 有兜底、未用 `localStorage` / `window.confirm` / `target="_blank"`、外部文本已转义、标题已进 `metadata.yaml` 的 `views` 与 i18n 的 `views.<name>`
- [ ] 版本号：日常任务不递增版本号；仅发版任务改 `metadata.yaml` 的 `version`（与 CHANGELOG 新版本段、`git tag` 一致）
- [ ] 配置：新增配置项已按扁平 `{key: {...}}` 格式写进 `_conf_schema.json`（含 `description` / `default` / `options` + `labels`），代码中同步读写并调用 `save_config()`，README 配置表已同步；`hint` 只留填对值必须知道的部分，原理与依据已删
- [ ] 命令：新增/修改命令已同步本次 `mf help` 树与本文件 6.2 命令表
- [ ] 本地测试：在仓库父目录 `python -c "import astrbot_plugin_msg_forward_cc.main"` 无报错，`python -m pytest tests -q` 全绿
- [ ] 提交信息：Conventional Commits 格式 + 8.1 内容标准——type 按「使用者得到什么」选（不是按改了哪些文件）、scope 是一个模块词或无、subject ≤ 28 汉字且只讲一件事、正文只在确有 diff 看不出来的内容时才写（无则留空）且不含无关内容、footer 按需已补、空话与过程描述已删
- [ ] 提交粒度：一个提交只做一件事，文档与代码同提交，无半成品 / 中间态 / 被废弃方案
- [ ] 提交前展示：已给出待提交文件清单、`git diff --stat`、2–3 个候选提交标题（逐条注明侧重并标出推荐项），并取得用户对本次改动的明确确认（一次性授权，未沿用上一轮）
- [ ] 提交/推送：已取得用户对本次改动的明确确认（一次性授权，未沿用上一轮）

### 按需检查（只在改动涉及该区域时才看）

- [ ] 改了 `views/`：通信只走 bridge、脚本外部 `type="module"`、bridge 有兜底、不用 `localStorage` / `target="_blank"`、上传自限大小、视图标题已进 `metadata.yaml` 的 `views` 与 i18n（细则见 [`views.md`](views.md)）
- [ ] 发版：只改 `metadata.yaml` 的 `version`（与 CHANGELOG 版本段、`git tag` 一致），并同步 `@register`（本项目无）、README 徽章、i18n
- [ ] 新建项目：未自行创建 `LICENSE`、README 无许可证章节（本项目按 AGPL 派生关系属既定偏差，见 2.1，不按这条改）
- [ ] 改了 `metadata.yaml`：`tags` 全量且一标签一概念；README 头部只列重点
- [ ] 改了生图 / 图片渲染：中文字体随插件带（不假定系统有），缺字体时图仍能出、日志能定位；字体许可证与来源已随包并写进 README（细则见 [`code.md`](code.md) 的「生图与中文字体」）
- [ ] 改了 README：头部首行 `<img src="logo.png" alt="插件名" width="160" />`（中英两版都有、`alt` 已填）；配置 > 4 项时按类别分组、单类 ≥ 4 项折叠；未写分步安装
- [ ] 改了 CHANGELOG 折叠：`[Unreleased]` 与最近 3 段展开，第 4 段起各自 `<details>`；含 `⚠️ 破坏性变更` 的版本段永不折叠（细则见 `docs/changelog-format.md`）
- [ ] 首次进入项目：§1 的项目特定内容已回填，无残留占位
