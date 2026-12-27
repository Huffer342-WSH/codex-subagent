# codex-subagent

English | [简体中文](README.zh-CN.md)

A lightweight Agent Skill that lets a host coding agent (such as Antigravity / `agy`, Claude Code, or Cursor) delegate coding, independent review, debugging, and multi-turn iteration to your local **Codex CLI** via its shared daemon—adding mid-turn steering, cancellation, structured verification output, and effortless session reuse across Linux, macOS, and Windows.

## Design Philosophy

Instead of re-wrapping every `codex` CLI flag, this skill keeps a **single ~300-line script** solely for capabilities the raw CLI does not expose:

- **Async dispatch, auto-archive & structured results (`start` / `wait` / `inspect`)**: Launches a turn on the local shared daemon and summarizes recent turns with deduplicated `touched_files` and `commands` (command, status, exit code) without flooding host context with raw JSONL deltas. `wait` automatically archives completed sessions (`--keep` to skip, or `start --ephemeral` for zero-disk queries) so subagent runs do not clutter your normal Codex App sidebar.
- **Mid-turn control (`steer` / `cancel`)**: Steer an active turn with `turn/steer` (with optional `--turn` guard) or cleanly interrupt it with `turn/interrupt`.
- **Multi-turn & on-demand promotion (`continue` / `list` / `rename` / `unarchive`)**: Query Codex's own `thread/list` (both active and archived) directly by working directory, seamlessly `continue` archived sessions, rename threads, and promote any session into your normal Codex App list on demand via `unarchive` (or `codex unarchive <thread_id>`).
- **Native CLI for everything else**: Special flags (`--worktree`, `--output-schema`, `--add-dir`, `-i`, `--web-search`), `codex review`, and `codex doctor --json` are invoked directly via the native Codex CLI as guided in [SKILL.md](skills/codex-subagent/SKILL.md).

## Prerequisites

- Python 3.10+ (`python3` on Linux/macOS; `python` on Windows — avoid the Microsoft Store `python3` stub)
- Local [Codex CLI](https://github.com/openai/codex) installed and authenticated (`codex login`)
- Python `websockets` (15/16) or `uv` (which auto-provisions `websockets` via PEP 723 metadata). On Windows, the script connects to the local Codex shared daemon natively over Winsock `AF_UNIX`.

## Installation

Install from GitHub with `gh skill install`, replacing `<SKILLS_DIR>` with your host agent's skill directory (for example `~/.gemini/config/skills`, `~/.agents/skills`, or `~/.claude/skills`):

```sh
gh skill install Huffer342-WSH/codex-subagent codex-subagent --dir "<SKILLS_DIR>"
```

Or install from a local clone:

```sh
gh skill install . codex-subagent --from-local --dir "<SKILLS_DIR>"
```

Verify your local Codex installation and shared daemon:

```sh
codex doctor --json
codex app-server daemon version
```

## Usage

In any host agent with this skill loaded, ask naturally:

> "Ask Codex to run a read-only review of the configuration loader in this repo."

> "Steer that Codex turn to also check empty-config handling."

> "Cancel the current turn and list recent Codex sessions in this repo."

Inspect script subcommands directly:

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" --help   # use `python` on Windows
```

Full workflow rules and native CLI recipes are documented in [skills/codex-subagent/SKILL.md](skills/codex-subagent/SKILL.md).

## Update & Uninstall

```sh
gh skill update codex-subagent --dir "<SKILLS_DIR>"
```

To uninstall, remove the `codex-subagent` directory from `<SKILLS_DIR>`. Your Codex conversations remain intact in `$CODEX_HOME` (`~/.codex`).

## Development & Verification

```sh
gh skill publish . --dry-run
python3 -B -m unittest discover -s tests -v   # use `python` on Windows
```
