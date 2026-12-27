#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=15,<17"]
# ///
"""通过本机 Codex 共享 daemon 派发、巡检、插话、中止、等待与续办会话，统一输出 JSON。"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import select
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import UUID

EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max", "ultra")
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")

_WIN_AF_UNIX = 1
_WIN_UNIX_PATH_MAX = 108
_WSAEWOULDBLOCK = 10035
_WSAEINPROGRESS = 10036
_REEXEC_ENV = "CODEX_SUBAGENT_UV_REEXEC"


def emit_json(payload: dict[str, Any], exit_code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def format_resume_command(
    tid: str,
    *,
    archived: bool = False,
    codex_home_env: str | None = None,
    platform: str | None = None,
) -> str:
    env_home = os.environ.get("CODEX_HOME") if codex_home_env is None else codex_home_env
    target = sys.platform if platform is None else platform
    if archived:
        sep = "; " if target == "win32" else " && "
        base = f"codex unarchive {tid}{sep}codex resume {tid}"
    else:
        base = f"codex resume {tid}"
    if not env_home:
        return base
    resolved = str(Path(env_home).expanduser().resolve())
    if target == "win32":
        return f"$env:CODEX_HOME={_ps_quote(resolved)}; {base}"
    if archived:
        env_prefix = shlex.join(["env", f"CODEX_HOME={resolved}"])
        return f"{env_prefix} codex unarchive {tid} && {env_prefix} codex resume {tid}"
    return shlex.join(["env", f"CODEX_HOME={resolved}", "codex", "resume", tid])


def format_unarchive_command(tid: str, *, codex_home_env: str | None = None, platform: str | None = None) -> str:
    env_home = os.environ.get("CODEX_HOME") if codex_home_env is None else codex_home_env
    base = f"codex unarchive {tid}"
    if not env_home:
        return base
    resolved = str(Path(env_home).expanduser().resolve())
    target = sys.platform if platform is None else platform
    if target == "win32":
        return f"$env:CODEX_HOME={_ps_quote(resolved)}; {base}"
    return shlex.join(["env", f"CODEX_HOME={resolved}", "codex", "unarchive", tid])


def derive_default_title(prompt: str | None, max_len: int = 48) -> str | None:
    if not prompt:
        return None
    for raw_line in prompt.splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        return line if len(line) <= max_len else line[: max_len - 1].rstrip() + "…"
    return None


def resolve_codex_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
            / "Programs/OpenAI/Codex/bin/codex.exe",
            Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
            / "npm/codex.cmd",
            Path.home() / ".local/bin/codex.exe",
            Path.home() / ".local/bin/codex.cmd",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        raise FileNotFoundError("未找到可执行文件 codex，请确认已安装 Codex CLI 并在 PATH 中，或通过 --codex-bin 指定。")
    fallback = Path.home() / ".local/bin/codex"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError("未找到可执行文件 codex，请确认 ~/.local/bin 在 PATH 中或通过 --codex-bin 指定。")


def read_prompt(arg_prompt: str | None, opt_prompt: str | None) -> str:
    if opt_prompt is not None and arg_prompt not in (None, "-"):
        raise ValueError("请勿同时指定 --prompt 与位置参数 PROMPT。")
    chosen = opt_prompt if opt_prompt is not None else arg_prompt
    if chosen is not None and chosen != "-":
        if not chosen.strip():
            raise ValueError("任务指令不能为空。")
        return chosen
    if sys.stdin.isatty():
        raise ValueError("未提供任务指令：请传入位置参数、--prompt，或通过标准输入提供内容。")
    stdin_text = sys.stdin.read()
    if not stdin_text.strip():
        raise ValueError("标准输入中的任务指令为空。")
    return stdin_text


class _WinUnixSocket(socket.socket):
    """Windows Winsock AF_UNIX 套接字包装，兼容 websockets.sync.client.connect。"""

    def setsockopt(self, level: int, optname: int, value: Any, *args: Any) -> Any:
        if level == socket.IPPROTO_TCP and optname == socket.TCP_NODELAY:
            return None
        return super().setsockopt(level, optname, value, *args)


def _connect_win_af_unix(path: str, timeout: float = 10.0) -> socket.socket:
    path_bytes = path.encode("utf-8")
    if not path_bytes or len(path_bytes) >= _WIN_UNIX_PATH_MAX:
        raise ValueError(f"Unix 套接字路径长度超出 Windows AF_UNIX 限制（最大 107 字节）: {path}")
    sock = _WinUnixSocket(_WIN_AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        ws2.connect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
        ws2.connect.restype = ctypes.c_int
        ws2.WSAGetLastError.argtypes = []
        ws2.WSAGetLastError.restype = ctypes.c_int
        addr = struct.pack(f"<H{_WIN_UNIX_PATH_MAX}s", _WIN_AF_UNIX, path_bytes)
        rc = ws2.connect(sock.fileno(), addr, 2 + len(path_bytes) + 1)
        if rc != 0:
            err = ws2.WSAGetLastError()
            if err in (_WSAEWOULDBLOCK, _WSAEINPROGRESS):
                _, writable, exceptional = select.select([], [sock], [sock], timeout)
                if not writable and not exceptional:
                    raise TimeoutError(f"连接 Windows AF_UNIX 套接字超时: {path}")
                so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if so_err != 0:
                    raise OSError(so_err, f"连接本机共享 daemon 失败 (WSAError {so_err}): {path}")
            else:
                raise OSError(err, f"连接本机共享 daemon 失败 (WSAError {err}): {path}")
        sock.setblocking(True)
        return sock
    except Exception:
        sock.close()
        raise


def connect_daemon(endpoint: str, open_timeout: float = 10, max_size: int = 16 * 1024 * 1024) -> Any:
    from websockets.sync.client import connect, unix_connect

    if endpoint.startswith(("ws://", "wss://")):
        return connect(endpoint, open_timeout=open_timeout, max_size=max_size)
    if hasattr(socket, "AF_UNIX"):
        return unix_connect(endpoint, open_timeout=open_timeout, max_size=max_size)
    if sys.platform == "win32":
        sock = _connect_win_af_unix(endpoint, timeout=open_timeout)
        try:
            return connect("ws://localhost/", sock=sock, open_timeout=open_timeout, max_size=max_size)
        except Exception:
            sock.close()
            raise
    raise ValueError("当前平台 Python 不支持 AF_UNIX，且共享 daemon 未提供 ws:// 地址。")


def ensure_websockets() -> int | None:
    try:
        import websockets.sync.client  # noqa: F401
        return None
    except ImportError:
        if os.environ.get(_REEXEC_ENV):
            raise ValueError("uv 环境未能加载 Python websockets 15/16。") from None
        uv = shutil.which("uv")
        if uv is None:
            raise ValueError("本脚本需要 Python websockets 15/16 或 uv。") from None
        argv = [uv, "run", "--script", str(Path(__file__).resolve()), *sys.argv[1:]]
        env = dict(os.environ, **{_REEXEC_ENV: "1"})
        if sys.platform == "win32":
            return subprocess.run(argv, env=env).returncode
        os.execve(uv, argv, env)


class Rpc:
    def __init__(self, ws: Any):
        self.ws = ws
        self.sequence = 0
        self.call(
            "initialize",
            {
                "clientInfo": {"name": "codex-subagent", "version": "2"},
                "capabilities": {
                    "experimentalApi": True,
                    "optOutNotificationMethods": [
                        "item/agentMessage/delta",
                        "item/reasoning/summaryTextDelta",
                        "item/reasoning/summaryPartAdded",
                        "item/reasoning/textDelta",
                    ],
                },
            },
        )
        self.ws.send(json.dumps({"method": "initialized", "params": {}}))

    def call(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        self.sequence += 1
        self.ws.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        deadline = time.monotonic() + timeout
        while True:
            reply = json.loads(self.ws.recv(timeout=max(0.0, deadline - time.monotonic())))
            if reply.get("id") != self.sequence or "method" in reply:
                continue
            if "error" in reply:
                raise ValueError(f"{method}: {reply['error']}")
            return reply["result"]


def daemon_endpoint(binary: str, *, auto_start: bool) -> str:
    action = "start" if auto_start else "version"
    proc = subprocess.run(
        [binary, "app-server", "daemon", action],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or proc.stdout.strip() or f"codex app-server daemon {action} 失败。")
    try:
        endpoint = json.loads(proc.stdout).get("socketPath")
    except json.JSONDecodeError as exc:
        raise ValueError(f"无法解析 daemon 状态输出: {proc.stdout.strip()}") from exc
    if not endpoint:
        raise ValueError("本机共享 daemon 未运行。")
    return endpoint


def recent_turns(rpc: Rpc, tid: str, thread: dict[str, Any], limit: int = 4) -> dict[str, Any]:
    page = rpc.call(
        "thread/turns/list",
        {"threadId": tid, "limit": limit, "sortDirection": "desc", "itemsView": "full"},
    )
    turns: list[dict[str, Any]] = []
    all_touched: list[str] = []
    seen_touched: set[str] = set()
    for turn in reversed(page["data"]):
        messages: list[dict[str, Any]] = []
        turn_touched: list[str] = []
        turn_seen: set[str] = set()
        commands: list[dict[str, Any]] = []
        for item in turn["items"]:
            itype = item.get("type")
            if itype == "userMessage":
                messages.append({"role": "user", "content": item["content"]})
            elif itype == "agentMessage":
                messages.append({"role": "assistant", "text": item["text"]})
            elif itype == "fileChange":
                for change in item.get("changes") or []:
                    path = change.get("path") if isinstance(change, dict) else None
                    if isinstance(path, str) and path:
                        if path not in turn_seen:
                            turn_seen.add(path)
                            turn_touched.append(path)
                        if path not in seen_touched:
                            seen_touched.add(path)
                            all_touched.append(path)
            elif itype == "commandExecution":
                entry: dict[str, Any] = {}
                if isinstance(item.get("command"), str):
                    entry["command"] = item["command"]
                if isinstance(item.get("status"), str):
                    entry["status"] = item["status"]
                if item.get("exitCode") is not None:
                    entry["exit_code"] = item["exitCode"]
                if entry:
                    commands.append(entry)
        turn_entry: dict[str, Any] = {"id": turn["id"], "status": turn["status"], "messages": messages}
        if turn_touched:
            turn_entry["touched_files"] = turn_touched
        if commands:
            turn_entry["commands"] = commands
        turns.append(turn_entry)
    return {
        "thread_id": tid,
        "thread_status": thread["status"]["type"],
        "execution_dir": thread["cwd"],
        "turns": turns,
        "latest_turn_id": turns[-1]["id"] if turns else None,
        "touched_files": all_touched,
    }


def latest_turn_id(rpc: Rpc, tid: str) -> str | None:
    turns = rpc.call(
        "thread/turns/list",
        {"threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"},
    )["data"]
    return turns[0]["id"] if turns else None


def set_thread_name(rpc: Rpc, tid: str, name: str, *, retries: int = 1, delay: float = 0.25) -> str | None:
    last_err: str | None = None
    for attempt in range(max(1, retries)):
        try:
            rpc.call("thread/name/set", {"threadId": tid, "name": name})
            return None
        except Exception as exc:
            last_err = str(exc)
            if attempt + 1 < retries and ("is empty" in last_err or "rollout" in last_err):
                time.sleep(delay)
                continue
            return last_err
    return last_err


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(emit_json({"status": "ERROR", "error": message}, exit_code=2))


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        description="通过本机 Codex 共享 daemon 执行异步派发、等待、查看、插话、中止、续办、列出与重命名（统一输出 JSON）。",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True, metavar="<command>")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--codex-bin", help="指定 codex 可执行文件路径")

    p_start = sub.add_parser("start", help="在共享 daemon 启动新会话并开始首轮任务")
    add_common(p_start)
    p_start.add_argument("-C", "--workdir", default=".", help="目标工作目录（默认当前目录）")
    p_start.add_argument("-s", "--sandbox", choices=SANDBOX_CHOICES, default="workspace-write",
                         help="沙箱策略（默认 workspace-write；评审/排查用 read-only）")
    p_start.add_argument("-m", "--model", help="模型名称（默认沿用 $CODEX_HOME/config.toml）")
    p_start.add_argument("-e", "--effort", choices=EFFORT_CHOICES, help="思考强度")
    p_start.add_argument("-n", "--name", help="会话标题；未传时从首行指令派生")
    p_start.add_argument("--ephemeral", action="store_true", help="纯临时会话，不持久化到磁盘")
    p_start.add_argument("-p", "--prompt", help="任务指令文本；未指定时从位置参数或标准输入读取")
    p_start.add_argument("prompt_arg", nargs="?", help="任务指令（传 - 或留空则从标准输入读取）")

    p_wait = sub.add_parser("wait", help="等待活动回合结束，默认归档隐藏并返回最近对话、改动文件与执行命令")
    add_common(p_wait)
    p_wait.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_wait.add_argument("--limit", type=int, default=4, help="返回最近回合数（默认 4）")
    p_wait.add_argument("--keep", action="store_true", help="结束后保留在 Codex 正常会话列表，不自动归档")

    p_inspect = sub.add_parser("inspect", help="查看会话当前状态与最近对话")
    add_common(p_inspect)
    p_inspect.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_inspect.add_argument("--limit", type=int, default=4, help="返回最近回合数（默认 4）")

    p_steer = sub.add_parser("steer", help="向正在执行的回合追加/插话纠偏")
    add_common(p_steer)
    p_steer.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_steer.add_argument("--turn", help="只操作指定回合（未指定时取最近一轮）")
    p_steer.add_argument("-p", "--prompt", help="追加指令文本；未指定时从位置参数或标准输入读取")
    p_steer.add_argument("prompt_arg", nargs="?", help="追加指令（传 - 或留空则从标准输入读取）")

    p_cancel = sub.add_parser("cancel", help="中止当前正在执行的回合")
    add_common(p_cancel)
    p_cancel.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_cancel.add_argument("--turn", help="只中止指定回合（未指定时取最近一轮）")

    p_cont = sub.add_parser("continue", help="在已有会话上启动下一轮任务")
    add_common(p_cont)
    p_cont.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_cont.add_argument("--after-turn", help="可选：要求最近一轮 ID 与此一致才续跑")
    p_cont.add_argument("-p", "--prompt", help="续办指令文本；未指定时从位置参数或标准输入读取")
    p_cont.add_argument("prompt_arg", nargs="?", help="续办指令（传 - 或留空则从标准输入读取）")

    p_list = sub.add_parser("list", help="列出本机 Codex 共享 daemon 中的会话")
    add_common(p_list)
    p_list.add_argument("-C", "--workdir", default=".", help="按工作目录过滤（默认当前目录）")
    p_list.add_argument("--all", action="store_true", help="列出所有目录的会话（忽略 -C）")
    p_list.add_argument("--limit", type=int, default=20, help="最多返回的会话数（默认 20）")

    p_rename = sub.add_parser("rename", help="修改已有 Codex 会话标题")
    add_common(p_rename)
    p_rename.add_argument("--session", required=True, help="会话 thread_id（UUID）")
    p_rename.add_argument("-n", "--name", required=True, help="新会话标题")

    p_unarchive = sub.add_parser("unarchive", help="将已归档的子代理会话放回 Codex 正常列表供用户承接")
    add_common(p_unarchive)
    p_unarchive.add_argument("--session", required=True, help="会话 thread_id（UUID）")

    return parser


def handle_command(args: argparse.Namespace) -> int:
    reexec_rc = ensure_websockets()
    if reexec_rc is not None:
        return reexec_rc

    mode = args.subcommand
    binary = resolve_codex_bin(args.codex_bin)
    prompt = read_prompt(args.prompt_arg, args.prompt) if hasattr(args, "prompt") else None

    cwd: str | None = None
    tid: str | None = None
    if mode == "start":
        cwd = str(Path(args.workdir).expanduser().resolve())
        if not Path(cwd).is_dir():
            raise ValueError(f"工作目录不存在: {cwd}")
    elif mode == "list":
        if not args.all:
            cwd = str(Path(args.workdir).expanduser().resolve())
    else:
        tid = str(UUID(args.session))

    endpoint = daemon_endpoint(binary, auto_start=(mode not in ("steer", "cancel")))
    with connect_daemon(endpoint, open_timeout=10, max_size=16 * 1024 * 1024) as ws:
        rpc = Rpc(ws)

        if mode == "start":
            assert cwd is not None and prompt is not None
            params: dict[str, Any] = {
                "cwd": cwd,
                "sandbox": args.sandbox,
                "approvalPolicy": "never" if args.sandbox == "read-only" else "on-request",
                "approvalsReviewer": "auto_review",
            }
            if args.model:
                params["model"] = args.model
            if args.effort:
                params["config"] = {"model_reasoning_effort": args.effort}
            if args.ephemeral:
                params["ephemeral"] = True
            thread = rpc.call("thread/start", params)["thread"]
            tid = thread["id"]
            result: dict[str, Any] = {
                "thread_id": tid,
                "execution_dir": thread["cwd"],
                "resume_command": format_resume_command(tid),
            }
            try:
                turn = rpc.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]})
            except Exception as exc:
                return emit_json({**result, "status": "ERROR", "error": str(exc)}, exit_code=1)
            title = args.name or derive_default_title(prompt)
            if title and not args.ephemeral:
                warn = set_thread_name(rpc, tid, title, retries=4, delay=0.25)
                if warn:
                    result["rename_warning"] = warn
                else:
                    result["name"] = title
            return emit_json({**result, "status": "STARTED", "turn_id": turn["turn"]["id"]})

        if mode == "list":
            base_params: dict[str, Any] = {"limit": args.limit}
            if cwd is not None:
                base_params["cwd"] = cwd
            sessions: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for is_archived in (False, True):
                page = rpc.call("thread/list", {**base_params, "archived": is_archived})
                for item in page.get("data") or []:
                    item_id = item.get("id")
                    if not isinstance(item_id, str) or item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    sessions.append(
                        {
                            "thread_id": item_id,
                            "name": item.get("name"),
                            "preview": item.get("preview"),
                            "cwd": item.get("cwd"),
                            "thread_status": (item.get("status") or {}).get("type"),
                            "archived": is_archived,
                            "updated_at": item.get("updatedAt"),
                        }
                    )
            sessions.sort(key=lambda s: s.get("updated_at") or 0, reverse=True)
            return emit_json({"status": "SUCCESS", "workdir": cwd, "sessions": sessions[: args.limit]})

        assert tid is not None
        if mode == "inspect":
            thread = rpc.call("thread/read", {"threadId": tid})["thread"]
            return emit_json({**recent_turns(rpc, tid, thread, limit=args.limit), "status": "SUCCESS"})

        if mode == "wait":
            while True:
                thread = rpc.call("thread/read", {"threadId": tid})["thread"]
                status = thread["status"]["type"]
                if status in ("idle", "notLoaded"):
                    payload = {**recent_turns(rpc, tid, thread, limit=args.limit), "status": "READY"}
                    archived = False
                    if not args.keep and not thread.get("ephemeral"):
                        try:
                            rpc.call("thread/archive", {"threadId": tid})
                            archived = True
                        except Exception as exc:
                            payload["archive_warning"] = str(exc)
                    payload["archived"] = archived
                    if archived:
                        payload["unarchive_command"] = format_unarchive_command(tid)
                    payload["resume_command"] = format_resume_command(tid, archived=archived)
                    return emit_json(payload)
                if status != "active":
                    raise ValueError(f"当前会话状态为 {status}。")
                time.sleep(2)

        if mode == "steer":
            assert prompt is not None
            turn_id = args.turn or latest_turn_id(rpc, tid)
            if not turn_id:
                raise ValueError("会话没有可引导的回合。")
            reply = rpc.call(
                "turn/steer",
                {"threadId": tid, "expectedTurnId": turn_id, "input": [{"type": "text", "text": prompt}]},
            )
            return emit_json({"status": "STEERED", "thread_id": tid, "turn_id": reply["turnId"]})

        if mode == "cancel":
            turn_id = args.turn or latest_turn_id(rpc, tid)
            if not turn_id:
                raise ValueError("会话没有可中止的回合。")
            rpc.call("turn/interrupt", {"threadId": tid, "turnId": turn_id})
            return emit_json({"status": "CANCELLED", "thread_id": tid, "turn_id": turn_id})

        if mode == "rename":
            err = set_thread_name(rpc, tid, args.name, retries=1)
            if err:
                return emit_json({"status": "ERROR", "thread_id": tid, "name": args.name, "error": err}, exit_code=1)
            return emit_json({"status": "SUCCESS", "thread_id": tid, "name": args.name})

        if mode == "unarchive":
            already_visible = False
            try:
                rpc.call("thread/unarchive", {"threadId": tid})
            except Exception as exc:
                if "no archived rollout found" in str(exc):
                    rpc.call("thread/read", {"threadId": tid})
                    already_visible = True
                else:
                    raise
            return emit_json(
                {
                    "status": "SUCCESS",
                    "thread_id": tid,
                    "archived": False,
                    "already_visible": already_visible,
                    "resume_command": format_resume_command(tid, archived=False),
                }
            )

        # continue
        assert prompt is not None
        thread = rpc.call("thread/read", {"threadId": tid})["thread"]
        status = thread["status"]["type"]
        if status not in ("idle", "notLoaded"):
            raise ValueError(f"当前会话状态为 {status}，请等待完成或使用 steer/cancel。")
        if args.after_turn:
            current_latest = latest_turn_id(rpc, tid)
            if current_latest != args.after_turn:
                raise ValueError(f"最近回合已变化（当前为 {current_latest}），请先 inspect 核对。")
        if status == "notLoaded":
            try:
                rpc.call("thread/resume", {"threadId": tid})
            except Exception as exc:
                if "is archived" in str(exc):
                    rpc.call("thread/unarchive", {"threadId": tid})
                    rpc.call("thread/resume", {"threadId": tid})
                else:
                    raise
        turn = rpc.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]})
        return emit_json({"status": "STARTED", "thread_id": tid, "turn_id": turn["turn"]["id"]})


def main() -> int:
    args = build_parser().parse_args()
    try:
        return handle_command(args)
    except Exception as exc:
        return emit_json({"status": "ERROR", "error": str(exc)}, exit_code=2)


if __name__ == "__main__":
    sys.exit(main())
