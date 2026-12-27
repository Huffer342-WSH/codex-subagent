# codex-subagent

[English](README.md) | 简体中文

一个轻量的 Agent Skill，让支持 Agent Skills 的主代理（如 Antigravity / `agy`、Claude Code、Cursor 等）通过本机 **Codex CLI** 共享 daemon 执行代码开发、独立评审、故障排查和多轮迭代，提供回合内追加插话、主动中止、结构化验收摘要以及跨会话复用，原生支持 Linux、macOS 与 Windows。

## 设计原则

不再重复封装原生 `codex` CLI 已有的命令和参数，仅用**单个 ~300 行脚本**补齐纯命令行做不到的能力：

- **异步派发、自动归档与结构化回收（`start` / `wait` / `inspect`）**：在共享 daemon 异步启动回合，等待完成后汇总最近对话以及去重后的 `touched_files` 与 `commands`（命令、状态与退出码），避免海量流式 JSONL 撑爆主代理上下文。`wait` 结束后默认自动归档会话（传 `--keep` 可保留，或 `start --ephemeral` 不落盘），不污染普通打开的 Codex App 侧边栏。
- **回合内实时控制（`steer` / `cancel`）**：支持向进行中的回合实时插话纠偏（`turn/steer`，可选 `--turn` 防漂移）和优雅中止（`turn/interrupt`）。
- **多轮续办与按需放回正常列表（`continue` / `list` / `rename` / `unarchive`）**：直接读取 Codex 共享 daemon 的活跃与已归档会话（无需维护额外 SQLite 索引），`continue` 自动衔接已归档会话；需要用户接手时，通过 `unarchive`（或 `codex unarchive <thread_id>`）一键放回正常 Codex App 列表。
- **其余能力直调原生 CLI**：`--worktree`、`--output-schema`、`--add-dir`、`-i`（图片）、`--web-search`、`codex review` 与 `codex doctor --json` 等在 [SKILL.md](skills/codex-subagent/SKILL.md) 中直接引导主代理调用原生 `codex` CLI。

## 运行前提

- Python 3.10+（Linux / macOS 使用 `python3`；Windows 使用 `python`，避免误用 Microsoft Store 的 `python3` 占位符）
- 已安装并登录本机 [Codex CLI](https://github.com/openai/codex)（`codex login`）
- Python `websockets`（15/16）或 `uv`（通过 PEP 723 元数据自动准备依赖；Windows 下通过原生 Winsock `AF_UNIX` 直连本机共享 daemon）

## 安装

通过 `gh skill install` 直接从 GitHub 安装，将 `<SKILLS_DIR>` 替换为宿主对应的技能目录（例如 `~/.gemini/config/skills`、`~/.agents/skills`、`~/.claude/skills`）：

```sh
gh skill install Huffer342-WSH/codex-subagent codex-subagent --dir "<SKILLS_DIR>"
```

已克隆源码时，也可本地安装：

```sh
gh skill install . codex-subagent --from-local --dir "<SKILLS_DIR>"
```

检查本机 Codex 与共享 daemon 状态：

```sh
codex doctor --json
codex app-server daemon version
```

## 使用

在已加载本技能的代理中直接用自然语言派发任务，例如：

> 「让 Codex 只读评审当前仓库的配置加载逻辑」

> 「给刚才正在跑的 Codex 追加一条要求：同时检查空配置处理」

> 「中止当前回合，并列出当前仓库最近的 Codex 会话」

查看脚本子命令与参数：

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" --help   # Windows 下使用 python
```

完整协作规范与原生 CLI 用法见 [skills/codex-subagent/SKILL.md](skills/codex-subagent/SKILL.md)。

## 更新和卸载

```sh
gh skill update codex-subagent --dir "<SKILLS_DIR>"
```

卸载时移除安装目录中的 `codex-subagent` 子目录即可。已有 Codex 会话保存在 `$CODEX_HOME`（默认 `~/.codex`）中，不受影响。

## 开发与发布前验证

```sh
gh skill publish . --dry-run
python3 -B -m unittest discover -s tests -v   # Windows 下使用 python
```
