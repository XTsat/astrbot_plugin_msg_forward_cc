# PR 分支流程

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：fork 派生项目先定「跟随上游 / 自己维护」模式，以及跟随上游时向上游提 PR 的分支模型——本地规范（`AGENTS.md`、`agent-docs/`）留在工作分支，不带进 PR。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 先定模式：跟随上游还是自己维护

fork 项目有两种去向，分支模型完全不同。**首次提交之前定一次，把结论写进项目 `AGENTS.md`，之后不再问。**

| 模式 | 判据（任一为「是」） | 分支模型 | 本地规范 |
|---|---|---|---|
| 跟随上游 | 还会从上游拉更新；改动会提回上游；GitHub 上保持 fork 关系 | `main` 上游镜像 + `dev` 本地 + `pr/<name>` 提 PR | 留 `dev`，不进 PR |
| 自己维护 | 以上都没有：仓库归自己，上游只是起点 | 自己的主分支流程 | 跟仓库一起提交 |

- 判定不出就**先按跟随上游起步**：`main` 只快进、`dev` 承载本地提交，随时可以 `git switch main && git merge dev` 转成自己维护；反过来要把 `main` 上的本地规范提交剥出去，得重写历史。
- 定完写一行进项目 `AGENTS.md`：`- **fork 模式**：跟随上游` 或 `- **fork 模式**：自己维护`。
- 不是 fork（`git remote -v` 无 `upstream` 远端，GitHub 上也不是 fork）：**不问模式**，按自己的主分支流程走，不必套用本页。
- 自己维护的项目偶尔向上游提一次 PR，同样按本页「提 PR」一节剥离本地规范，只是没有 `dev` 长期分支。

## 分支模型（跟随上游）

- `main`：**上游镜像**，只允许 `git merge --ff-only upstream/<上游主分支>` 快进；不直接提交、不 merge `dev`、不做 PR 源分支。
- `dev`：**本地长期工作分支** = `main` + 只留本地的提交（`AGENTS.md`、`agent-docs/`、`CHANGELOG.md` 等）。
- `feat/<name>`：功能开发分支，从 `dev` 切，保证开发时工作区里规范文件在。
- `pr/<name>`：基于 `main` 的干净 PR 分支，只含功能提交。

### 初始化：只有第一次

```bash
git switch -c dev                       # 本地规范提交落在 dev，不上 main
git add AGENTS.md agent-docs
git commit -m "docs: 加入项目规范"
```

已有旧提交压在 `main` 上（先确认没有要提回上游的功能提交）：

```bash
git log --oneline upstream/<上游主分支>..main   # 应只有本地规范提交
git branch dev && git switch dev               # 本地提交原样留在 dev
git switch main && git reset --hard upstream/<上游主分支>   # main 回到上游镜像
```

### 开发：从 `dev` 开分支

```bash
git switch -c feat/<name> dev
```

### 提 PR：基于 `main` 另开分支，剥掉本地规范提交

```bash
git switch -c pr/<name> main
git cherry-pick dev..feat/<name>        # 或 git rebase --onto main dev feat/<name>
git log --oneline main..pr/<name>       # 只有功能提交
git diff --stat main...pr/<name>        # 不得出现 AGENTS.md / agent-docs/
git push -u origin pr/<name>
```

`git push` 仍按 [`../AGENTS.md`](../AGENTS.md)「提交与发布流程」处理：复述用户本轮原话、展示待推提交与目标分支、取得本轮确认后才推；本页的命令不构成授权。

### 上游有新提交（`main` 只快进，`dev` 叠到最新上游上）

```bash
git fetch upstream
git switch main && git merge --ff-only upstream/<上游主分支>
git switch dev && git rebase main
```

## 禁止

- 在 `main` 上 merge `dev`，或直接拿 `dev` 当 PR 分支。
- 在 `pr/<name>` 上继续开发（它只用于提 PR）；开发回 `feat/<name>`（基于 `dev`）。
- 把 `AGENTS.md` / `agent-docs/` 带进 PR：`git diff --stat main...pr/<name>` 里出现即打回。

## 提 PR 前自查

- [ ] `git log --oneline main..pr/<name>` 里只有功能提交、没有本地规范提交
- [ ] `git diff --stat main...pr/<name>` 不含 `AGENTS.md`、`agent-docs/`
- [ ] PR 的 base 是上游主分支、head 是 `pr/<name>`，不是 `dev`

判据示例（标准在上，样例可照抄）：

- ✅ `git diff --stat main...pr/<name>` 只列功能文件，如 `main.py | 12 ++++`
- ❌ 输出里有 `AGENTS.md | 3 ++-` 或 `agent-docs/commit.md | 8 +++++`——本地规范混进了 PR
