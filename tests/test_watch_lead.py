"""Exercise the real CLI and SQLite with an offline Rex target."""

from contextlib import redirect_stderr, redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import cli, config, rex_bridge, watcher
from rex_flow.db import Database
from rex_flow.git_ops import git
from rex_flow.models import STATES, digest

SID, BID = "session:test", "block:lead"
KEY = digest([SID, BID])[:12]
CONSUMER = "watch-lead:" + KEY
WATCH = ("watch-lead", "--session-id", SID, "--lead-block", BID)


def reply(data=None, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(data) if data else "", "")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.runner = Mock()
        self.bridge = rex_bridge.RexBridge(self.runner, rex_bin="mock rex")
        self.view = {"session_id": SID, "windows": [{}, {"layers": [
            {"blocks": [{"block_id": BID + "-other"}]}, {"blocks": [{"block_id": BID}]}]}]}

    def test_stdin_and_submit_are_pinned(self):
        text = "-s other\n中文" * 1000
        self.runner.side_effect = [reply(self.view), reply(), reply()]
        result = self.bridge.send_prompt(SID, BID, text)
        self.assertEqual(result, dict(session_id=SID, block_id=BID, submitted=True, chars=len(text)))
        view, send, submit = self.runner.call_args_list
        base = ["mock rex", "--autostart=false"]
        self.assertEqual(view.args[0], base + ["api", "call", "-s", SID, "session.view", "{}"])
        self.assertEqual(send.args[0], base + ["send", "-s", SID, "-b", BID])
        self.assertEqual(send.kwargs["input"], text)
        self.assertNotIn("stdin", send.kwargs)
        self.assertFalse(send.kwargs.get("shell"))
        self.assertEqual(submit.args[0], base + ["send-key", "-s", SID, "-b", BID, "enter"])
        self.runner.side_effect = [reply(self.view), reply()]
        self.assertFalse(self.bridge.send_prompt(SID, BID, text, submit=False)["submitted"])

    def test_missing_block_or_mismatched_session_never_sends(self):
        for view, target in ((self.view, "block:lea"), (dict(self.view, session_id="session:other"), BID),
                             (dict(self.view, windows=None), BID), ({"focused_block_id": BID}, BID)):
            self.runner.return_value = reply(view)
            self.assertFalse(self.bridge.block_exists(SID, target))
            with self.assertRaisesRegex(rex_bridge.RexError, "目标窗格不存在于指定会话"):
                self.bridge.send_prompt(SID, target, "test")
        self.assertTrue(all(c.args[0][2] == "api" for c in self.runner.call_args_list))

    def test_invalid_inputs_and_partial_delivery(self):
        for args in (("", BID, "a"), (SID, "-b", "a"), (SID, BID, "\0"), (SID, BID, " "), (SID, BID, None)):
            with self.assertRaises(rex_bridge.RexError):
                self.bridge.send_prompt(*args)
        self.runner.assert_not_called()
        for results in ([reply(self.view), reply(code=1)], [reply(self.view), reply(), reply(code=1)]):
            self.runner.reset_mock()
            self.runner.side_effect = results
            with self.assertRaises(rex_bridge.RexError):
                self.bridge.send_prompt(SID, BID, "test")
            self.assertEqual(self.runner.call_count, len(results))


class ProjectTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".lead-")))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": str(root), "HOME": str(root),
            "REX_FLOW_STATE_DIR": str(root / "state"), "REX_FLOW_ROLE": "human",
        }, clear=True))
        self.repo = root / "示例 项目"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "Watch")
        git(self.repo, "config", "user.email", "watch@example.invalid")
        git(self.repo, "commit", "--allow-empty", "-qm", "初始")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))
        self.bridge = Mock(spec=rex_bridge.RexBridge)
        self.bridge.block_exists.return_value = True
        self.bridge.send_prompt.return_value = {"submitted": True}
        self.enterContext(patch.object(watcher, "rex_bridge", self.bridge))

    def command(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = cli.main(["--repo", str(self.repo), *args])
        self.assertEqual(actual, code, (out.getvalue(), err.getvalue()))
        self.assertFalse((out if code else err).getvalue())
        return json.loads((err if code else out).getvalue())

    def once(self, **options):
        return watcher.watch_lead(self.db, SID, BID, once=True,
                                  **dict({"debounce": 0, "poll_timeout": 0.005}, **options))

    def start_coder(self):
        self.db.add("修复重试", owned_paths=["a"])
        self.tree = self.repo.parent / "coder"
        git(self.repo, "worktree", "add", "-qb", "flow/T-001", str(self.tree))
        return self.db.start_attempt("T-001", "coder", git(self.tree, "rev-parse", "HEAD"),
                                     worktree=self.tree, task_ref="flow/T-001")

    def test_coder_done_repeat_preserves_attempt_and_wakes_latest(self):
        attempt = self.start_coder()
        before = self.db.task("T-001")
        with patch.dict(os.environ, REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN=attempt["token"]):
            for summary in ("旧" * 250, "\x1b[32m新提交\x1b[0m\n\x1b]0;隐藏\x07已验证\u202e"):
                (self.tree / "a").write_text(summary)
                git(self.tree, "add", "a")
                git(self.tree, "commit", "-qm", "修改")
                result = self.command("coder-done", "--summary", summary)
                event = self.db.wait_events()[-1]
                payload = dict(head_sha=git(self.tree, "rev-parse", "HEAD"), round=1, summary=summary[:200])
                self.assertEqual(result, dict(task_id="T-001", kind="coder_ready", **payload))
                self.assertEqual(event["kind"], "coder_ready")
                self.assertEqual(event["payload"], payload)
                self.assertEqual(self.db.task("T-001"), before)
                self.assertEqual(self.db.validate_token("coder", attempt["token"]), "T-001")
        self.assertEqual(self.once(from_seq=0)["tasks"], ["T-001"])
        prompt = self.bridge.send_prompt.call_args.args[2]
        for text in ("修复重试", "flow/T-001", payload["head_sha"][:12], "新提交 已验证", "保留任务 Tab", "向用户汇报"):
            self.assertIn(text, prompt)
        self.assertNotRegex(prompt, r"旧|隐藏|\x1b|\x07|\u202e")
        self.db.stop_attempt("T-001", attempt["attempt_id"])
        self.assertFalse(self.once(from_seq=0, events="coder_ready")["sent"])
        self.bridge.send_prompt.assert_called_once()

    def test_coder_done_rejects_dirty_wrong_task_role_and_expired_token(self):
        attempt = self.start_coder()
        token = attempt["token"]
        for role in ("human", "lead", "reviewer", "verifier", "coder"):
            with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN=token):
                if role == "human":
                    del os.environ["REX_FLOW_ATTEMPT_TOKEN"]
                if role == "coder":
                    os.environ["REX_FLOW_ATTEMPT_TOKEN"] = "invalid"
                self.command("coder-done", code=3)
        with patch.dict(os.environ, REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN=token):
            with self.assertRaises(PermissionError):
                self.db.notify_coder_ready("T-002", token=token)
            (self.tree / "a").write_text("未提交")
            self.assertIn("git commit", self.command("coder-done", code=1)["error"])
            git(self.tree, "add", "a")
            self.assertIn("git commit", self.command("coder-done", code=1)["error"])
        self.db.stop_attempt("T-001", attempt["attempt_id"])
        with patch.dict(os.environ, REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN=token):
            self.command("coder-done", code=3)
        self.assertNotIn("coder_ready", [e["kind"] for e in self.db.wait_events()])

    def test_update_replaces_preserves_and_clears(self):
        self.db.add("上游")
        old = self.db.add("快速录入")
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            new = self.command("update", "T-002", "--title", "修复", "--brief", "第一行\n第二行",
                               "--owned-path", "web/a", "--owned-path", "New.swift",
                               "--shared-resource", "manual", "--shared-resource", "manual",
                               "--depends-on", "T-001", "--depends-on", "T-001", "--ui-scope", "ios")
        self.assertEqual(new["version"], old["version"] + 1)
        self.assertEqual(new["brief_digest"], digest(["修复", "第一行\n第二行", ["New.swift", "web/a"],
                                                     ["manual", "xcode_project"], ["T-001"], "ios"]))
        self.assertEqual(new["required_scopes"], ["ios", "web"])
        self.assertEqual(new["depends_on"], ["T-001"])
        self.assertEqual(new["shared_resources"], ["manual", "xcode_project"])
        event = self.db.wait_events()[-1]
        self.assertEqual(event["kind"], "updated")
        self.assertEqual(event["payload"]["fields"],
                         ["brief", "depends_on", "owned_paths", "shared_resources", "title", "ui_scope"])
        kept = self.command("update", "T-002", "--clear-shared-resources")
        self.assertEqual(kept["shared_resources"], ["xcode_project"])
        self.assertEqual(kept["owned_paths"], new["owned_paths"])
        cleared = self.command("update", "T-002", "--clear-owned-paths", "--clear-depends-on",
                               "--clear-shared-resources", "--ui-scope", "none")
        for key in ("owned_paths", "depends_on", "shared_resources", "required_scopes"):
            self.assertEqual(cleared[key], [])
        self.assertEqual(cleared["brief"], new["brief"])

    def test_invalid_update_rolls_back_and_clear_flags_are_exclusive(self):
        before = self.db.add("先做")
        self.db.add("后做", depends_on=["T-001"])
        for fields in ({}, {"title": " "}, {"ui_scope": "bad"}, {"owned_paths": ["../outside"]},
                       {"depends_on": ["T-001"]}, {"depends_on": ["T-002"]}, {"depends_on": ["T-999"]}):
            with self.assertRaises(ValueError):
                self.db.update("T-001", **fields)
        self.command("update", "T-001", code=2)
        for flag, clear in (("owned-path", "owned-paths"), ("shared-resource", "shared-resources"),
                            ("depends-on", "depends-on")):
            self.command("update", "T-001", "--" + flag, "a", "--clear-" + clear, code=2)
        self.assertEqual(self.db.task("T-001"), before)
        self.assertEqual(len(self.db.wait_events()), 2)

    def test_unavailable_dependencies_block_and_new_brief_invalidates_approval(self):
        self.db.add("已取消")
        self.db.cancel("T-001")
        self.db.add("失败")
        self.db.fail("T-002", "失败原因")
        for upstream in ("T-001", "T-002", "T-003"):
            task = self.db.add("受影响")
            blocked = self.db.update(task["task_id"], depends_on=[upstream])
            self.assertEqual(blocked["state"], "blocked")
            self.assertEqual(blocked["blocked_reason"], "dependency_unavailable:" + upstream)
        self.db.add("设计", ui_scope="v8")
        self.db.approve_design("T-006", "1")
        self.assertIsNone(self.db.update("T-006", brief="已变更")["design_approval_id"])

    def test_only_idle_queued_is_editable(self):
        self.db.add("任务")
        for state in STATES - {"queued"}:
            self.db.conn.execute("UPDATE tasks SET state=?", (state,))
            with self.assertRaisesRegex(ValueError, "queued"):
                self.db.update("T-001", title="不可修改")
        self.db.conn.execute("UPDATE tasks SET state='queued'")
        self.db.conn.execute("INSERT INTO attempts VALUES ('a','T-001','coder',1,'s','b',NULL,'h','active',1)")
        with self.assertRaisesRegex(ValueError, "活动"):
            self.db.update("T-001", brief="不可修改")

    def test_worker_roles_and_tokens_denied_before_rex(self):
        self.db.add("任务")
        for role in ("human", "lead", "coder", "reviewer", "verifier"):
            with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN="worker"):
                with self.assertRaises(PermissionError):
                    self.db.update("T-001", title="改")
                with self.assertRaises(PermissionError):
                    self.once()
                self.command("update", "T-001", "--brief", "改", code=3)
                self.command(*WATCH, "--once", code=3)
        with patch.dict(os.environ, REX_FLOW_ROLE="coder"):
            self.command(*WATCH, "--once", code=3)
        self.assertFalse(self.bridge.mock_calls)

    def test_invalid_watch_options(self):
        for flag, value in (("--poll-timeout", "0"), ("--debounce", "-1"), ("--poll-timeout", "inf"),
                            ("--debounce", "nan"), ("--from-seq", "-1"), ("--from-seq", str(2**63)),
                            ("--session-id", " "), ("--lead-block", "x\ny"), ("--consumer", ""),
                            ("--events", "created,"), ("--events", "typo")):
            self.command(*WATCH, flag, value, "--once", code=2)
        self.assertFalse(self.bridge.mock_calls)

    def test_first_start_skips_history_and_restart_obeys_ack(self):
        self.db.add("历史")
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            result = self.command(*WATCH, "--once", "--poll-timeout", "0.01", "--debounce", "0")
        self.assertEqual(result, dict(sent=False, events=0, tasks=[], last_seq=1))
        self.assertEqual(self.db.cursor(CONSUMER), 1)
        self.db.add("新建")
        self.assertEqual(self.once(), dict(sent=True, events=1, tasks=["T-002"], last_seq=2))
        self.assertFalse(self.once()["sent"])
        self.bridge.send_prompt.assert_called_once()
        self.assertNotIn("历史", self.bridge.send_prompt.call_args.args[2])
        self.assertEqual(self.once(from_seq=0, consumer="manual")["tasks"], ["T-001", "T-002"])
        self.assertEqual(self.db.cursor("manual"), 2)

    def test_debounce_multiple_polls_dedup_and_fresh_state(self):
        self.db.add("原始")
        wait = self.db.wait_events

        def poll(after, timeout):
            if after == 1:
                self.db.update("T-001", title="最终")
                self.db._event("T-001", "created")
                self.db.add("另一项")
                self.db.add("取消")
                self.db.add("已派发")
            elif after == 6:
                self.db.cancel("T-003")
                self.db._move(self.db.task("T-004"), "coding")
            return wait(after, timeout)

        with patch.object(self.db, "wait_events", side_effect=poll):
            result = self.once(from_seq=0, debounce=0.1)
        self.assertEqual(result["tasks"], ["T-001", "T-002"])
        self.assertEqual(result["events"], len(wait()))
        self.assertEqual(self.db.cursor(CONSUMER), wait()[-1]["seq"])
        self.bridge.send_prompt.assert_called_once()
        args, kwargs = self.bridge.send_prompt.call_args
        self.assertEqual(args[:2], (SID, BID))
        self.assertEqual(kwargs, {"submit": True})
        self.assertEqual(args[2].count("T-001"), 1)
        for value in ("最终", "另一项", "owned_paths", "ui_scope", "rex-flow update", "rex-flow dispatch", str(self.repo)):
            self.assertIn(value, args[2])
        for value in ("原始", "T-003", "T-004"):
            self.assertNotIn(value, args[2])

    def test_state_variants_sanitization_and_custom_events(self):
        self.db.add("\x1b[31m标题\x1b[0m\n\r\t\x07\x00\u202e" + "长" * 500)
        self.db._move(self.db.task("T-001"), "blocked", "\x1b]0;伪命令\x07原因\r\n下一行\x7f")
        self.db._event("T-001", "state_changed", new="blocked")
        for state in ("ready_to_merge", "stalled", "reviewing", "verifying", "merged"):
            tid = self.db.add("其他")["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, tid))
            self.db._event(tid, "state_changed", new=state)
        result = self.once(from_seq=0)
        self.assertEqual(result["tasks"], ["T-001", "T-002", "T-003"])
        prompt = self.bridge.send_prompt.call_args.args[2]
        self.assertTrue(prompt.startswith("[rex-flow 自动唤醒]"))
        self.assertEqual(prompt.count("T-001"), 1)
        self.assertNotRegex(prompt, r"[\x00-\x09\x0b-\x1f\x7f\u202e]|伪命令|\[31m")
        self.assertIn("原因 下一行", prompt)
        self.assertIn("人工确认", prompt)
        self.assertIn("排查", prompt)
        self.assertLess(max(map(len, prompt.splitlines())), 200)
        custom = self.once(from_seq=0, events="reviewing, verifying,merged")
        self.assertEqual(custom["tasks"], ["T-004", "T-005", "T-006"])

    def test_unmatched_or_stale_events_advance_without_send(self):
        self.db.add("任务")
        self.db.cancel("T-001")
        self.assertFalse(self.once(from_seq=0)["sent"])
        self.db._event("T-001", "reported", role="coder")
        self.assertFalse(self.once()["sent"])
        self.assertEqual(self.db.cursor(CONSUMER), self.db.wait_events()[-1]["seq"])
        self.bridge.send_prompt.assert_not_called()

    def test_single_instance_and_startup_check(self):
        self.db.add("任务")
        with (self.db.directory / f"watch-lead-{KEY}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "已有同会话同窗格"):
                self.once(consumer="another")
        self.bridge.block_exists.assert_not_called()
        self.bridge.block_exists.return_value = False
        with self.assertRaises(rex_bridge.RexError):
            self.once()
        self.assertEqual(self.db.cursor(CONSUMER), 0)
        self.bridge.send_prompt.assert_not_called()

    def test_disappeared_target_and_failed_enter_do_not_ack_even_from_empty_project(self):
        self.once()
        self.db.add("不可丢失")
        self.bridge.block_exists.side_effect = [True, False]
        self.assertIn("停止", self.once()["stopped"])
        self.bridge.send_prompt.assert_not_called()
        self.bridge.block_exists.side_effect = None
        self.bridge.send_prompt.side_effect = rex_bridge.RexError("send-key 失败")
        self.assertIn("send-key", self.once()["stopped"])
        self.assertEqual(self.db.cursor(CONSUMER), 0)
        self.bridge.send_prompt.side_effect = None
        self.bridge.send_prompt.return_value = {"submitted": False}
        self.assertIn("未确认", self.once()["stopped"])
        self.assertEqual(self.db.cursor(CONSUMER), 0)
        self.bridge.send_prompt.return_value = {"submitted": True}
        self.assertTrue(self.once()["sent"])
        self.assertEqual(self.db.cursor(CONSUMER), 1)

    def test_continuous_mode_skips_noise_then_sends_and_stops(self):
        self.db._event(None, "unrelated")
        wait = self.db.wait_events

        def poll(after, timeout):
            self.assertEqual(self.db.cursor(CONSUMER), after)
            if after == 1:
                self.db.add("下一批")
            elif after == 2:
                signal.raise_signal(signal.SIGTERM)
                return []
            return wait(after, timeout)

        with patch.object(self.db, "wait_events", side_effect=poll):
            result = watcher.watch_lead(self.db, SID, BID, from_seq=0, debounce=0)
        self.assertEqual(result["last_seq"], 2)
        self.bridge.send_prompt.assert_called_once()
        self.assertIn("下一批", self.bridge.send_prompt.call_args.args[2])
        self.assertFalse(self.once()["sent"])

    def test_stop_signals_release_lock_restore_handlers_and_preserve_pending_batch(self):
        self.db.add("任务")
        wait = self.db.wait_events
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(sig)

            def interrupted(after, timeout):
                if after:
                    signal.raise_signal(sig)
                    return []
                return wait(after, timeout)

            with patch.object(self.db, "wait_events", side_effect=interrupted):
                result = watcher.watch_lead(self.db, SID, BID, from_seq=0)
            self.assertIn("停止", result["stopped"])
            self.assertEqual(signal.getsignal(sig), previous)
            self.assertEqual(self.db.cursor(CONSUMER), 0)
            self.bridge.send_prompt.assert_not_called()
        self.assertTrue(self.once(from_seq=0)["sent"])
