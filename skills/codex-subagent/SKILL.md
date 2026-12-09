---
name: codex-subagent
description: 调用本地 Codex CLI 作为子代理执行代码开发、独立评审、故障排查或多轮修改，支持回合内插话、用户终端接管与自动交还、以及跨会话复用。当用户要求交给 Codex 完成或复核任务、或续办已有 Codex 会话时使用。
---

# 用 Codex 作为子代理

通过封装脚本 [codex_subagent.py](./scripts/codex_subagent.py) 调用本地 `codex`，不要直接运行交互式 `codex` TUI。
- **脚本定位**：从当前 `SKILL.md` 所在目录定位绝对路径（下文记作 `<SKILL_DIR>/scripts/codex_subagent.py`），每次直接传绝对路径。
- **运行前提**：`codex` 需要访问网络与 `$CODEX_HOME`（默认 `~/.codex`）；若宿主默认在无网络或受限沙箱中执行，先申请权限。
- **输出约定**：除 `attach` 与 `help`/`--help` 外，标准输出均为 JSON。

## 常见流程（实时共享模式，默认）

### 1. 创建会话并后台等待

```sh
python3 "<SKILL_DIR>/scripts/codex_subagent.py" dispatch \
  -C "/path/to/repo" -n "修复 SystemService HIL IO 超时" -s "workspace-write" -e "high" <<'TASK'
1. 目标与背景：...
2. 允许修改的范围：...（不要修改范围外文件，不要创建 git commit）
3. 验证要求：运行对应测试并报告输出摘要与修改过的文件路径。
TASK
```

- **会话命名（`-n`）**：使用与用户对话一致的自然语言正常书写（如中文用户写 `"评审 SystemService HIL IO"`，英文用户写 `"Review SystemService HIL IO"`），不要用全小写连字符 slug（如 `system-service-hil-io-review`）。
- 改代码用 `-s workspace-write`，评审/排查一律用 `-s read-only`（未经用户明确授权不传 `danger-full-access`）；评审提示词只给路径/diff/背景，不塞预设结论。
- 收到 `status == "STARTED"` 后，**立即把 `takeover_command` 原样展示给用户**，并保留 `thread_id`、`turn_id`。
- 随即用宿主后台机制运行 `reclaim` 等待完成（不要短间隔 `sleep` 轮询）：
  ```sh
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" reclaim --session "<thread_id>"
  ```

### 2. 中途查看、插话或中止

```sh
python3 "<SKILL_DIR>/scripts/codex_subagent.py" inspect --session "<thread_id>"
python3 "<SKILL_DIR>/scripts/codex_subagent.py" steer --session "<thread_id>" --turn "<turn_id>" -p "先检查空配置处理"
python3 "<SKILL_DIR>/scripts/codex_subagent.py" cancel --session "<thread_id>" --turn "<turn_id>"
```

### 3. 用户临时接管与自动交还

用户在终端执行 `takeover_command` 即可打开原生 Codex TUI 实时查看或干预。只要该接管终端未退出，`reclaim` 会一直等待；用户退出且当前回合结束后，`reclaim` 自动返回 `status == "READY"`、`turns`（检查每轮 `status`）与 `latest_turn_id`。

### 4. 独立验收与复用会话

- **必须独立验收**（回复只是 Codex 自述）：修改类结合返回的 `touched_files` / `commands` 在 `execution_dir` 检查 `git status --short`、`git diff` 与关键测试；评审类核对源码与行号、剔除误报后再回复用户，且**呈现 findings 后默认停下来等待用户确认要修复哪些，不擅自改代码**。
- **失败不顶替**：Codex 调用失败或返回不完整时，如实汇报错误与 `stderr_tail` / `stderr_log` 摘要并停止，不要在主代理侧脑补或代写冒充 Codex 结果。
- **继续下一轮**：核对完成后调用 `continue`，再后台运行 `reclaim`（若报回合已变或用户重新接管，重新 `reclaim`）：
  ```sh
  python3 "<SKILL_DIR>/scripts/codex_subagent.py" continue \
    --session "<thread_id>" --after-turn "<latest_turn_id>" -p "按刚确认的范围继续修改"
  ```
- **跨会话找回**：新对话中先运行 `list -C "/path/to/repo"` 按任务名查找 `thread_id`。

## 其他场景与按需查看帮助

需要 `--worktree`（并行修改同一仓库）、`--add-dir`、`--skip-git-repo-check`、`--output-schema`、`-i`（图片）、`--search`、`--dry-run` 或环境不支持共享 daemon 时，改用独立 `run` / `resume`。

详细参数、错误字段与辅助命令通过脚本分模块查看，不要猜测参数：

```sh
python3 "<SKILL_DIR>/scripts/codex_subagent.py" help live        # 实时派发 / 插话 / 中止 / 接管 / 交还
python3 "<SKILL_DIR>/scripts/codex_subagent.py" help exec        # 独立 run / resume / list
python3 "<SKILL_DIR>/scripts/codex_subagent.py" help util        # rename / queue / doctor
python3 "<SKILL_DIR>/scripts/codex_subagent.py" help <子命令>     # 单个子命令完整参数（等价于 <子命令> --help）
```
