# codex-subagent

[English](README.md) | 简体中文

让支持 Agent Skills 的主代理（如 Antigravity CLI / `agy`、Claude Code、Cursor 等）调用本机 **Codex CLI** 执行代码开发、独立评审、故障排查和多轮修改，支持回合内插话、终端实时接管与自动交还、回合中止以及跨会话复用。

## 核心特性

- **实时共享模式（默认）**：`dispatch` 通过本机共享 daemon 启动回合，立即返回可复制的 `takeover_command`。你随时可以在终端打开原生 Codex TUI 查看或接管（`attach`），也支持回合内插话（`steer`）和中止当前回合（`cancel`）；`reclaim` 会等待接管终端退出且活动回合完成后自动把控制权交还主代理。
- **结构化验收信息**：`inspect` 与 `reclaim` 返回最近四轮对话的同时，汇总每轮及整体的 `touched_files`（修改过的文件）和 `commands`（执行命令、状态与退出码），方便主代理做独立验收。
- **独立执行模式**：`run` 与 `resume` 支持 `--worktree`（同一仓库并行隔离修改）、`--add-dir`、`--profile`、`--output-schema`、`--search`、`-i`（图片）与 `--dry-run`，执行失败时自动保留完整 stderr 日志文件（`stderr_log`）。
- **跨会话检索与环境自检**：`list` 在 `${XDG_STATE_HOME:-$HOME/.local/state}/codex-subagent/sessions.sqlite3` 中按 `CODEX_HOME` 隔离记录任务标题、工作目录与线程 UUID；`doctor` 一键检查 `codex` CLI、登录态、`config.toml` 默认值、共享 daemon 与实时模式依赖。

## 运行前提

- Python 3.10+
- 已安装并登录本机 [Codex CLI](https://github.com/openai/codex)（`codex login`）
- 支持 Agent Skills 的宿主代理
- 使用实时共享模式（`dispatch` / `steer` / `cancel` / `attach` / `reclaim` / `continue`）需要本机共享 daemon，以及 Python `websockets`（15/16）或 `uv`（装有 `uv` 时会自动加载依赖）

## 安装

通过 `gh skill install` 直接从 GitHub 安装，将 `<SKILLS_DIR>` 替换为宿主对应的技能目录（例如 `~/.gemini/config/skills`、`~/.agents/skills`、`~/.claude/skills`）：

```sh
gh skill install Huffer342-WSH/codex-subagent codex-subagent --dir "<SKILLS_DIR>"
```

已经克隆源码时，也可以在仓库根目录本地安装：

```sh
gh skill install . codex-subagent --from-local --dir "<SKILLS_DIR>"
```

如果该目录已有自己维护的同名 skill 或软链接，请先确认要保留的版本。重启或打开新的代理会话即可生效。

安装后可随时执行环境自检：

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" doctor
```

## 使用

在已加载本技能的代理中直接用自然语言派发任务，例如：

> 「让 Codex 只读评审当前仓库的配置加载逻辑」

> 「继续刚才的配置加载评审会话，让 Codex 再检查空配置的处理」

默认通过 `dispatch` 派发并展示 `takeover_command`，需要时在终端执行即可进入原生 Codex TUI 实时观看或介入；退出终端且当前回合结束后，`reclaim` 自动返回结果，主代理核对后可继续下一轮。

查看当前工作目录已登记的会话：

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" list -C "$PWD"
```

完整流程与约束见 [skills/codex-subagent/SKILL.md](skills/codex-subagent/SKILL.md)，也可通过脚本按模块查看参数：

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help live
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help exec
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help util
```

## 更新和卸载

从 GitHub 安装后，通过同一个目录更新：

```sh
gh skill update codex-subagent --dir "<SKILLS_DIR>"
```

卸载时移除安装目录中的 `codex-subagent` 子目录即可。已有任务索引和 Codex 会话保存在各自的用户目录中，重装后可继续使用。

## 开发与发布前验证

```sh
gh skill publish . --dry-run
python3 -B -m unittest discover -s tests -v
```
