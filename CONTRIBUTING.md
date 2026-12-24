# 参与 Vera 开发

报告问题时，请提供触发步骤、实际结果和期望结果。公开 issue 和 PR 使用合成示例，避免贴出会议原文、密钥或本机资料路径。

调查可以共用源码。开始修改时，从最新的 `origin/main` 为每项独立任务建立一个分支和一个 Git worktree。继续同一任务时复用它的分支和工作目录，避免两个会话同时改同一份文件。

修复完成后说明如何复现、如何验证以及尚未覆盖的情况。需要提交评审时，将这些信息写进 PR。其他会话可用 PR 编号接手。多个已验证的修复可以先后合入 `main`，由维护者另行决定何时发布。

每个会话提交代码前都要使用仓库的公开提交身份。先在当前 worktree 执行 `git config user.name "Vera Contributors"` 和 `git config user.email "dev@vera.invalid"`，再检查 `git log -1 --format='%an <%ae> | %cn <%ce>'`。GitHub 的 merge commit、rebase merge 和 squash merge 都可能使用维护者账号写入个人邮箱，因此合入 `main` 不使用 GitHub 的合并按钮。PR 检查通过后，由维护者在本地用 `git merge --ff-only origin/<pr-branch>` 快进 `main`，再推送到远端。仓库[隐私检查](tools/release_privacy.py)会继续扫描完整可达历史，作为合入后的保护门。

推荐的合入步骤如下。先确认 PR 的 base 仍是最新 `main`，再在干净 worktree 中设置公开提交身份，执行 `git fetch origin`、`git switch main`、`git pull --ff-only origin main` 和 `git merge --ff-only origin/<pr-branch>`，最后执行 `git push origin HEAD:main`。如果无法快进，应先更新 PR 分支并重新检查，不能改用 GitHub 的其他合并方式。

合入并推送 `main` 后，应立即回收该任务对应的本地 worktree 与已合入分支，避免 `native/.build`、`frontend/node_modules`、`.venv-live` 等构建缓存长期堆积占满磁盘：执行 `git worktree remove <wt-path>` 与 `git branch -d <pr-branch>`（必要时补充 `git worktree prune`）。日常巡检与批量回收可使用只读默认脚本 `python3 tools/clean_worktrees.py`（核对无误后再加 `--apply`，可按需附加 `--include-orphans` / `--include-tmp`）；脚本会自动拦截未提交改动与未合入提交。等待合入期间若无需继续本地编译，也可先清理该 worktree 内的 `native/.build` 释放约 1 GB 空间。

本地界面验证使用工作目录内构建的 `.app`。需要安装、分发测试包或正式发布时，分别按[任务授权约定](AGENTS.md)和[正式发布流程](native/RELEASING.md)执行。
