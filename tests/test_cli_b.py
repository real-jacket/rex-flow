"""Stage B CLI parsing, delegation and permissions without Rex or model processes."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import cli
from rex_flow.agents import AgentSpec


class StageBCliTests(unittest.TestCase):
    def setUp(self):
        self.db_factory = self.enterContext(patch.object(cli, "Database", autospec=True))
        self.db = self.db_factory.return_value.__enter__.return_value
        self.db.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".cli-b-")))
        self.scheduler = self.enterContext(patch.object(cli, "scheduler", autospec=True))
        self.enterContext(patch.dict(os.environ, REX_FLOW_STATE_DIR=str(ROOT / "state")))
        os.environ.pop("REX_FLOW_ATTEMPT_TOKEN", None)
        self.task = "T-007"
        self.attempt = str(uuid4())
        self.ticket_args = ["_run-coder", self.task, "--attempt-id", self.attempt,
                            "--state-dir", str(ROOT / "ticket state")]

    def invoke(self, *args, role="human", token=None, code=0):
        stdout, stderr = StringIO(), StringIO()
        with patch.dict(os.environ, REX_FLOW_ROLE=role), redirect_stdout(stdout), redirect_stderr(stderr):
            if token is not None:
                os.environ["REX_FLOW_ATTEMPT_TOKEN"] = token
            result = cli.main(["--repo", str(ROOT), *args])
        self.assertEqual(result, code, (args, stdout.getvalue(), stderr.getvalue()))
        if result and args[0] != "doctor":
            self.assertEqual(stdout.getvalue(), "")
            return json.loads(stderr.getvalue())["error"]
        if stderr.getvalue():
            self.assertEqual(stdout.getvalue(), "")
            return json.loads(stderr.getvalue())["error"]
        return json.loads(stdout.getvalue())

    def test_doctor_returns_all_checks_even_when_blocked(self):
        checks = [{"name": "git", "ok": True, "reason": "ok"}]
        self.scheduler.doctor.return_value = checks
        self.assertEqual(self.invoke("doctor"), checks)
        checks.append({"name": "rex", "ok": False, "reason": "missing"})
        self.assertEqual(self.invoke("doctor", code=1), checks)
        self.scheduler.doctor.assert_called_with(ROOT)
        self.db_factory.assert_not_called()

    def test_apply_preset_passes_a_path_to_scheduler(self):
        self.scheduler.apply_preset.return_value = {"gate_version": "v2"}
        preset = ROOT / "presets" / "ai-finance-assistant.json"
        self.assertEqual(self.invoke("apply-preset", str(preset)), {"gate_version": "v2"})
        self.scheduler.apply_preset.assert_called_once_with(ROOT, preset)

    def test_dispatch_requires_session_or_explicit_local_and_no_unsafe_flags(self):
        self.assertIn("--launch-mode local", self.invoke("dispatch", self.task, code=2))
        self.invoke("dispatch", self.task, "--session-id", "  ", code=2)
        self.invoke("dispatch", self.task, "--launch-mode", "local", "--allow-unsafe-skip", code=2)
        self.scheduler.dispatch_coder.assert_not_called()
        self.scheduler.dispatch_coder.return_value = {"state": "coding"}
        result = self.invoke("dispatch", self.task, "--session-id", "rex1", "--cli", "codex",
                             "--model", "gpt-6.3-astra", "--effort", "ultra", role="lead")
        self.assertEqual(result, {"state": "coding"})
        self.scheduler.dispatch_coder.assert_called_once_with(
            self.db, self.task, session_id="rex1", launch_mode="tab",
            coder_spec=AgentSpec("codex", "gpt-6.3-astra", "ultra"))
        self.invoke("dispatch", self.task, "--launch-mode", "local")
        self.scheduler.dispatch_coder.assert_called_with(
            self.db, self.task, session_id=None, launch_mode="local", coder_spec=None)
        note = "复现滚动异常\n补回归测试"
        self.invoke("dispatch", self.task, "--launch-mode", "local", "--note", note, role="lead")
        self.scheduler.dispatch_coder.assert_called_with(
            self.db, self.task, session_id=None, launch_mode="local", coder_spec=None, note=note)

    def test_prepare_and_review(self):
        self.db.prepare.return_value = {"candidate_key": "K"}
        self.assertEqual(self.invoke("prepare", self.task), {"candidate_key": "K"})
        self.db.prepare.assert_called_once_with(self.task)
        self.invoke("review", self.task, "--model", "model", code=2)
        self.invoke("review", self.task, "--cli", "agy", "--effort", "high", code=2)
        self.scheduler.review_task.assert_not_called()
        self.scheduler.review_task.return_value = {"state": "verify_queued"}
        self.invoke("review", self.task)
        self.scheduler.review_task.assert_called_once_with(self.db, self.task, spec=None)
        self.invoke("review", self.task, "--cli", "agy", "--model", "gemini-3-pro")
        self.scheduler.review_task.assert_called_with(self.db, self.task, spec=AgentSpec("agy", "gemini-3-pro"))

    def test_verify_next_only_one_task_and_cleanup_only_explicit_paths(self):
        self.scheduler.process_verify_queue.return_value = []
        self.assertEqual(self.invoke("verify-next"), [])
        self.scheduler.process_verify_queue.assert_called_once_with(self.db, simulator_lease=None, limit=1)
        self.invoke("verify-next", "--simulator-udid", "test-device")
        self.scheduler.process_verify_queue.assert_called_with(
            self.db, simulator_lease={"udid": "test-device"}, limit=1)
        self.scheduler.cleanup_task.return_value = {"cleanup_state": "cleaned"}
        self.invoke("cleanup", self.task, "--allowed-generated-path", "out1", "--allowed-generated-path", "out2")
        self.scheduler.cleanup_task.assert_called_once_with(self.db, self.task,
                                                            allowed_generated_paths=["out1", "out2"])

    def test_ticket_sets_state_root_only_for_the_authorized_call(self):
        def run(db, tid, attempt):
            self.assertEqual(os.environ["REX_FLOW_STATE_DIR"], self.ticket_args[-1])
            self.assertNotIn("REX_FLOW_ATTEMPT_TOKEN", os.environ)
            return {"state": "checking"}

        self.scheduler.run_ticket.side_effect = run
        previous = os.environ["REX_FLOW_STATE_DIR"]
        self.invoke(*self.ticket_args[:-1], "relative", code=2)
        self.invoke(*self.ticket_args, role="lead", token="worker-token", code=3)
        self.db_factory.assert_not_called()
        self.assertEqual(self.invoke(*self.ticket_args, role="lead"), {"state": "checking"})
        self.scheduler.run_ticket.assert_called_once_with(self.db, self.task, self.attempt)
        self.assertEqual(os.environ["REX_FLOW_STATE_DIR"], previous)
        self.scheduler.run_ticket.side_effect = ValueError("expired")
        self.invoke(*self.ticket_args, code=1)
        self.assertEqual(os.environ["REX_FLOW_STATE_DIR"], previous)

    def test_workers_cannot_enter_management_commands(self):
        commands = [("apply-preset", "preset.json"), ("doctor",), ("dispatch", self.task),
                    ("reopen", self.task, "--reason", "修复"),
                    ("prepare", self.task), ("review", self.task), ("verify-next",),
                    ("cleanup", self.task), self.ticket_args]
        for role in ("coder", "reviewer", "verifier"):
            for command in commands:
                with self.subTest(role=role, command=command):
                    self.assertIn("权限", self.invoke(*command, role=role, token="attempt-token", code=3))
        self.db_factory.assert_not_called()
        self.assertFalse(self.scheduler.mock_calls)


if __name__ == "__main__":
    unittest.main()
