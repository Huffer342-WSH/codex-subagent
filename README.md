# codex-subagent

English | [简体中文](README.zh-CN.md)

An Agent Skill that lets a host coding agent (such as Antigravity CLI / `agy`, Claude Code, or Cursor) delegate coding, independent review, debugging, and multi-turn iteration to your local **Codex CLI**, with live terminal takeover, automatic handback, mid-turn steering, cancellation, and cross-session resumption.

## Key Capabilities

- **Live shared-daemon mode (default)**: `dispatch` starts a Codex turn on the local shared daemon and immediately prints a copyable `takeover_command`. You can attach the native Codex TUI at any time (`attach`), steer an active turn (`steer`), interrupt it (`cancel`), and let the host agent wait via `reclaim` until both the terminal takeover and active turn finish.
- **Structured verification output**: `inspect` and `reclaim` return recent turns along with deduplicated `touched_files` and `commands` (command, status, exit code) so the host agent can independently verify edits and test runs.
- **Standalone exec mode**: `run` and `resume` support `--worktree` (parallel isolated edits in the same repo), `--add-dir`, `--profile`, `--output-schema`, `--search`, `-i` (images), and `--dry-run`, while preserving full stderr logs (`stderr_log`) on failure.
- **Cross-session lookup & diagnostics**: `list` tracks task titles, working directories, and Codex thread UUIDs in `${XDG_STATE_HOME:-$HOME/.local/state}/codex-subagent/sessions.sqlite3` (scoped by `CODEX_HOME`). `doctor` checks the local `codex` CLI, authentication status, `config.toml` defaults, shared daemon, and live-mode runtime dependencies.

## Prerequisites

- Python 3.10+
- Local [Codex CLI](https://github.com/openai/codex) installed and authenticated (`codex login`)
- A host agent that supports Agent Skills
- For live mode (`dispatch` / `steer` / `cancel` / `attach` / `reclaim` / `continue`): local Codex shared daemon plus `websockets` (15/16) or `uv` (which auto-provisions `websockets`)

## Installation

Install from GitHub with `gh skill install`, replacing `<SKILLS_DIR>` with your host agent's skill directory (for example `~/.gemini/config/skills`, `~/.agents/skills`, or `~/.claude/skills`):

```sh
gh skill install Huffer342-WSH/codex-subagent codex-subagent --dir "<SKILLS_DIR>"
```

If you have already cloned this repository, install from the local checkout:

```sh
gh skill install . codex-subagent --from-local --dir "<SKILLS_DIR>"
```

If `<SKILLS_DIR>/codex-subagent` already exists as a custom copy or symlink, verify which version you want to keep before installing. Start a new agent session to load the skill.

Verify your local environment at any time:

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" doctor
```

## Usage

In any host agent with this skill loaded, ask naturally:

> "Ask Codex to run a read-only review of the configuration loader in this repo."

> "Continue that review session and ask Codex to check empty-config handling as well."

The skill invokes `dispatch` by default and shows a `takeover_command` so you can open the live session in native Codex TUI whenever needed. While you watch or intervene, `reclaim` waits for your terminal to exit and the active turn to settle before handing control back to the host agent.

List recorded sessions for the current working directory:

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" list -C "$PWD"
```

Full command reference and workflow rules are documented in [skills/codex-subagent/SKILL.md](skills/codex-subagent/SKILL.md), or inspect them directly via the script:

```sh
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help live
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help exec
python3 "<SKILLS_DIR>/codex-subagent/scripts/codex_subagent.py" help util
```

## Update & Uninstall

Update an existing GitHub installation:

```sh
gh skill update codex-subagent --dir "<SKILLS_DIR>"
```

To uninstall, remove the `codex-subagent` directory from `<SKILLS_DIR>`. Your Codex conversations and local session index remain intact in user state directories and can be reused after reinstalling.

## Development & Verification

```sh
gh skill publish . --dry-run
python3 -B -m unittest discover -s tests -v
```
