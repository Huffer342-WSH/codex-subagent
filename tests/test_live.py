import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/codex-subagent/scripts"))
from codex_live import Rpc, control_lock, recent


class LiveTest(unittest.TestCase):
    def test_human_reading_blocks_another_controller_until_exit(self):
        tid = "00000000-0000-4000-8000-000000000001"
        with tempfile.TemporaryDirectory() as home:
            with control_lock(home, tid, wait=False):
                with self.assertRaisesRegex(ValueError, "控制会话"):
                    with control_lock(home, tid, wait=False):
                        self.fail("第二个控制端取得了锁")
            with control_lock(home, tid, wait=False):
                pass

    def test_handoff_history_orders_user_inputs_and_replies(self):
        rpc = Mock()
        rpc.call.return_value = {"data": [
            {"id": "b", "status": "completed", "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "改用新范围"}]},
                {"type": "agentMessage", "text": "已调整"},
            ]},
            {"id": "a", "status": "completed", "items": []},
        ]}
        state = recent(rpc, "session", {"status": {"type": "idle"}, "cwd": "/repo"})
        self.assertEqual([t["id"] for t in state["turns"]], ["a", "b"])
        self.assertEqual(state["latest_turn_id"], "b")
        self.assertEqual(state["turns"][-1]["messages"], [
            {"role": "user", "content": [{"type": "text", "text": "改用新范围"}]},
            {"role": "assistant", "text": "已调整"},
        ])

    def test_steer_rejection_is_reported_without_retry_or_queue(self):
        socket = Mock()
        socket.recv.side_effect = map(json.dumps, [
            {"id": 1, "result": {}}, {"method": "turn/completed"},
            {"id": 2, "error": {"message": "expectedTurnId mismatch"}},
        ])
        rpc = Rpc(socket)
        with self.assertRaisesRegex(ValueError, "expectedTurnId mismatch"):
            rpc.call("turn/steer", {"threadId": "session", "expectedTurnId": "old", "input": []})
        self.assertEqual([json.loads(call.args[0])["method"] for call in socket.send.call_args_list],
                         ["initialize", "initialized", "turn/steer"])
        init_params = json.loads(socket.send.call_args_list[0].args[0])["params"]
        self.assertIn("item/agentMessage/delta", init_params["capabilities"]["optOutNotificationMethods"])

    def test_recent_extracts_touched_files_and_commands(self):
        rpc = Mock()
        rpc.call.return_value = {"data": [
            {"id": "t2", "status": "completed", "items": [
                {"type": "fileChange", "changes": [{"path": "src/a.py"}, {"path": "src/b.py"}, {"path": "src/a.py"}]},
                {"type": "commandExecution", "command": "pytest -q", "status": "completed", "exitCode": 0},
                {"type": "agentMessage", "text": "已完成修改并测试通过"},
            ]},
        ]}
        state = recent(rpc, "session", {"status": {"type": "idle"}, "cwd": "/repo"})
        self.assertEqual(state["touched_files"], ["src/a.py", "src/b.py"])
        self.assertEqual(state["turns"][0]["touched_files"], ["src/a.py", "src/b.py"])
        self.assertEqual(state["turns"][0]["commands"], [
            {"command": "pytest -q", "status": "completed", "exit_code": 0},
        ])
