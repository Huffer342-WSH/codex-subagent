"""User-level session lookup without starting Codex."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "codex-subagent" / "scripts"))
import codex_subagent as skill


class SessionsTest(unittest.TestCase):
    def test_run_sandbox_requires_explicit_full_access(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"CODEX_HOME": temp}):
            Path(temp, "config.toml").write_text('sandbox_mode = "danger-full-access"\n')
            for flags, expected in [([], "workspace-write"), (["-s", "danger-full-access"], "danger-full-access")]:
                output = subprocess.check_output([
                    sys.executable, skill.__file__, "run", "-C", temp, "-p", "check",
                    "--codex-bin", "codex", "--dry-run", *flags,
                ])
                command = json.loads(output)["command"]
                self.assertEqual(command[command.index("-s") + 1], expected)

    def test_invalid_argument_returns_json(self):
        result = subprocess.run([sys.executable, skill.__file__, "run", "-s", "invalid"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("invalid", payload["error"])

    def test_incomplete_turn_keeps_thread_and_stderr(self):
        with tempfile.TemporaryDirectory() as temp:
            binary = Path(temp, "codex")
            binary.write_text("#!/bin/sh\necho '{\"type\":\"thread.started\",\"thread_id\":\"abc\"}'\necho interrupted >&2\n")
            binary.chmod(0o700)
            result = subprocess.run([
                sys.executable, skill.__file__, "run", "-C", temp, "-p", "check",
                "--ephemeral", "--codex-bin", str(binary),
            ], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "ERROR")
            self.assertEqual(payload["thread_id"], "abc")
            self.assertIn("turn.completed", payload["errors"][0])
            self.assertEqual(payload["stderr_tail"], "interrupted")

    def test_worktree_directory_comes_from_started_thread(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
            binary = Path(temp, "codex")
            binary.write_text("#!/bin/sh\necho '{\"type\":\"thread.started\",\"thread_id\":\"abc\"}'\n"
                              "echo '{\"type\":\"turn.completed\"}'\n")
            binary.chmod(0o700)
            args = skill.build_parser().parse_args(["run", "-C", temp, "--worktree", "-p", "check",
                                                    "--codex-bin", str(binary)])
            for metadata, directory in [({"thread": {"cwd": "/managed/repo"}}, "/managed/repo"), ({}, None), (None, None), ({"thread": None}, None)]:
                with patch.object(skill, "thread_request", return_value=(metadata, None)) as request:
                    with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                        self.assertEqual(skill.handle_run_or_resume(args, is_resume=False), 0)
                    request.assert_called_once_with(str(binary), "thread/read", {"threadId": "abc"})
                result = json.loads(output.getvalue())
                self.assertEqual(result["workdir"], temp)
                self.assertEqual(result["execution_dir"], directory)
                self.assertEqual("workdir_warning" in result, directory is None)

    def test_resume_across_processes_and_scopes(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "XDG_STATE_HOME": temp, "CODEX_HOME": temp + "/account-a",
        }):
            def call(mode, *args):
                result = subprocess.run(
                    [sys.executable, skill.__file__, mode, "-C", temp, *args],
                    text=True, capture_output=True,
                )
                return json.loads(result.stdout)

            def preview(*selector):
                return call("resume", *selector, "-p", "continue", "--dry-run", "--codex-bin", "codex")

            self.assertEqual(call("list")["sessions"], [])
            skill.remember_session("thread-a", "task", temp)
            skill.remember_session("thread-a", None, temp)
            skill.remember_session("thread-b", "task", "/another/project")
            self.assertEqual(preview("--task", "task")["command"][-2], "thread-a")
            self.assertEqual(preview("--session", "old-uuid")["command"][-2], "old-uuid")
            skill.remember_session("thread-c", "task", temp)
            self.assertEqual(len(preview("--task", "task")["matches"]), 2)
            with patch.dict(os.environ, {"CODEX_HOME": temp + "/account-b"}):
                self.assertEqual(call("list")["sessions"], [])
                self.assertEqual(preview("--task", "task")["status"], "ERROR")

    def test_symlink_git_blocks_run_but_allows_worktree_resume(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
            git_dir = Path(temp, "metadata")
            git_dir.mkdir()
            Path(temp, ".git").symlink_to(git_dir, target_is_directory=True)
            skill.remember_session("id", "managed", temp)
            common = ["-C", temp, "-s", "workspace-write", "--dry-run", "--codex-bin", "codex", "-p", "check"]
            for args, status in [(["run"], "ERROR"), (["run", "--worktree"], "DRY_RUN"),
                                 (["resume", "--task", "managed"], "DRY_RUN")]:
                proc = subprocess.run([sys.executable, skill.__file__, *args, *common], capture_output=True)
                self.assertEqual(json.loads(proc.stdout)["status"], status)

    def test_queue_rejects_missing_workdir_in_preview_and_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            for extra in [[], ["--dry-run"]]:
                result = subprocess.run([sys.executable, skill.__file__, "queue", "--session", "id",
                                         "-C", temp + "/missing", "-p", "test", "--codex-bin", "codex", *extra],
                                        capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn("工作目录不存在", json.loads(result.stdout)["error"])

    def test_noisy_app_server_and_null_result(self):
        with tempfile.TemporaryDirectory() as temp:
            binary = Path(temp, "codex")
            binary.write_text("""#!/usr/bin/env python3
import json, sys
sys.stderr.write("x" * (2 * 1024 * 1024))
for line in sys.stdin:
    req = json.loads(line)
    if "id" in req:
        print(json.dumps({"id": req["id"], "result": {} if req["id"] == 1 else None}), flush=True)
""")
            binary.chmod(0o700)
            result, warning = skill.thread_request(str(binary), "thread/read", {}, timeout=2)
            self.assertEqual(result, {})
            self.assertIn("无效结果", warning)

    def test_resume_respects_readonly_default_sandbox(self):
        with tempfile.TemporaryDirectory() as temp:
            codex_dir = Path(temp) / "codex-home"
            codex_dir.mkdir()
            (codex_dir / "config.toml").write_text('sandbox_mode = "read-only"\n', encoding="utf-8")
            with patch.dict(os.environ, {"XDG_STATE_HOME": temp, "CODEX_HOME": str(codex_dir)}):
                result = subprocess.run(
                    [
                        sys.executable, skill.__file__, "resume",
                        "-C", temp, "--session", "thread-ro",
                        "-p", "check", "--dry-run", "--codex-bin", "codex",
                    ],
                    text=True, capture_output=True,
                )
                payload = json.loads(result.stdout)
                self.assertEqual(payload["status"], "DRY_RUN")
                self.assertEqual(payload["sandbox"], "read-only")
                self.assertIn('approval_policy="never"', payload["command"])
                self.assertNotIn('approvals_reviewer="auto_review"', payload["command"])

    def test_modular_help_topics_and_unknown_topic(self):
        for args, expected in [
            (["help"], "help live"),
            (["help", "live"], "[live]"),
            (["help", "exec"], "[exec]"),
            (["help", "util"], "[util]"),
            (["help", "dispatch"], "--workdir"),
        ]:
            result = subprocess.run([sys.executable, skill.__file__, *args], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0)
            self.assertIn(expected, result.stdout)

        bad = subprocess.run([sys.executable, skill.__file__, "help", "nonexistent"], text=True, capture_output=True)
        self.assertEqual(bad.returncode, 2)
        payload = json.loads(bad.stdout)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("未知帮助主题", payload["error"])

    def test_default_title_and_profile_and_stderr_log_on_failure(self):
        self.assertEqual(skill.derive_default_title("\n  评审 SystemService HIL IO \n详情"), "评审 SystemService HIL IO")
        long_title = skill.derive_default_title("A" * 60, max_len=10)
        self.assertEqual(len(long_title), 10)
        self.assertTrue(long_title.endswith("…"))

        with tempfile.TemporaryDirectory() as temp:
            preview = subprocess.check_output([
                sys.executable, skill.__file__, "run", "-C", temp, "--profile", "fast",
                "-p", "check", "--codex-bin", "codex", "--dry-run",
            ])
            cmd = json.loads(preview)["command"]
            self.assertEqual(cmd[cmd.index("-p") + 1], "fast")

            binary = Path(temp, "codex")
            binary.write_text("#!/bin/sh\necho '{\"type\":\"thread.started\",\"thread_id\":\"t1\"}'\necho fatal_err >&2\nexit 1\n")
            binary.chmod(0o700)
            failed = subprocess.run([
                sys.executable, skill.__file__, "run", "-C", temp, "-p", "check",
                "--ephemeral", "--codex-bin", str(binary),
            ], text=True, capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            payload = json.loads(failed.stdout)
            self.assertIn("stderr_log", payload)
            log_path = Path(payload["stderr_log"])
            try:
                self.assertTrue(log_path.is_file())
                self.assertIn("fatal_err", log_path.read_text(encoding="utf-8"))
            finally:
                log_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
