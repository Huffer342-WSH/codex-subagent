---
name: codex-subagent
description: 调用本地 Codex CLI 作为子代理执行代码开发、独立评审、故障排查或多轮修改，支持异步派发、回合内追加插话、中止、结构化回收与跨会话复用。当用户要求交给 Codex 完成或复核任务、或续办已有 Codex 会话时使用。
---

# 用 Codex 作为子代理

通过轻量封装脚本 [codex_subagent.py](./scripts/codex_subagent.py) 连接本机 Codex 共享 daemon 执行任务，不要直接运行交互式 `codex` TUI。
- **脚本定位**：从当前 `SKILL.md` 所在目录定位绝对路径（下文记作 `<SKILL_DIR>/scripts/codex_subagent.py`），每次直接传绝对路径。
- **跨平台说明**：Linux / macOS 用 `python3`；Windows 用 `python`（勿用 Microsoft Store 的 `python3` 占位符），PowerShell 多行输入改用 `@' ... '@ | python ...` 或 `-p "..."`。实时协议需 Python `websockets`（15/16）或 `uv`（装有 `uv` 时自动准备；Windows 通过原生 Winsock `AF_UNIX` 连接共享 daemon）。
- **运行前提与输出**：`codex` 需要网络与 `$CODEX_HOME`（默认 `~/.codex`）；脚本除 `--help` 外均输出 JSON。

## 默认流程（共享 daemon 异步模式）

### 1. 启动任务并后台等待

```sh
python3 "<SKILL_DIR>/scripts/codex_subagent.py" start \
  -C "/path/to/repo" -n "修复 SystemService HIL IO 超时" -s "workspace-write" -e "high" <<'TASK'
1. 目标与背景：...
2. 允许修改的范围：...（不要修改范围外文件，不要创建 git commit）
3. 验证要求：运行对应测试并报告输出摘要与修改过的文件路径。
TASK
```

- **会话命名（`-n`）**：使用与用户对话一致的自然语言（如 `"评审 SystemService HIL IO"`），方便事后在终端复用；不要用全小写连字符 slug。
- **沙箱策略**：改代码用 `-s workspace-write`，评审/排查一律用 `-s read-only`（未经用户明确授权不传 `danger-full-access`）；评审提示词只给路径/diff/背景，不塞预设结论。
- 收到 `status == "STARTED"` 后保留 `thread_id` 与 `turn_id`，随即用宿主后台机制运行 `wait`（不要短间隔 `sleep` 轮询）：
  ```sh
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" wait --session "<thread_id>"
  ```
- **避免污染 Codex App 列表**：`wait` 完成后默认自动归档会话（`archived: true`），不会堆在普通打开的 Codex App 主列表里；若用户明确希望直接留在主列表，传 `wait --keep`；若是一次性不需复用的查询，可在 `start` 时传 `--ephemeral`。

### 2. 中途查看、追加插话或中止

```sh
python3 "<SKILL_DIR>/scripts/codex_subagent.py" inspect --session "<thread_id>"
python3 "<SKILL_DIR>/scripts/codex_subagent.py" steer --session "<thread_id>" --turn "<turn_id>" -p "先检查空配置处理"
python3 "<SKILL_DIR>/scripts/codex_subagent.py" cancel --session "<thread_id>" --turn "<turn_id>"
```

### 3. 独立验收与复用会话

- **必须独立验收**（回复只是 Codex 自述）：`wait` 返回 `status == "READY"`、`turns`、`touched_files` 与 `commands`。修改类结合 `touched_files` / `commands` 在 `execution_dir` 检查 `git status --short`、`git diff` 与关键测试；评审类核对源码与行号、剔除误报后再回复用户，且**呈现 findings 后默认停下来等待用户确认要修复哪些，不擅自改代码**。
- **失败不顶替**：Codex 调用失败或返回不完整时，如实汇报错误并停止，不要在主代理侧脑补或代写冒充 Codex 结果。
- **继续下一轮**：
  ```sh
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" continue \
    --session "<thread_id>" -p "按刚确认的范围继续修改"
  ```
  再后台运行 `wait`。
- **查找、重命名与放回 Codex 正常列表**：
  ```sh
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" list -C "/path/to/repo"            # 同时查活跃与已归档会话
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" rename --session "<thread_id>" -n "新会话标题"
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" unarchive --session "<thread_id>" # 放回 Codex App 正常列表供用户承接
  ```
- **跨对话复用**：新对话中用户要求继续之前的 Codex 任务时，先 `list -C "/path/to/repo"` 找对应 `thread_id`，再用 `continue`（已归档会话会自动先取消归档再续跑，跑完 `wait` 再自动归档）。
- **用户承接使用**：当用户希望把某个子代理会话转到正常 Codex App / TUI 中自己继续时，运行 `unarchive --session "<thread_id>"` 即可立刻放回 Codex 正常列表，或提供 `wait` 返回的 `unarchive_command` / `resume_command`。

## 原生 Codex CLI（脚本不重复封装的场景）

以下场景直接调用原生 `codex` CLI（不要猜测参数，可随时查 `codex <subcmd> --help`）：

- **特殊参数或无 daemon 兜底**（`--worktree` 并行改同一仓库、`--add-dir`、`--output-schema`、`-i` 图片、`--web-search live`、`--skip-git-repo-check`）：
  ```sh
  codex exec -C "/path/to/repo" -s workspace-write --approve-for-me --effort high -o "<tmp_last_msg>" - <<'TASK'
  ...
  TASK
  ```
  使用 `-o <tmp_last_msg>` 读取最终回复，避免流式输出撑爆上下文；只读任务改用 `-s read-only`。
- **一键代码评审**：`codex review --uncommitted` / `codex review --base main` / `codex review --commit <sha>`。
- **环境诊断**：`codex doctor --json` 与 `codex app-server daemon version`。
