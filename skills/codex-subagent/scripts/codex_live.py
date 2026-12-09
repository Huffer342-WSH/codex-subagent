# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=15,<17"]
# ///
"""共享本机 Codex daemon 的实时派发、引导和交接。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from uuid import UUID


def add_live_commands(sub):
    from codex_subagent import EFFORT_CHOICES, SANDBOX_CHOICES
    parsers = {}
    for name, help_text in [
        ("dispatch", "派发到共享 daemon，立即返回接管命令"),
        ("steer", "向正在执行的回合追加指令"),
        ("cancel", "中止当前正在执行的回合"),
        ("inspect", "查看共享会话状态和最近四轮输入输出"),
        ("attach", "在当前终端打开 Codex 并取得人工控制权"),
        ("reclaim", "等待人工交还和当前回合结束，返回最近输入输出"),
        ("continue", "根据已核对的回合启动下一轮"),
    ]:
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument("--codex-bin", help="指定 codex 可执行文件路径")
        if name == "dispatch":
            p.add_argument("-C", "--workdir", default=".", help="目标工作目录（默认当前目录）")
            p.add_argument("-s", "--sandbox", choices=SANDBOX_CHOICES, default="workspace-write",
                           help="沙箱策略（默认 workspace-write；评审/排查用 read-only）")
            p.add_argument("-m", "--model", help="模型名称（默认沿用 $CODEX_HOME/config.toml）")
            p.add_argument("-e", "--effort", choices=EFFORT_CHOICES, help="思考强度")
            p.add_argument("-n", "--name", help="任务标题；写入 Codex 标题并登记本地索引")
        else:
            p.add_argument("--session", type=str, required=True, help="共享会话 thread_id（UUID）")
        if name == "continue":
            p.add_argument("--after-turn", required=True, help="已核对的最后一轮 ID（reclaim 返回的 latest_turn_id）")
        if name in ("steer", "cancel"):
            p.add_argument("--turn", help="只操作指定回合（未指定时取最近一轮）")
        if name in ("dispatch", "steer", "continue"):
            p.add_argument("-p", "--prompt", help="指令文本；未指定时从标准输入（如 <<'TASK'）读取")
        parsers[name] = p
    return parsers


class Rpc:
    def __init__(self, socket):
        self.socket = socket
        self.sequence = 0
        self.call("initialize", {
            "clientInfo": {"name": "codex-subagent", "version": "1"},
            "capabilities": {
                "experimentalApi": True,
                "optOutNotificationMethods": [
                    "item/agentMessage/delta",
                    "item/reasoning/summaryTextDelta",
                    "item/reasoning/summaryPartAdded",
                    "item/reasoning/textDelta",
                ],
            },
        })
        self.socket.send(json.dumps({"method": "initialized", "params": {}}))

    def call(self, method, params):
        self.sequence += 1
        self.socket.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        deadline = time.monotonic() + 30
        while True:
            reply = json.loads(self.socket.recv(timeout=max(0, deadline - time.monotonic())))
            if reply.get("id") != self.sequence or "method" in reply:
                continue
            if "error" in reply:
                raise ValueError(f"{method}: {reply['error']}")
            return reply["result"]


@contextmanager
def control_lock(home, tid, wait):
    import fcntl
    directory = Path(home, "codex-subagent-control")
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / str(UUID(tid))).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ValueError("终端或其他交接操作正在控制会话。") from None
        yield lock


def recent(rpc, tid, thread):
    page = rpc.call("thread/turns/list", {"threadId": tid, "limit": 4, "sortDirection": "desc",
                                          "itemsView": "full"})
    turns = []
    all_touched = []
    seen_touched = set()
    for turn in reversed(page["data"]):
        messages = []
        turn_touched = []
        turn_seen = set()
        commands = []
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
                entry = {}
                if isinstance(item.get("command"), str):
                    entry["command"] = item["command"]
                if isinstance(item.get("status"), str):
                    entry["status"] = item["status"]
                if item.get("exitCode") is not None:
                    entry["exit_code"] = item["exitCode"]
                if entry:
                    commands.append(entry)
        turn_entry = {"id": turn["id"], "status": turn["status"], "messages": messages}
        if turn_touched:
            turn_entry["touched_files"] = turn_touched
        if commands:
            turn_entry["commands"] = commands
        turns.append(turn_entry)
    return {"thread_id": tid, "thread_status": thread["status"]["type"], "execution_dir": thread["cwd"],
            "turns": turns, "latest_turn_id": turns[-1]["id"] if turns else None,
            "touched_files": all_touched}


def handle_live(args):
    from codex_subagent import (
        codex_home,
        derive_default_title,
        emit_json,
        read_prompt,
        remember_session,
        resolve_codex_bin,
    )
    try:
        from websockets.sync.client import unix_connect
    except ImportError:
        uv = shutil.which("uv")
        if uv is None:
            raise ValueError("实时命令需要 Python websockets 15/16 或 uv。") from None
        os.execv(uv, [uv, "run", "--script", str(Path(__file__).resolve()), *sys.argv[1:]])

    mode = args.subcommand
    binary = resolve_codex_bin(args.codex_bin)
    home = codex_home()
    prompt = read_prompt(None, args.prompt) if hasattr(args, "prompt") else None
    if mode == "dispatch":
        cwd = str(Path(args.workdir).expanduser().resolve())
        if not Path(cwd).is_dir():
            raise ValueError(f"工作目录不存在: {cwd}")
    else:
        tid = str(UUID(args.session))
    daemon = subprocess.run([binary, "app-server", "daemon", "start" if mode == "dispatch" else "version"],
                            capture_output=True, text=True)
    if daemon.returncode:
        raise ValueError(daemon.stderr.strip() or daemon.stdout.strip())
    endpoint = json.loads(daemon.stdout).get("socketPath")
    if not endpoint:
        raise ValueError("本机共享 daemon 未运行。")

    with unix_connect(endpoint, open_timeout=10, max_size=16 * 1024 * 1024) as socket:
        rpc = Rpc(socket)
        if mode == "attach":
            cwd = rpc.call("thread/read", {"threadId": tid})["thread"]["cwd"]
            socket.close()
            with control_lock(home, tid, wait=False) as lock:
                os.chdir(cwd)
                os.set_inheritable(lock.fileno(), True)
                os.execvp(binary, [binary, "resume", "--remote", "unix://" + endpoint, tid])

        if mode == "dispatch":
            params = {"cwd": cwd, "sandbox": args.sandbox,
                      "approvalPolicy": "never" if args.sandbox == "read-only" else "on-request",
                      "approvalsReviewer": "auto_review"}
            if args.model:
                params["model"] = args.model
            if args.effort:
                params["config"] = {"model_reasoning_effort": args.effort}
            thread = rpc.call("thread/start", params)["thread"]
            tid = thread["id"]
            script = Path(__file__).with_name("codex_subagent.py").resolve()
            command = shlex.join(["env", f"CODEX_HOME={home}", sys.executable, str(script), "attach",
                                  "--session", tid, "--codex-bin", binary])
            result = {"thread_id": tid, "takeover_command": command, "execution_dir": thread["cwd"]}
            try:
                turn = rpc.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]})
            except Exception as exc:
                return emit_json(dict(result, status="ERROR", error=str(exc)), 1)
            print(f"终端接管：{command}", file=sys.stderr, flush=True)
            title = args.name or derive_default_title(prompt)
            try:
                remember_session(tid, title, cwd)
            except (OSError, sqlite3.Error) as exc:
                result["index_warning"] = str(exc)
            if title:
                try:
                    rpc.call("thread/name/set", {"threadId": tid, "name": title})
                    result["name"] = title
                except Exception as exc:
                    result["rename_warning"] = str(exc)
            return emit_json(dict(result, status="STARTED", turn_id=turn["turn"]["id"]))

        if mode == "inspect":
            thread = rpc.call("thread/read", {"threadId": tid})["thread"]
            return emit_json(dict(recent(rpc, tid, thread), status="SUCCESS"))
        if mode == "cancel":
            turn_id = args.turn
            if not turn_id:
                turns = rpc.call("thread/turns/list", {"threadId": tid, "limit": 1,
                                                       "sortDirection": "desc", "itemsView": "notLoaded"})["data"]
                turn_id = turns[0]["id"] if turns else None
            if not turn_id:
                raise ValueError("会话没有可中止的回合。")
            rpc.call("turn/interrupt", {"threadId": tid, "turnId": turn_id})
            return emit_json({"status": "CANCELLED", "thread_id": tid, "turn_id": turn_id})
        if mode == "steer":
            turn_id = args.turn
            if not turn_id:
                turns = rpc.call("thread/turns/list", {"threadId": tid, "limit": 1,
                                                       "sortDirection": "desc", "itemsView": "notLoaded"})["data"]
                turn_id = turns[0]["id"] if turns else None
            if not turn_id:
                raise ValueError("会话没有可引导的回合。")
            reply = rpc.call("turn/steer", {"threadId": tid, "expectedTurnId": turn_id,
                                            "input": [{"type": "text", "text": prompt}]})
            return emit_json({"status": "STEERED", "thread_id": tid, "turn_id": reply["turnId"]})

        if mode == "reclaim":
            while True:
                with control_lock(home, tid, wait=True):
                    thread = rpc.call("thread/read", {"threadId": tid})["thread"]
                    status = thread["status"]["type"]
                    if status in ("idle", "notLoaded"):
                        return emit_json(dict(recent(rpc, tid, thread), status="READY"))
                    if status != "active":
                        raise ValueError(f"当前会话状态为 {status}。")
                time.sleep(2)

        with control_lock(home, tid, wait=False):
            thread = rpc.call("thread/read", {"threadId": tid})["thread"]
            state = recent(rpc, tid, thread)
            if state["thread_status"] not in ("idle", "notLoaded"):
                raise ValueError(f"当前会话状态为 {state['thread_status']}。")
            if state["latest_turn_id"] != args.after_turn:
                raise ValueError("最近回合已变化，请重新读取会话。")
            if state["thread_status"] == "notLoaded":
                rpc.call("thread/resume", {"threadId": tid})
            turn = rpc.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]})
            return emit_json({"status": "STARTED", "thread_id": tid, "turn_id": turn["turn"]["id"]})


if __name__ == "__main__":
    from codex_subagent import main
    sys.exit(main())
