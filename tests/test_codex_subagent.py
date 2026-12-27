"""Cross-platform unit tests for codex_subagent.py."""
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "codex-subagent" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import codex_subagent as mod


def fake_websockets_modules(connect_mock=None, unix_connect_mock=None):
    client = types.ModuleType("websockets.sync.client")
    client.connect = connect_mock or Mock()
    client.unix_connect = unix_connect_mock or Mock()
    sync = types.ModuleType("websockets.sync")
    sync.client = client
    ws = types.ModuleType("websockets")
    ws.sync = sync
    return {"websockets": ws, "websockets.sync": sync, "websockets.sync.client": client}


class CodexSubagentTest(unittest.TestCase):
    def test_invalid_argument_returns_json(self):
        result = subprocess.run(
            [sys.executable, mod.__file__, "start", "-s", "invalid"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("invalid", payload["error"])

    def test_derive_default_title(self):
        self.assertEqual(mod.derive_default_title("\n  评审 SystemService HIL IO \n详情"), "评审 SystemService HIL IO")
        long_title = mod.derive_default_title("A" * 60, max_len=10)
        self.assertEqual(len(long_title), 10)
        self.assertTrue(long_title.endswith("…"))
        self.assertIsNone(mod.derive_default_title("   \n  "))

    def test_format_resume_command_by_platform(self):
        tid = "00000000-0000-4000-8000-000000000001"
        self.assertEqual(mod.format_resume_command(tid, codex_home_env="", platform="linux"), f"codex resume {tid}")
        self.assertEqual(mod.format_resume_command(tid, codex_home_env="", platform="win32"), f"codex resume {tid}")
        self.assertEqual(
            mod.format_resume_command(tid, archived=True, codex_home_env="", platform="linux"),
            f"codex unarchive {tid} && codex resume {tid}",
        )
        self.assertEqual(
            mod.format_resume_command(tid, archived=True, codex_home_env="", platform="win32"),
            f"codex unarchive {tid}; codex resume {tid}",
        )

        with tempfile.TemporaryDirectory() as temp:
            resolved = str(Path(temp).resolve())
            posix_cmd = mod.format_resume_command(tid, codex_home_env=temp, platform="linux")
            self.assertIn(f"CODEX_HOME={resolved}", posix_cmd)
            self.assertTrue(posix_cmd.endswith(f"codex resume {tid}"))

            win_cmd = mod.format_resume_command(tid, codex_home_env=temp, platform="win32")
            self.assertEqual(win_cmd, f"$env:CODEX_HOME='{resolved}'; codex resume {tid}")

    def test_recent_turns_orders_history_and_extracts_artifacts(self):
        rpc = Mock()
        rpc.call.return_value = {
            "data": [
                {
                    "id": "t2",
                    "status": "completed",
                    "items": [
                        {"type": "userMessage", "content": [{"type": "text", "text": "改用新范围"}]},
                        {"type": "fileChange", "changes": [{"path": "src/a.py"}, {"path": "src/b.py"}, {"path": "src/a.py"}]},
                        {"type": "commandExecution", "command": "pytest -q", "status": "completed", "exitCode": 0},
                        {"type": "agentMessage", "text": "已完成"},
                    ],
                },
                {"id": "t1", "status": "completed", "items": []},
            ]
        }
        state = mod.recent_turns(rpc, "session", {"status": {"type": "idle"}, "cwd": "/repo"})
        self.assertEqual([t["id"] for t in state["turns"]], ["t1", "t2"])
        self.assertEqual(state["latest_turn_id"], "t2")
        self.assertEqual(state["touched_files"], ["src/a.py", "src/b.py"])
        self.assertEqual(state["turns"][-1]["touched_files"], ["src/a.py", "src/b.py"])
        self.assertEqual(state["turns"][-1]["commands"], [
            {"command": "pytest -q", "status": "completed", "exit_code": 0},
        ])
        self.assertEqual(state["turns"][-1]["messages"], [
            {"role": "user", "content": [{"type": "text", "text": "改用新范围"}]},
            {"role": "assistant", "text": "已完成"},
        ])

    def test_rpc_steer_rejection_without_retry(self):
        ws = Mock()
        ws.recv.side_effect = list(map(json.dumps, [
            {"id": 1, "result": {}},
            {"method": "turn/completed"},
            {"id": 2, "error": {"message": "expectedTurnId mismatch"}},
        ]))
        rpc = mod.Rpc(ws)
        with self.assertRaisesRegex(ValueError, "expectedTurnId mismatch"):
            rpc.call("turn/steer", {"threadId": "session", "expectedTurnId": "old", "input": []})
        self.assertEqual(
            [json.loads(call.args[0])["method"] for call in ws.send.call_args_list],
            ["initialize", "initialized", "turn/steer"],
        )
        init_params = json.loads(ws.send.call_args_list[0].args[0])["params"]
        self.assertIn("item/agentMessage/delta", init_params["capabilities"]["optOutNotificationMethods"])

    def test_connect_daemon_adapters_and_win_af_unix_validation(self):
        fake_connect = Mock(return_value="ws-conn")
        fake_unix_connect = Mock(return_value="unix-conn")
        with patch.dict(sys.modules, fake_websockets_modules(fake_connect, fake_unix_connect)):
            self.assertEqual(mod.connect_daemon("ws://127.0.0.1:9999/"), "ws-conn")
            fake_connect.assert_called_once_with("ws://127.0.0.1:9999/", open_timeout=10, max_size=16 * 1024 * 1024)

            fake_connect.reset_mock()
            fake_sock = Mock()
            with patch.object(mod, "_connect_win_af_unix", return_value=fake_sock) as win_connect, \
                    patch.object(mod.sys, "platform", "win32"), \
                    patch.object(mod, "socket", types.SimpleNamespace()):
                self.assertEqual(mod.connect_daemon(r"C:\daemon.sock", open_timeout=5, max_size=1024), "ws-conn")
                win_connect.assert_called_once_with(r"C:\daemon.sock", timeout=5)
                fake_connect.assert_called_once_with("ws://localhost/", sock=fake_sock, open_timeout=5, max_size=1024)

            fake_unix_connect.reset_mock()
            with patch.object(mod, "socket", types.SimpleNamespace(AF_UNIX=1)):
                self.assertEqual(mod.connect_daemon("/tmp/daemon.sock", open_timeout=5, max_size=1024), "unix-conn")
                fake_unix_connect.assert_called_once_with("/tmp/daemon.sock", open_timeout=5, max_size=1024)

        with self.assertRaisesRegex(ValueError, "107"):
            mod._connect_win_af_unix("a" * 108)

        dummy_sock = mod._WinUnixSocket.__new__(mod._WinUnixSocket)
        self.assertIsNone(dummy_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, True))

    def test_ensure_websockets_reexec_windows_and_posix(self):
        missing = {"websockets": None, "websockets.sync": None, "websockets.sync.client": None}
        with patch.dict(sys.modules, missing), \
                patch.dict(os.environ, {mod._REEXEC_ENV: ""}, clear=False), \
                patch.object(mod.shutil, "which", return_value="/bin/uv"), \
                patch.object(mod.sys, "argv", ["codex_subagent.py", "list"]):
            with patch.object(mod.sys, "platform", "win32"), \
                    patch.object(mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)) as run_mock:
                self.assertEqual(mod.ensure_websockets(), 7)
                called_argv = run_mock.call_args.args[0]
                self.assertEqual(called_argv, ["/bin/uv", "run", "--script", str(Path(mod.__file__).resolve()), "list"])
                self.assertEqual(run_mock.call_args.kwargs["env"][mod._REEXEC_ENV], "1")

            with patch.object(mod.sys, "platform", "linux"), \
                    patch.object(mod.os, "execve") as execve_mock:
                mod.ensure_websockets()
                execve_mock.assert_called_once()
                self.assertEqual(execve_mock.call_args.args[0], "/bin/uv")
                self.assertEqual(execve_mock.call_args.args[2][mod._REEXEC_ENV], "1")

        with patch.dict(sys.modules, missing), \
                patch.dict(os.environ, {mod._REEXEC_ENV: "1"}, clear=False):
            with self.assertRaisesRegex(ValueError, "websockets"):
                mod.ensure_websockets()

    def test_set_thread_name_retries_transient_empty_rollout(self):
        rpc = Mock()
        rpc.call.side_effect = [
            ValueError("thread/name/set: rollout at foo.jsonl is empty"),
            {},
        ]
        with patch.object(mod.time, "sleep") as sleep_mock:
            err = mod.set_thread_name(rpc, "tid-1", "标题", retries=3, delay=0.01)
        self.assertIsNone(err)
        self.assertEqual(rpc.call.call_count, 2)
        sleep_mock.assert_called_once_with(0.01)

    def test_start_wait_continue_list_cancel_steer_rename_flow(self):
        tid = "00000000-0000-4000-8000-000000000010"
        with tempfile.TemporaryDirectory() as temp:
            resolved_temp = str(Path(temp).resolve())

            def run_cmd(cli_args, rpc_side_effect):
                ws_mock = MagicMock()
                ws_mock.__enter__.return_value = ws_mock
                rpc_mock = Mock()
                rpc_mock.call.side_effect = rpc_side_effect
                parsed = mod.build_parser().parse_args(cli_args)
                with patch.object(mod, "ensure_websockets", return_value=None), \
                        patch.object(mod, "daemon_endpoint", return_value="/tmp/d.sock"), \
                        patch.object(mod, "connect_daemon", return_value=ws_mock), \
                        patch.object(mod, "Rpc", return_value=rpc_mock), \
                        patch.object(mod.time, "sleep"):
                    with redirect_stdout(io.StringIO()) as out:
                        rc = mod.handle_command(parsed)
                return rc, json.loads(out.getvalue()), rpc_mock

            # start
            rc, payload, _ = run_cmd(
                ["start", "-C", temp, "-s", "read-only", "-n", "测试任务", "-p", "检查配置", "--codex-bin", "codex"],
                [
                    {"thread": {"id": tid, "cwd": resolved_temp}},
                    {"turn": {"id": "turn-1"}},
                    {},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "STARTED")
            self.assertEqual(payload["thread_id"], tid)
            self.assertEqual(payload["turn_id"], "turn-1")
            self.assertEqual(payload["name"], "测试任务")
            self.assertIn(f"codex resume {tid}", payload["resume_command"])

            # wait (active -> idle, auto-archives by default)
            rc, payload, rpc_mock = run_cmd(
                ["wait", "--session", tid, "--codex-bin", "codex"],
                [
                    {"thread": {"status": {"type": "active"}, "cwd": resolved_temp}},
                    {"thread": {"status": {"type": "idle"}, "cwd": resolved_temp}},
                    {"data": [{"id": "turn-1", "status": "completed", "items": [{"type": "agentMessage", "text": "OK"}]}]},
                    {},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "READY")
            self.assertEqual(payload["latest_turn_id"], "turn-1")
            self.assertTrue(payload["archived"])
            self.assertIn(f"codex unarchive {tid}", payload["unarchive_command"])
            self.assertEqual(rpc_mock.call.call_args_list[-1].args[0], "thread/archive")

            # wait --keep skips archive
            rc, payload, rpc_mock = run_cmd(
                ["wait", "--session", tid, "--keep", "--codex-bin", "codex"],
                [
                    {"thread": {"status": {"type": "idle"}, "cwd": resolved_temp}},
                    {"data": [{"id": "turn-1", "status": "completed", "items": [{"type": "agentMessage", "text": "OK"}]}]},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertFalse(payload["archived"])
            self.assertNotIn("thread/archive", [c.args[0] for c in rpc_mock.call.call_args_list])

            # continue (archived notLoaded -> auto-unarchive then resume then turn/start)
            rc, payload, rpc_mock = run_cmd(
                ["continue", "--session", tid, "-p", "继续修改", "--codex-bin", "codex"],
                [
                    {"thread": {"status": {"type": "notLoaded"}, "cwd": resolved_temp}},
                    ValueError(f"thread/resume: session {tid} is archived"),
                    {},
                    {},
                    {"turn": {"id": "turn-2"}},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "STARTED")
            self.assertEqual(payload["turn_id"], "turn-2")
            self.assertEqual(
                [c.args[0] for c in rpc_mock.call.call_args_list],
                ["thread/read", "thread/resume", "thread/unarchive", "thread/resume", "turn/start"],
            )

            # steer (auto-picks latest turn)
            rc, payload, _ = run_cmd(
                ["steer", "--session", tid, "-p", "先看边界", "--codex-bin", "codex"],
                [
                    {"data": [{"id": "turn-2"}]},
                    {"turnId": "turn-2"},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "STEERED")

            # cancel (explicit turn)
            rc, payload, _ = run_cmd(
                ["cancel", "--session", tid, "--turn", "turn-2", "--codex-bin", "codex"],
                [{}],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "CANCELLED")
            self.assertEqual(payload["turn_id"], "turn-2")

            # list (merges active + archived)
            rc, payload, _ = run_cmd(
                ["list", "-C", temp, "--codex-bin", "codex"],
                [
                    {"data": []},
                    {"data": [{"id": tid, "name": "测试任务", "preview": "检查配置", "cwd": resolved_temp,
                               "status": {"type": "notLoaded"}, "updatedAt": 12345}]},
                ],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "SUCCESS")
            self.assertEqual(payload["sessions"][0]["thread_id"], tid)
            self.assertEqual(payload["sessions"][0]["name"], "测试任务")
            self.assertTrue(payload["sessions"][0]["archived"])

            # rename
            rc, payload, _ = run_cmd(
                ["rename", "--session", tid, "-n", "新标题", "--codex-bin", "codex"],
                [{}],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "SUCCESS")
            self.assertEqual(payload["name"], "新标题")

            # unarchive (restores into normal Codex App list, idempotent when already visible)
            rc, payload, _ = run_cmd(
                ["unarchive", "--session", tid, "--codex-bin", "codex"],
                [{}],
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["status"], "SUCCESS")
            self.assertFalse(payload["archived"])
            self.assertFalse(payload["already_visible"])

            rc, payload, _ = run_cmd(
                ["unarchive", "--session", tid, "--codex-bin", "codex"],
                [ValueError("thread/unarchive: no archived rollout found"), {"thread": {"id": tid}}],
            )
            self.assertEqual(rc, 0)
            self.assertTrue(payload["already_visible"])


if __name__ == "__main__":
    unittest.main()
