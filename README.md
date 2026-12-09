# codex-subagent

让支持 Agent Skills 的主代理（如 Antigravity CLI / agy、Claude Code、Cursor 等）把任务交给本机 Codex CLI 执行，并在后续对话里按任务名恢复同一个 Codex 线程。适合需要反复验证、修正的开发、排查和独立评审任务。

## 安装

需要 Python 3.10+、已登录的 Codex CLI，以及支持 Agent Skills 的宿主代理。若使用 `gh skill install`，在仓库发布后将下面的 `OWNER/REPO` 换成实际仓库名，并将 `<SKILLS_DIR>` 替换为宿主对应的技能目录（例如 `~/.agents/skills`、`~/.gemini/config/skills`、`~/.claude/skills` 等）。

```sh
gh skill install OWNER/REPO codex-subagent --dir "<SKILLS_DIR>"
```

已经下载源码时，也可以在仓库根目录安装：

```sh
gh skill install . codex-subagent --from-local --dir "<SKILLS_DIR>"
```

如果该目录已有自己维护的同名 skill 或软链接，先确认要保留的版本。重启或打开新的代理会话即可使用。

## 使用

在任意已加载本技能的代理中说「让 Codex 只读评审当前仓库的配置加载，任务名叫配置加载评审」。下次在同一个工作目录说「继续配置加载评审，让 Codex 再检查空配置的情况」。

实时派发使用 `dispatch`，会立即打印可复制的终端接管命令。用户打开 Codex 查看或输入时，其他终端仍可通过 `steer` 引导当前回合。用 `reclaim` 等待人工退出并读取最近四轮对话，再按交接结果继续。实时命令需要本机共享 daemon 和 websockets 15/16，安装 uv 后可自动加载依赖。命令示例见 [SKILL.md](skills/codex-subagent/SKILL.md)。

任务名、工作目录和 Codex 线程 UUID 存在 `${XDG_STATE_HOME:-$HOME/.local/state}/codex-subagent/sessions.sqlite3`（按 `CODEX_HOME` 隔离），对话内容仍由 Codex 保存。可用以下命令查看当前项目的已登记会话：

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" list -C "$PWD"
```

## 更新和卸载

从 GitHub 安装后，通过同一个目录更新：

```sh
gh skill update codex-subagent --dir "<SKILLS_DIR>"
```

卸载时移走安装目录中的 `codex-subagent` 子目录即可。已有任务索引和 Codex 会话保存在各自的用户目录，可在重装后继续使用。

## 发布前验证

```sh
gh skill publish . --dry-run
python3 -B -m unittest discover -s tests -v
```
