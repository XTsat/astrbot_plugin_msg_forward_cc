# 上游 fork 版本检测

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：项目是上游仓库的 fork 时，怎么确认 fork 关系、怎么判断上游有没有新提交，以及「加上游检测」要往本项目 `AGENTS.md` 里写什么。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 什么时候问

- **搭「更新 AGENTS」提醒的车**：版本自检判定模板落后、发出提醒的那一轮，在同一条提醒末尾追加一句：`要不要加上游 fork 版本检测（说「加上游检测」写进本文件；想先看结果就说「查上游」，现在就检测一次）？`。这是唯一会问的时机。
- 问之前先确认本项目是 fork：`git remote -v` 里有 `upstream` 远端；没有就查 GitHub API `curl -fsSL https://api.github.com/repos/<owner>/<repo>` 的 `fork` 是否为 `true`（`parent.full_name` 即上游仓库）。确认是 fork 才问。
- 用户说「加上游检测」→ 按「同意后写进本项目 AGENTS.md 的内容」写进 `AGENTS.md` 末尾；说「查上游」→ 按「怎么查一次」立刻跑一遍，把结果放本轮回复末尾；用户不表态就到此为止。
- **加上之后怎么跑**：写进 `AGENTS.md` 的检测与版本自检**同一时机**——本会话首次要写文件或准备提交前做一次（每会话最多一次）；有上游新提交才在本轮回复末尾提醒，没更新 / 取不到静默跳过。

## 怎么查一次

1. `git -c http.version=HTTP/1.1 fetch upstream --quiet`；连不上就退回 GitHub API `curl -fsSL https://api.github.com/repos/<owner>/<repo>/commits?sha=<branch>&per_page=1`。
2. `git log --oneline HEAD..upstream/<branch>` 有输出 = 上游有本地未合并的提交，行数为 N；走 API 时取最新 commit 的 `sha` 跑 `git merge-base --is-ancestor <sha> HEAD`，退出码非 0 = 有更新。
3. 有更新 → 本轮回复末尾一句 `上游有 N 个新提交（最新 <日期> <标题>），说「同步上游」可拉取`；无更新、离线或非 2xx → 静默跳过。
4. 只读：**不得自动 merge / rebase / cherry-pick**，不改 git 历史，也不因此中断任务；用户说「同步上游」再按既有约定处理。

## 同意后写进本项目 AGENTS.md 的内容

标准：必须写清上游 `owner/repo`、对比分支、判定命令、提醒句式、静默条件与「不自动同步」——缺一项下次会话就没法照做。按实际 `git remote -v` 的值照下面追加在 `AGENTS.md` 末尾（新开一节、编号顺延，**不得覆盖既有内容，不得改既有章节号**）：

```markdown
## 上游 fork 版本检测（每会话一次，别打扰）

- 上游：`<owner>/<repo>`（`upstream` 远端），对比分支 `upstream/<branch>`。
- 本会话**首次要写文件或准备提交前**做一次（每会话最多一次）：`git -c http.version=HTTP/1.1 fetch upstream --quiet`（连不上退回 GitHub API `https://api.github.com/repos/<owner>/<repo>/commits?sha=<branch>&per_page=1`），再看 `git log --oneline HEAD..upstream/<branch>` 有没有本地未合并的提交（走 API 时用 `git merge-base --is-ancestor <sha> HEAD` 判）。
- **有更新就在本轮回复末尾提醒**：`上游有 N 个新提交（最新 <日期> <标题>），说「同步上游」可拉取`；无更新或取不到（离线 / 非 2xx）一律静默跳过。**不得自动 merge / rebase / cherry-pick**，也不得因此中断任务。
```

正反例：

```markdown
- ✅ 上游 `KimigaiiWuyi/astrbot_plugin_gscore_adapter`，对比 `upstream/master`；有新提交才提醒，平时静默。
- ❌ 注意关注上游仓库的更新。
```
