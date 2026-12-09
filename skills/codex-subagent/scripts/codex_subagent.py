#!/usr/bin/env python3
"""调用本地 Codex CLI 执行任务、续办会话、设置会话标题或追加排队消息，统一输出 JSON。"""

from __future__ import annotations

import argparse
import json
import os
import selectors
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max", "ultra")
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")
APPROVAL_CHOICES = ("auto-review", "never", "on-request")


def toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def derive_default_title(prompt: str | None, max_len: int = 48) -> str | None:
    if not prompt:
        return None
    for raw_line in prompt.splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        if len(line) <= max_len:
            return line
        return line[: max_len - 1].rstrip() + "…"
    return None


def load_codex_defaults() -> dict[str, str | None]:
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    cfg_path = codex_home / "config.toml"
    defaults: dict[str, str | None] = {"model": None, "effort": None, "sandbox": None}
    if not cfg_path.is_file():
        return defaults
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except Exception:
        return defaults
    if tomllib is not None:
        try:
            data = tomllib.loads(raw)
            if isinstance(data.get("model"), str):
                defaults["model"] = data["model"]
            if isinstance(data.get("model_reasoning_effort"), str):
                defaults["effort"] = data["model_reasoning_effort"]
            if isinstance(data.get("sandbox_mode"), str):
                defaults["sandbox"] = data["sandbox_mode"]
            return defaults
        except Exception:
            pass
    # Python < 3.11 无内置 tomllib 时，仅扫描首个 [section] 之前的顶层字符串键值
    key_map = {
        "model": "model",
        "model_reasoning_effort": "effort",
        "sandbox_mode": "sandbox",
    }
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            break
        if "=" not in line:
            continue
        k, v = (part.strip() for part in line.split("=", 1))
        target = key_map.get(k)
        if target and len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            defaults[target] = v[1:-1]
    return defaults


def resolve_codex_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    found = shutil.which("codex")
    if found:
        return found
    fallback = Path.home() / ".local/bin/codex"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError("未找到可执行文件 codex，请确认 ~/.local/bin 在 PATH 中或通过 --codex-bin 指定。")


def read_prompt(arg_prompt: str | None, opt_prompt: str | None) -> str:
    if opt_prompt is not None and arg_prompt not in (None, "-"):
        raise ValueError("请勿同时指定 --prompt 与位置参数 PROMPT。")
    chosen = opt_prompt if opt_prompt is not None else arg_prompt
    if chosen is not None and chosen != "-":
        text = chosen.strip()
        if not text:
            raise ValueError("任务指令不能为空。")
        return chosen
    if sys.stdin.isatty():
        raise ValueError("未提供任务指令：请传入位置参数、--prompt，或通过标准输入（如 <<'TASK'）提供内容。")
    stdin_text = sys.stdin.read()
    if not stdin_text.strip():
        raise ValueError("标准输入中的任务指令为空。")
    return stdin_text


def thread_request(codex_bin: str, method: str, params: dict[str, Any],
                   timeout: float = 10.0) -> tuple[dict[str, Any], str | None]:
    proc = subprocess.Popen(
        [codex_bin, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    sel = selectors.DefaultSelector()
    assert proc.stdin is not None and proc.stdout is not None
    sel.register(proc.stdout, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout

    def send(payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def recv_until_id(target_id: int) -> dict[str, Any]:
        buf = ""
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            events = sel.select(timeout=remaining)
            if not events:
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("codex app-server 提前关闭了输出流。")
            buf += chunk.decode("utf-8", errors="replace")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == target_id:
                    return msg
        raise TimeoutError(f"等待 codex app-server 响应超时（>{timeout:.1f}s）。")

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "codex-subagent", "version": "1.0.0"}},
            }
        )
        init_resp = recv_until_id(1)
        if "error" in init_resp:
            return {}, f"initialize 失败: {init_resp['error']}"
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": method,
                "params": params,
            }
        )
        reply = recv_until_id(2)
        if "error" in reply:
            return {}, f"{method} 失败: {reply['error']}"
        result = reply["result"]
        if not isinstance(result, dict):
            return {}, f"{method} 返回无效结果。"
        return result, None
    except Exception as exc:
        return {}, str(exc)
    finally:
        sel.close()
        proc.stdout.close()
        try:
            proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def set_thread_name(codex_bin: str, thread_id: str, name: str) -> tuple[bool, str | None]:
    _, warning = thread_request(codex_bin, "thread/name/set", {"threadId": thread_id, "name": name})
    return warning is None, warning


def parse_jsonl_events(lines: Iterable[str], on_thread: Callable[[str], None]) -> dict[str, Any]:
    thread_id: str | None = None
    turn_status = "unknown"
    usage: dict[str, Any] | None = None
    last_agent_text: str | None = None
    errors: list[str] = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = evt.get("type")
        if etype == "thread.started":
            tid = evt.get("thread_id")
            if isinstance(tid, str) and tid:
                thread_id = tid
                on_thread(tid)
        elif etype == "item.completed":
            item = evt.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                last_agent_text = item["text"]
        elif etype == "turn.completed":
            turn_status = "completed"
            if isinstance(evt.get("usage"), dict):
                usage = evt["usage"]
        elif etype in ("turn.failed", "error"):
            turn_status = "failed"
            err_obj = evt.get("error") or evt.get("message") or evt
            errors.append(err_obj if isinstance(err_obj, str) else json.dumps(err_obj, ensure_ascii=False))

    return {
        "thread_id": thread_id,
        "turn_status": turn_status,
        "usage": usage,
        "last_agent_text": last_agent_text,
        "errors": errors,
    }


def emit_json(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def build_common_overrides(args: argparse.Namespace, is_resume: bool, effective_sandbox: str) -> list[str]:
    overrides: list[str] = []
    if args.effort:
        overrides.extend(["-c", f"model_reasoning_effort={toml_quote(args.effort)}"])
    if args.search:
        overrides.extend(["-c", f"web_search={toml_quote('live')}"])

    if is_resume:
        if args.sandbox:
            overrides.extend(["-c", f"sandbox_mode={toml_quote(args.sandbox)}"])
        if effective_sandbox == "read-only" or args.approval == "never":
            overrides.extend(["-c", f"approval_policy={toml_quote('never')}"])
        elif args.approval == "auto-review":
            overrides.extend(
                [
                    "-c",
                    f"approval_policy={toml_quote('on-request')}",
                    "-c",
                    f"approvals_reviewer={toml_quote('auto_review')}",
                ]
            )
        elif args.approval == "on-request":
            overrides.extend(["-c", f"approval_policy={toml_quote('on-request')}"])

    for item in args.config or []:
        overrides.extend(["-c", item])
    return overrides


def index_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    return state / "codex-subagent" / "sessions.sqlite3"


def codex_home() -> str:
    return str(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve())


def ensure_schema(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            home TEXT, thread_id TEXT, name TEXT, workdir TEXT, updated TEXT,
            PRIMARY KEY (home, thread_id))""")


def saved_sessions(workdir: str, name: str | None = None) -> list[dict[str, Any]]:
    path = index_path()
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as db:
        ensure_schema(db)
        db.row_factory = sqlite3.Row
        query = "SELECT thread_id, name, workdir, updated FROM sessions WHERE home=? AND workdir=?"
        params = [codex_home(), workdir]
        if name is not None:
            query += " AND name=?"
            params.append(name)
        return [dict(row) for row in db.execute(query + " ORDER BY updated DESC, thread_id", params)]


def remember_session(thread_id: str, name: str | None, workdir: str) -> None:
    path = index_path()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        ensure_schema(db)
        db.execute("""INSERT INTO sessions VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(home, thread_id) DO UPDATE SET
            name=COALESCE(excluded.name, sessions.name), updated=excluded.updated""",
            (codex_home(), thread_id, name, workdir))


def handle_run_or_resume(args: argparse.Namespace, is_resume: bool) -> int:
    codex_bin = resolve_codex_bin(args.codex_bin)
    prompt = read_prompt(args.prompt_arg, args.prompt)
    workdir = str(Path(args.workdir).expanduser().resolve())
    if not Path(workdir).is_dir():
        return emit_json({"status": "ERROR", "error": f"工作目录不存在: {workdir}"}, exit_code=2)

    if is_resume and args.task:
        matches = saved_sessions(workdir, args.task)
        if len(matches) != 1:
            return emit_json({
                "status": "ERROR", "error": "未找到任务" if not matches else "有同名任务，请用 --session 指定 UUID",
                "workdir": workdir, "matches": matches,
            }, exit_code=2)
        args.session = matches[0]["thread_id"]

    defaults = load_codex_defaults()
    effective_model = args.model or defaults["model"] or "default"
    effective_effort = args.effort or defaults["effort"] or "default"
    effective_sandbox = args.sandbox or defaults["sandbox"] or "workspace-write"
    git_entry = Path(workdir) / ".git"
    if not is_resume and effective_sandbox == "workspace-write" and not args.worktree and git_entry.is_symlink():
        return emit_json(
            {
                "status": "ERROR",
                "error": (
                    f"工作目录 {workdir} 的 .git 为符号链接（指向 {os.readlink(git_entry)}），"
                    "与 Codex workspace-write (bubblewrap) 只读挂载规则冲突。"
                    "请先征得用户授权后显式传入 -s danger-full-access，或改用 --worktree / 非符号链接 .git 目录。"
                ),
                "workdir": workdir,
                "sandbox": effective_sandbox,
            },
            exit_code=2,
        )

    cmd: list[str] = [codex_bin, "exec"]
    if is_resume:
        cmd.append("resume")
        if not args.cwd_only:
            cmd.append("--all")
    else:
        cmd.extend(["-C", workdir])
        cmd.extend(["-s", effective_sandbox])
        if effective_sandbox == "read-only" or args.approval == "never":
            cmd.extend(["-c", f"approval_policy={toml_quote('never')}"])
        elif args.approval == "auto-review":
            cmd.extend(
                [
                    "-c",
                    f"approval_policy={toml_quote('on-request')}",
                    "-c",
                    f"approvals_reviewer={toml_quote('auto_review')}",
                ]
            )
        elif args.approval == "on-request":
            cmd.extend(["-c", f"approval_policy={toml_quote('on-request')}"])

        for extra_dir in args.add_dir or []:
            cmd.extend(["--add-dir", str(Path(extra_dir).expanduser().resolve())])
        if getattr(args, "profile", None):
            cmd.extend(["-p", args.profile])

    if args.model:
        cmd.extend(["-m", args.model])
    if args.worktree:
        cmd.append("--worktree")
    if args.skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if args.ephemeral:
        cmd.append("--ephemeral")
    if args.output_schema:
        cmd.extend(["--output-schema", str(Path(args.output_schema).expanduser().resolve())])
    for img in args.image or []:
        cmd.extend(["-i", str(Path(img).expanduser().resolve())])

    cmd.extend(build_common_overrides(args, is_resume=is_resume, effective_sandbox=effective_sandbox))
    cmd.append("--json")

    if args.dry_run:
        preview_cmd = list(cmd) + ["-o", "<TEMP_LAST_MSG>"]
        if is_resume:
            if args.last:
                preview_cmd.extend(["--last", "-"])
            else:
                preview_cmd.extend([args.session, "-"])
        else:
            preview_cmd.append("-")
        return emit_json(
            {
                "status": "DRY_RUN",
                "mode": "resume" if is_resume else "run",
                "name": args.name,
                "workdir": workdir,
                "model": effective_model,
                "effort": effective_effort,
                "sandbox": effective_sandbox,
                "command": preview_cmd,
                "prompt_length": len(prompt),
            },
            exit_code=0,
        )

    with tempfile.NamedTemporaryFile(prefix="codex_last_msg_", suffix=".txt", delete=False) as tmp:
        last_msg_path = Path(tmp.name)
    with tempfile.NamedTemporaryFile(prefix="codex_stderr_", suffix=".log", delete=False) as stmp:
        stderr_log_path = Path(stmp.name)

    keep_stderr_log = False
    try:
        exec_cmd = list(cmd) + ["-o", str(last_msg_path)]
        if is_resume:
            if args.last:
                exec_cmd.extend(["--last", "-"])
            else:
                exec_cmd.extend([args.session, "-"])
        else:
            exec_cmd.append("-")

        index_warning = None
        effective_name = args.name or (None if is_resume else derive_default_title(prompt))

        def record_started(tid: str) -> None:
            nonlocal index_warning
            if args.ephemeral:
                return
            command = shlex.join(["env", f"CODEX_HOME={codex_home()}", codex_bin, "resume",
                                  "--include-non-interactive", tid])
            print(f"本轮结束后可在终端接管：{command}", file=sys.stderr, flush=True)
            try:
                remember_session(tid, effective_name, workdir)
            except (OSError, sqlite3.Error) as exc:
                index_warning = f"会话索引保存失败，请保留 thread_id: {exc}"

        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as task_input, stderr_log_path.open(
            mode="w+", encoding="utf-8", errors="replace"
        ) as stderr:
            task_input.write(prompt)
            task_input.seek(0)
            with subprocess.Popen(exec_cmd, stdin=task_input, stdout=subprocess.PIPE, stderr=stderr,
                                  cwd=workdir, text=True, encoding="utf-8", errors="replace") as proc:
                assert proc.stdout is not None
                parsed = parse_jsonl_events(proc.stdout, record_started)
            stderr_tail = ""
            if parsed["turn_status"] == "unknown":
                parsed["errors"].append("事件流结束，未收到 turn.completed。")
            failed = proc.returncode != 0 or parsed["turn_status"] != "completed"
            if failed:
                stderr.seek(0)
                stderr_content = stderr.read().strip()
                stderr_tail = "\n".join(stderr_content.splitlines()[-20:])
                keep_stderr_log = bool(stderr_content)
        last_msg = ""
        if last_msg_path.is_file():
            last_msg = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
        if not last_msg and parsed["last_agent_text"]:
            last_msg = parsed["last_agent_text"].strip()

        thread_id = parsed["thread_id"] or (args.session if is_resume and not args.last else None)
        result: dict[str, Any] = {
            "status": "ERROR" if failed else "SUCCESS",
            "name": effective_name,
            "workdir": workdir,
            "model": effective_model,
            "effort": effective_effort,
            "sandbox": effective_sandbox,
            "thread_id": thread_id,
            "turn_status": parsed["turn_status"],
            "response": last_msg,
        }
        if failed:
            result.update(exit_code=proc.returncode or 1, errors=parsed["errors"], stderr_tail=stderr_tail)
            if keep_stderr_log:
                result["stderr_log"] = str(stderr_log_path)
        else:
            result["usage"] = parsed["usage"]

        if args.worktree or is_resume:
            execution_dir = None
            warning = None
            if parsed["thread_id"] and not args.ephemeral:
                metadata, warning = thread_request(codex_bin, "thread/read", {"threadId": parsed["thread_id"]})
                thread = metadata.get("thread") if isinstance(metadata, dict) else None
                if isinstance(thread, dict) and isinstance(thread.get("cwd"), str):
                    execution_dir = thread["cwd"]
            result["execution_dir"] = execution_dir
            if not execution_dir:
                result["workdir_warning"] = warning or "无法确认会话执行目录。"
        else:
            result["execution_dir"] = workdir

        if args.name and thread_id and not args.ephemeral and not failed:
            _, warning = set_thread_name(codex_bin, thread_id, args.name)
            if warning:
                result["rename_warning"] = warning
        if index_warning:
            result["index_warning"] = index_warning
        return emit_json(result, exit_code=result.get("exit_code", 0))
    finally:
        last_msg_path.unlink(missing_ok=True)
        if not keep_stderr_log:
            stderr_log_path.unlink(missing_ok=True)


def handle_rename(args: argparse.Namespace) -> int:
    codex_bin = resolve_codex_bin(args.codex_bin)
    if args.dry_run:
        return emit_json(
            {
                "status": "DRY_RUN",
                "mode": "rename",
                "thread_id": args.session,
                "name": args.name,
            },
            exit_code=0,
        )
    ok, err = set_thread_name(codex_bin, args.session, args.name)
    if not ok:
        return emit_json(
            {"status": "ERROR", "thread_id": args.session, "name": args.name, "error": err},
            exit_code=1,
        )
    result = {"status": "SUCCESS", "thread_id": args.session, "name": args.name}
    if index_path().exists():
        try:
            with closing(sqlite3.connect(index_path())) as db, db:
                ensure_schema(db)
                db.execute("UPDATE sessions SET name=? WHERE home=? AND thread_id=?",
                           (args.name, codex_home(), args.session))
        except (OSError, sqlite3.Error) as exc:
            result["index_warning"] = str(exc)
    return emit_json(result)


def handle_queue(args: argparse.Namespace) -> int:
    codex_bin = resolve_codex_bin(args.codex_bin)
    message = read_prompt(args.prompt_arg, args.prompt)
    workdir = str(Path(args.workdir).expanduser().resolve())
    if not Path(workdir).is_dir():
        return emit_json({"status": "ERROR", "error": f"工作目录不存在: {workdir}"}, exit_code=2)
    cmd = [codex_bin, "queue", "-C", workdir, "--thread", args.session, "--message", message]
    if args.resume:
        cmd.append("--resume")
    for item in args.config or []:
        cmd.extend(["-c", item])
    if args.dry_run:
        return emit_json(
            {
                "status": "DRY_RUN",
                "mode": "queue",
                "workdir": workdir,
                "session": args.session,
                "resume": args.resume,
                "command": cmd,
            },
            exit_code=0,
        )
    proc = subprocess.run(cmd, cwd=workdir, text=True, capture_output=True)
    if proc.returncode != 0:
        return emit_json(
            {
                "status": "ERROR",
                "exit_code": proc.returncode,
                "session": args.session,
                "stderr": proc.stderr.strip(),
                "stdout": proc.stdout.strip(),
            },
            exit_code=proc.returncode,
        )
    return emit_json(
        {
            "status": "SUCCESS",
            "workdir": workdir,
            "session": args.session,
            "resume": args.resume,
            "output": (proc.stdout.strip() or proc.stderr.strip()),
        },
        exit_code=0,
    )


def handle_doctor(args: argparse.Namespace) -> int:
    issues: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {"codex_home": codex_home(), "defaults": load_codex_defaults()}

    try:
        codex_bin = resolve_codex_bin(args.codex_bin)
        report["codex_bin"] = codex_bin
    except FileNotFoundError as exc:
        report["codex_bin"] = None
        issues.append(str(exc))
        return emit_json({**report, "status": "ERROR", "issues": issues, "warnings": warnings}, exit_code=1)

    ver = subprocess.run([codex_bin, "--version"], text=True, capture_output=True)
    if ver.returncode == 0:
        report["codex_version"] = ver.stdout.strip()
    else:
        report["codex_version"] = None
        issues.append(f"codex --version 失败: {(ver.stderr or ver.stdout).strip()}")

    acct_res, acct_err = thread_request(codex_bin, "account/read", {"refreshToken": False})
    if acct_err:
        report["account"] = {"authenticated": False, "error": acct_err}
        warnings.append(f"无法读取登录状态（{acct_err}），如未登录请执行 codex login。")
    else:
        acct = acct_res.get("account") if isinstance(acct_res, dict) else None
        if isinstance(acct, dict):
            report["account"] = {
                "authenticated": True,
                "type": acct.get("type"),
                "plan_type": acct.get("planType"),
            }
        else:
            report["account"] = {"authenticated": False}
            issues.append("Codex 尚未登录，请先执行 codex login。")

    daemon_proc = subprocess.run([codex_bin, "app-server", "daemon", "version"], text=True, capture_output=True)
    if daemon_proc.returncode == 0:
        try:
            d_info = json.loads(daemon_proc.stdout)
            report["daemon"] = {"running": bool(d_info.get("socketPath")), "socket_path": d_info.get("socketPath")}
        except json.JSONDecodeError:
            report["daemon"] = {"running": False, "raw": daemon_proc.stdout.strip()}
            warnings.append("无法解析共享 daemon 状态，实时模式将在首次 dispatch 时自动启动。")
    else:
        report["daemon"] = {"running": False}
        warnings.append("共享 daemon 当前未运行，首次 dispatch 会自动启动。")

    has_ws = False
    try:
        import websockets  # noqa: F401
        has_ws = True
    except ImportError:
        pass
    uv_bin = shutil.which("uv")
    report["live_runtime"] = {"websockets": has_ws, "uv": uv_bin}
    if not has_ws and not uv_bin:
        warnings.append("缺少 Python websockets 且未检测到 uv，实时共享模式不可用（仍可使用 run/resume）。")

    status = "ERROR" if issues else ("WARN" if warnings else "OK")
    return emit_json({**report, "status": status, "issues": issues, "warnings": warnings}, exit_code=1 if issues else 0)


def add_shared_exec_flags(p: argparse.ArgumentParser, default_sandbox: str | None) -> None:
    p.add_argument("-n", "--name", help="任务名称；成功后同步写入 Codex 会话标题")
    p.add_argument("-C", "--workdir", default=".", help="工作目录（默认当前目录）")
    p.add_argument("-m", "--model", help="模型名称（默认沿用 $CODEX_HOME/config.toml）")
    p.add_argument("-e", "--effort", choices=EFFORT_CHOICES, help="思考强度")
    p.add_argument("-s", "--sandbox", choices=SANDBOX_CHOICES, default=default_sandbox, help="沙箱策略")
    p.add_argument(
        "--approval",
        choices=APPROVAL_CHOICES,
        default="auto-review",
        help="审批策略（默认 auto-review，避免挂起等待人工按键）",
    )
    p.add_argument("--worktree", action="store_true", help="在新托管 Git worktree 中隔离运行")
    p.add_argument("--skip-git-repo-check", action="store_true", help="允许在非 Git 仓库目录执行")
    p.add_argument("--search", action="store_true", help="启用实时联网搜索")
    p.add_argument("-i", "--image", action="append", help="附加图片路径（可重复）")
    p.add_argument("-c", "--config", action="append", help="附加 Codex 配置覆盖 key=value（可重复）")
    p.add_argument("--output-schema", help="约束最终回复 JSON 结构的 Schema 文件路径")
    p.add_argument("--ephemeral", action="store_true", help="不持久化会话记录到磁盘")
    p.add_argument("-p", "--prompt", help="任务指令文本；未指定时从位置参数或标准输入读取")
    p.add_argument("--codex-bin", help="指定 codex 可执行文件路径")
    p.add_argument("--dry-run", action="store_true", help="仅输出解析后的命令与配置 JSON，不实际执行")


MODULE_HELP: dict[str, str] = {
    "overview": """\
codex_subagent.py — 调用本地 Codex CLI 执行任务（除 attach、help/--help 外均输出 JSON）

按模块查看详细帮助:
  help live       实时共享会话（默认）：dispatch / inspect / steer / cancel / reclaim / continue / attach
  help exec       独立 exec 会话：run / resume / list（支持 --worktree / --add-dir / --output-schema 等）
  help util       辅助操作：rename / queue / doctor
  help <子命令>    或 <子命令> --help 查看单个命令的完整参数""",
    "live": """\
[live] 实时共享会话（基于本机共享 daemon，需 websockets 15/16，装有 uv 时自动准备）

典型流程: dispatch -> 展示 takeover_command -> 后台 reclaim -> 验收 -> 按需 continue -> reclaim

子命令:
  dispatch  -C <DIR> [-n <标题>] [-s workspace-write|read-only] [-e <强度>] [-m <模型>] [-p <指令>|stdin]
            启动会话并返回 STARTED、thread_id、turn_id、execution_dir、takeover_command。
  inspect   --session <UUID>
            查看当前状态与最近四轮对话（SUCCESS）。
  steer     --session <UUID> [--turn <turn_id>] [-p <指令>|stdin]
            向活动回合插话纠偏（STEERED）；传 --turn 防止回合已切换时误投递。
  cancel    --session <UUID> [--turn <turn_id>]
            中止正在执行的回合（CANCELLED）。
  reclaim   --session <UUID>
            阻塞等待人工 attach 终端退出且活动回合结束，返回 READY、turns（含每轮 status/touched_files/commands）与 latest_turn_id。
  continue  --session <UUID> --after-turn <latest_turn_id> [-p <指令>|stdin]
            在已核对的回合后启动下一轮（STARTED）；若回合变化或用户重新接管则报错，需重新 reclaim。
  attach    --session <UUID>
            在终端打开原生 Codex TUI 并持有人工控制锁（由 takeover_command 调用）。

查看单命令参数: help <dispatch|inspect|steer|cancel|reclaim|continue|attach>""",
    "exec": """\
[exec] 独立 exec 会话（适合 --worktree 并行改同一仓库、--add-dir、--skip-git-repo-check、--output-schema、-i 图片、--search、--dry-run）

子命令:
  run       -C <DIR> [-n <标题>] [-s workspace-write|read-only] [-e <强度>] [-m <模型>] [--worktree] [...] [-p <指令>|stdin]
            新建独立会话并等待完成；首轮默认 workspace-write（.git 为符号链接时报错，改用 --worktree 或经授权传 danger-full-access）。
  resume    -C <DIR> (--task <标题> | --session <UUID> | --last) [-s ...] [-e ...] [-m ...] [-p <指令>|stdin]
            续办已有会话；续办时显式沿用所需的 -s/-m/-e。同名冲突时按 matches 改用 --session <UUID>。
  list      -C <DIR>
            列出该派发目录已登记的会话（按 CODEX_HOME 隔离）。

输出字段: status(SUCCESS/ERROR/DRY_RUN)、thread_id、response、workdir、execution_dir；
          失败读 error / errors / stderr_tail；告警读 workdir_warning / index_warning / rename_warning。
终端接管: codex resume --include-non-interactive -C <DIR> <thread_id或标题>

查看单命令参数: help <run|resume|list>""",
    "util": """\
[util] 辅助操作

子命令:
  rename    --session <UUID> -n <新标题> [--dry-run]
            修改 Codex 会话标题并同步本地索引。
  queue     --session <UUID或标题> -C <DIR> [--resume] [-p <消息>|stdin] [--dry-run]
            向已有会话排队追加消息而不阻塞等待；返回 SUCCESS 仅表示入队，需检查 output 确认唤醒结果。
  doctor    [--codex-bin <PATH>]
            检查 codex CLI、登录状态、配置默认值、共享 daemon 与实时模式依赖（OK/WARN/ERROR）。

查看单命令参数: help <rename|queue|doctor>""",
}


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(emit_json({"status": "ERROR", "error": message}, exit_code=2))


def build_parser_with_subparsers() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    parser = JsonArgumentParser(
        description=MODULE_HELP["overview"],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="subcommand", required=True, metavar="<command>")
    subparsers_map: dict[str, argparse.ArgumentParser] = {}

    p_help = sub.add_parser("help", help="按模块或子命令查看帮助（live / exec / util / <子命令>）")
    p_help.add_argument("topic", nargs="?", help="模块名（live / exec / util）或具体子命令名")
    subparsers_map["help"] = p_help

    p_run = sub.add_parser("run", help="新建独立 Codex 会话并执行首轮任务")
    add_shared_exec_flags(p_run, default_sandbox="workspace-write")
    p_run.add_argument("--add-dir", action="append", help="额外授权可写目录（可重复）")
    p_run.add_argument("--profile", help="使用 $CODEX_HOME/config.toml 中定义的配置 profile")
    p_run.add_argument("prompt_arg", nargs="?", help="任务指令（传 - 或留空则从标准输入读取）")
    subparsers_map["run"] = p_run

    p_resume = sub.add_parser("resume", help="在已有独立 Codex 会话上继续多轮执行")
    session_group = p_resume.add_mutually_exclusive_group(required=True)
    session_group.add_argument("--session", help="原会话 thread_id（UUID）或精确会话标题")
    session_group.add_argument("--last", action="store_true", help="续办最近一次记录的会话")
    session_group.add_argument("--task", help="按当前工作目录和已登记的精确任务名续办")
    p_resume.add_argument("--cwd-only", action="store_true", help="仅在当前工作目录匹配会话（默认全局匹配 --all）")
    add_shared_exec_flags(p_resume, default_sandbox=None)
    p_resume.add_argument("prompt_arg", nargs="?", help="续办指令（传 - 或留空则从标准输入读取）")
    subparsers_map["resume"] = p_resume

    p_list = sub.add_parser("list", help="列出当前工作目录已登记的 Codex 会话")
    p_list.add_argument("-C", "--workdir", default=".", help="派发工作目录（默认当前目录）")
    subparsers_map["list"] = p_list

    p_rename = sub.add_parser("rename", help="修改已有 Codex 会话标题")
    p_rename.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_rename.add_argument("-n", "--name", required=True, help="新会话标题")
    p_rename.add_argument("--codex-bin", help="指定 codex 可执行文件路径")
    p_rename.add_argument("--dry-run", action="store_true", help="仅回显参数，不实际执行")
    subparsers_map["rename"] = p_rename

    p_queue = sub.add_parser("queue", help="向已有 Codex 会话排队追加消息")
    p_queue.add_argument("--session", required=True, help="会话 thread_id（UUID）或精确会话标题")
    p_queue.add_argument("-C", "--workdir", default=".", help="工作目录（默认当前目录）")
    p_queue.add_argument("--resume", action="store_true", help="排队后尝试唤醒本地 daemon 继续运行")
    p_queue.add_argument("-c", "--config", action="append", help="附加配置覆盖 key=value（可重复）")
    p_queue.add_argument("-p", "--prompt", help="排队消息文本；未指定时从位置参数或标准输入读取")
    p_queue.add_argument("--codex-bin", help="指定 codex 可执行文件路径")
    p_queue.add_argument("--dry-run", action="store_true", help="仅回显参数，不实际执行")
    p_queue.add_argument("prompt_arg", nargs="?", help="排队消息文本")
    subparsers_map["queue"] = p_queue

    p_doctor = sub.add_parser("doctor", help="检查本地 Codex CLI、认证状态、共享 daemon 与实时依赖")
    p_doctor.add_argument("--codex-bin", help="指定 codex 可执行文件路径")
    subparsers_map["doctor"] = p_doctor

    from codex_live import add_live_commands
    subparsers_map.update(add_live_commands(sub))
    return parser, subparsers_map


def build_parser() -> argparse.ArgumentParser:
    return build_parser_with_subparsers()[0]


def handle_help(subparsers_map: dict[str, argparse.ArgumentParser], topic: str | None) -> int:
    if not topic:
        print(MODULE_HELP["overview"])
        return 0
    if topic in ("live", "exec", "util"):
        print(MODULE_HELP[topic])
        return 0
    if topic in subparsers_map:
        print(subparsers_map[topic].format_help().rstrip())
        return 0
    return emit_json(
        {"status": "ERROR", "error": f"未知帮助主题: {topic}。可选模块: live, exec, util；或输入具体子命令名。"},
        exit_code=2,
    )


def main() -> int:
    parser, subparsers_map = build_parser_with_subparsers()
    args = parser.parse_args()
    try:
        if args.subcommand == "help":
            return handle_help(subparsers_map, args.topic)
        if args.subcommand == "list":
            workdir = str(Path(args.workdir).expanduser().resolve())
            return emit_json({"status": "SUCCESS", "sessions": saved_sessions(workdir)})
        if args.subcommand == "run":
            return handle_run_or_resume(args, is_resume=False)
        if args.subcommand == "resume":
            return handle_run_or_resume(args, is_resume=True)
        if args.subcommand == "rename":
            return handle_rename(args)
        if args.subcommand == "queue":
            return handle_queue(args)
        if args.subcommand == "doctor":
            return handle_doctor(args)
        from codex_live import handle_live
        return handle_live(args)
    except Exception as exc:
        return emit_json({"status": "ERROR", "error": str(exc)}, exit_code=2)


if __name__ == "__main__":
    sys.exit(main())
