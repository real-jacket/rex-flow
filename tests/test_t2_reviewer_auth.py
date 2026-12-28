"""Stage B. Exercise the real state machine with offline, hostile or failed children."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, scheduler, wrapper
from rex_flow.db import Database
from rex_flow.git_ops import git


def commit(tree, name, text):
    path = tree / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text)
    git(tree, "add", "--", name)
    git(tree, "commit", "-qm", "测试提交")


def result(text="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout=text, stderr=stderr)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".t2-")))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": str(self.root), "HOME": str(self.root),
            "REX_FLOW_STATE_DIR": str(self.root / "state"), "REX_FLOW_ROLE": "human",
            "REX_FLOW_ADMIN_KEY": "do-not-forward", "OPENAI_API_KEY": "test-secret",
            "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True))
        self.main = self.root / "main"
        self.main.mkdir()
        git(self.main, "init", "-qb", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        commit(self.main, "scripts/test.sh", "#!/bin/sh\nexit 1\n")
        self.base = git(self.main, "rev-parse", "HEAD")
        self.policy = config.init_project(self.main)
        self.open_db()
        self.tid = self.db.add("不要在命令行展开简报", brief="绝密任务内容")["task_id"]

    def open_db(self, **overrides):
        config.save_config(self.main, dict(self.policy, verify_cmd=["./scripts/test.sh"]) | overrides)
        self.db = self.enterContext(Database(self.main))

    def coder(self, argv, cwd, env, **kwargs):
        self.assertNotIn("绝密任务内容", str(argv))
        self.assertEqual(env["REX_FLOW_ROLE"], "coder")
        self.assertNotIn("REX_FLOW_ADMIN_KEY", env)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(self.db.validate_token("coder", env["REX_FLOW_ATTEMPT_TOKEN"]), self.tid)
        commit(cwd, "app", "updated")
        return result()

    def prepare(self, runner=None, *, coder_spec=None):
        state = scheduler.dispatch_coder(self.db, self.tid, coder_spec=coder_spec,
                                         launch_mode="local", runner=runner or self.coder)
        self.assertEqual(state["state"], "checking")
        task = self.db.prepare(self.tid)
        self.key = task["candidate_key"]
        self.head = task["head_sha"]
        self.tree = Path(task["worktree"])
        self.review = dict(candidate_key=self.key, head_sha=self.head, base_sha=self.base,
                           decision="approve", risk="low", findings=[], tool_denied=False,
                           context_complete=True)

    def approve(self):
        approved = scheduler.review_task(self.db, self.tid, runner=lambda *a, **k: result(json.dumps(self.review)))
        self.assertEqual(approved["state"], "verify_queued")

    def test_full_review_uses_readonly_private_fixed_snapshot_and_verified_log(self):
        def coder(*args, **kwargs):
            commit(kwargs["cwd"], ".rex-flow.json", '{"role":"human","verify_cmd":["false"]}')
            return self.coder(*args, **kwargs)
        self.prepare(coder)
        snapshot = []

        def reviewer(argv, cwd, env, **kwargs):
            snapshot.append(cwd)
            self.assertNotEqual(cwd, self.tree)
            self.assertEqual(git(cwd, "rev-parse", "HEAD"), self.head)
            self.assertEqual(git(cwd, "remote"), "")
            self.assertEqual((cwd / "app").stat().st_mode & 0o222, 0)
            self.assertEqual(cwd.stat().st_mode & 0o222, 0)
            self.assertEqual(env["REX_FLOW_ROLE"], "reviewer")
            self.assertIn("--output-schema", argv)
            self.assertIn("read-only", argv)
            self.assertIn("review.md", kwargs["input"])
            self.assertEqual(self.db.task(self.tid)["state"], "reviewing")
            return result(json.dumps(self.review))

        scheduler.review_task(self.db, self.tid, runner=reviewer)
        self.assertFalse(snapshot[0].exists())

        def verify(argv, cwd, env, **kwargs):
            self.assertEqual(argv, ["./scripts/test.sh"])
            self.assertEqual(cwd, self.tree)
            self.assertEqual(env["REX_FLOW_ROLE"], "verifier")
            location = self.db.directory / "runs" / self.db._active(self.tid)["attempt_id"]
            self.assertEqual(Path(env["DERIVED_DATA_PATH"]), location / "derived")
            self.assertEqual(Path(env["RESULT_BUNDLE_PATH"]), location / "results.xcresult")
            self.assertFalse((location / "results.xcresult").exists())
            self.assertTrue((location / "derived").is_dir())
            return result(stderr="Ran 7 tests in 0.13s\nOK\n")
        reply, = scheduler.process_verify_queue(self.db, runner=verify)
        self.assertEqual(reply["state"], "ready_to_merge")
        payload = json.loads(self.db.conn.execute(
            "SELECT payload FROM reports JOIN verifications USING(attempt_id)").fetchone()[0])
        self.assertEqual(payload["test_count"], 7)
        self.assertEqual(payload["candidate_key"], self.key)
        self.assertEqual(payload["log_sha256"], hashlib.sha256(Path(payload["log_path"]).read_bytes()).hexdigest())
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), self.base)
        self.assertEqual(config.load_config(self.main)["verify_cmd"], ["./scripts/test.sh"])

    def test_reviewer_receives_readonly_patch_for_frozen_base_and_head_at_launch(self):
        def coder(argv, cwd, **kwargs):
            commit(cwd, "early", "first change\n")
            return self.coder(argv, cwd, **kwargs)

        self.prepare(coder)
        # Neither moving ref nor just the last commit describes the frozen candidate.
        commit(self.main, "later", "new target\n")
        commit(self.tree, "app", "new task head\n")

        def reviewer(argv, **kwargs):
            attempt = self.db._active(self.tid)["attempt_id"]
            artifacts = self.db.directory / "artifacts" / attempt
            brief, patch_file = artifacts / "review.md", artifacts / "diff.patch"
            self.assertIn(str(brief), kwargs["input"])
            self.assertIn(str(patch_file.resolve()), brief.read_text())
            self.assertEqual(stat.S_IMODE(artifacts.stat().st_mode), 0o500)
            for path in (brief, patch_file, artifacts / "schema.json"):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400, path)
            diff = patch_file.read_text()
            self.assertIn(git(self.main, "diff", "--stat", self.base, self.head, "--"), diff)
            self.assertIn("diff --git a/app b/app", diff)
            self.assertIn("+first change\n", diff)
            self.assertIn("+updated\n", diff)
            self.assertNotIn("new target", diff)
            self.assertNotIn("new task head", diff)
            return result(json.dumps(self.review))

        reply = scheduler.review_task(self.db, self.tid, runner=reviewer)
        self.assertEqual(reply["state"], "verify_queued")

    def test_zero_exit_denial_bad_context_wrong_key_and_nonzero_are_not_approval(self):
        self.prepare()
        for update, code, error in [({"tool_denied": True}, 0, ""), ({"context_complete": False}, 0, ""),
                                    ({"candidate_key": "other"}, 0, ""), ({}, 9, ""),
                                    ({}, 0, "tool denied by policy")]:
            with self.subTest(update=update, code=code, error=error):
                bad = result(json.dumps(self.review | update), code, error)

                def reject(argv, env, **kwargs):
                    if error:
                        bad.stderr += " " + env["REX_FLOW_ATTEMPT_TOKEN"]
                    return bad

                runner = Mock(side_effect=reject)
                with self.assertRaises(ValueError):
                    scheduler.review_task(self.db, self.tid, runner=runner)
                argv = runner.call_args.args[0]
                log = Path(argv[argv.index("--output-schema") + 1]).with_name("reviewer_error.log")
                text = log.read_text()
                self.assertNotIn(runner.call_args.kwargs["env"]["REX_FLOW_ATTEMPT_TOKEN"], text)
                summary = json.loads(text)
                self.assertEqual(summary["stdout"]["chars"], len(bad.stdout))
                self.assertEqual(summary["stderr"]["chars"], len(bad.stderr))
                if error:
                    self.assertIn("tool denied", summary["stderr"]["signals"])
                self.assertEqual(self.db.task(self.tid)["state"], "stalled")
                self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)
                self.assertFalse(list((self.db.directory / "runs").glob("review-*")))
        self.approve()

    def test_agy_trusts_snapshot_and_attempt_artifacts_and_seals_structured_review(self):
        self.prepare(coder_spec={"cli": "codex"})

        def reviewer(argv, cwd, **kwargs):
            self.assertEqual(argv[0], "agy")
            settings = json.loads(argv[argv.index("--settings") + 1])
            attempt = self.db._active(self.tid)["attempt_id"]
            artifacts = self.db.directory / "artifacts" / attempt
            self.assertIn(str(artifacts / "review.md"), argv[argv.index("-p") + 1])
            first_line = (artifacts / "review.md").read_text().splitlines()[0]
            for rule in ("仅使用内置 read_file", "分页", "严禁调用 MCP 工具", "shell/git"):
                self.assertIn(rule, first_line)
            self.assertEqual(settings["trustedWorkspaces"], [str(cwd.resolve()), str(artifacts)])
            self.assertNotEqual(cwd, self.tree)
            self.assertEqual(cwd.stat().st_mode & 0o222, 0)
            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
            self.assertNotIn("--disable-slash-commands", argv)
            return result(json.dumps({"conversation_id": "example", "status": "SUCCESS",
                                      "error": "", "finished_reason": "stop",
                                      "structured_output": self.review, "response": "display text"}))

        reply = scheduler.review_task(self.db, self.tid, {"cli": "agy"}, runner=reviewer)
        self.assertEqual(reply["state"], "verify_queued")
        artifact = self.db.directory / "artifacts" / reply["attempt_id"] / "review.json"
        self.assertEqual(json.loads(artifact.read_text()), self.review)

    def assert_agy_rejected(self, raw):
        runner = Mock(return_value=result(raw, code=0))
        with self.assertRaises(ValueError):
            scheduler.review_task(self.db, self.tid, {"cli": "agy"}, runner=runner)
        runner.assert_called_once()
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")
        self.assertIsNone(self.db._active(self.tid))
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reviews").fetchone()[0], 0)
        self.assertFalse(list((self.db.directory / "artifacts").glob("*/review.json")))

    def test_agy_exit_zero_cannot_override_error_or_timeout(self):
        self.prepare(coder_spec={"cli": "codex"})
        for fields in ({"status": "ERROR"}, {"status": "SUCCESS", "error": "failed"},
                       {"status": "SUCCESS", "finished_reason": "error"},
                       {"status": "SUCCESS", "finished_reason": "print_timeout"}, {}):
            with self.subTest(fields=fields):
                self.assert_agy_rejected(json.dumps(dict(fields, structured_output=self.review)))

    def test_agy_invalid_structured_output_never_falls_back_to_approval(self):
        self.prepare(coder_spec={"cli": "codex"})
        response = json.dumps(self.review)
        fallback = {"status": "SUCCESS", "response": response}
        missing = self.review.copy()
        del missing["context_complete"]
        for payload in (missing, {}, [], response, dict(self.review, tool_denied=True),
                        dict(self.review, candidate_key="stale")):
            with self.subTest(payload=payload):
                self.assert_agy_rejected(json.dumps(dict(fallback, structured_output=payload)))
        for raw in (response, '{"status":"SUCCESS"}', '{"status":"ERROR",' + json.dumps(fallback)[1:],
                    json.dumps(dict(fallback, response=json.dumps(missing)))):
            with self.subTest(raw=raw):
                self.assert_agy_rejected(raw)
        reply = scheduler.review_task(self.db, self.tid, {"cli": "agy"},
                                      runner=Mock(return_value=result(json.dumps(fallback))))
        self.assertEqual(reply["state"], "verify_queued")

    def test_same_family_and_worker_signed_reports_cannot_advance(self):
        self.prepare()
        run = Mock()
        with self.assertRaises(ValueError):
            scheduler.review_task(self.db, self.tid, {"cli": "codex", "model": "gemini-3"}, runner=run)
        run.assert_not_called()
        attempt = self.db.start_attempt(self.tid, "reviewer", self.head)
        with patch.dict(os.environ, REX_FLOW_ROLE="reviewer", REX_FLOW_ATTEMPT_TOKEN=attempt["token"]):
            with self.assertRaises(PermissionError):
                self.db.record_report(self.tid, "reviewer", payload=self.review, **attempt)
            with self.assertRaises(PermissionError):
                self.db.merge(self.tid, "op", self.key)
            with self.assertRaises(PermissionError):
                scheduler.process_verify_queue(self.db, runner=run)
            with self.assertRaises(PermissionError):
                wrapper.run_reviewer_attempt(self.db, self.tid, attempt, {"cli": "codex"}, runner=run)
        run.assert_not_called()
        self.assertEqual(self.db.task(self.tid)["state"], "reviewing")
        self.assertEqual(self.db.wait_events()[-1]["kind"], "report_rejected")

    def test_candidate_cannot_rewrite_verification_driver(self):
        def change_script(argv, cwd, **kwargs):
            commit(cwd, "scripts/test.sh", "echo 'Ran 3 tests in 1s'")
            return result()
        self.prepare(change_script)
        self.approve()
        run = Mock()
        row, = scheduler.process_verify_queue(self.db, runner=run)
        self.assertEqual(row["state"], "blocked")
        self.assertIn("验证入口", row["blocked_reason"])
        run.assert_not_called()

    def test_no_delivery_and_failed_fast_check_never_report(self):
        with self.assertRaises(ValueError):
            scheduler.dispatch_coder(self.db, self.tid, launch_mode="local", runner=Mock(return_value=result()))
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")
        self.open_db(coder_check=["fast-check"])
        def runner(argv, **kwargs):
            if argv == ["fast-check"]:
                return result(code=1)
            return self.coder(argv, **kwargs)
        with self.assertRaisesRegex(ValueError, "快速检查"):
            scheduler.dispatch_coder(self.db, self.tid, launch_mode="local", runner=runner)
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reports").fetchone()[0], 0)

    def test_tab_launch_is_single_use_no_token_or_long_prompt_in_argv(self):
        rex = Mock()
        rex.new_window.return_value = {"window_id": "W", "block_ids": ["B"]}
        dispatched = scheduler.dispatch_coder(self.db, self.tid, session_id="s", rex=rex)
        session, label, cwd, argv = rex.new_window.call_args.args
        self.assertEqual((session, label), ("s", "↪ T-001 不要在命令行展开简报"))
        self.assertEqual(cwd, self.db.directory / "worktrees" / self.tid)
        self.assertNotIn("绝密任务内容", str(argv))
        self.assertNotIn("token", str(argv))
        self.assertNotIn("token", dispatched)
        self.assertIn("_run-coder", argv)
        scheduler.run_ticket(self.db, self.tid, dispatched["attempt_id"], runner=self.coder)
        with self.assertRaises(ValueError):
            scheduler.run_ticket(self.db, self.tid, dispatched["attempt_id"], runner=self.coder)
        self.assertEqual(self.db.task(self.tid)["state"], "checking")

    def test_altered_brief_blocks_and_failed_launch_stalls(self):
        rex = Mock()
        rex.new_window.side_effect = ValueError("offline")
        with self.assertRaisesRegex(ValueError, "offline"):
            scheduler.dispatch_coder(self.db, self.tid, session_id="s", rex=rex)
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")
        rex.new_window.side_effect = None
        rex.new_window.return_value = {}
        launched = scheduler.dispatch_coder(self.db, self.tid, session_id="s", rex=rex)
        brief = self.db.directory / "briefs/T-001-v2.md"
        self.assertEqual(brief.stat().st_mode & 0o222, 0)
        brief.chmod(0o600)
        brief.write_text("changed")
        run = Mock()
        with self.assertRaisesRegex(ValueError, "简报"):
            scheduler.run_ticket(self.db, self.tid, launched["attempt_id"], runner=run)
        run.assert_not_called()
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")

    def test_build_only_and_all_skipped_are_blocked(self):
        for output in ("** BUILD SUCCEEDED **", "Ran 0 tests in 0s\nOK", "Ran 2 tests in 1s\nOK (skipped=2)"):
            self.assertEqual(wrapper._test_count(output), 0)
        self.prepare()
        self.approve()
        row, = scheduler.process_verify_queue(self.db, runner=Mock(return_value=result("BUILD SUCCEEDED")))
        self.assertEqual(row["state"], "blocked")
        self.assertIn("实际执行测试", row["blocked_reason"])

    def test_nonzero_test_exit_is_a_failed_verification(self):
        self.prepare()
        self.approve()
        row, = scheduler.process_verify_queue(self.db, runner=Mock(return_value=result(
            "Executed 10 tests, with 1 failure (0 unexpected)", 1)))
        self.assertEqual(row["state"], "fixing")
        self.assertEqual(self.db.conn.execute("SELECT passed FROM verifications").fetchone()[0], 0)


    def test_ios_lease_is_exclusive_until_verifier_exits(self):
        path = self.main / "scripts/test.sh"
        path.chmod(0o755)
        git(self.main, "add", "scripts/test.sh")
        git(self.main, "commit", "-qm", "标记可执行")
        self.base = git(self.main, "rev-parse", "HEAD")
        policy = dict(required_bundle_id="com.yourcompany.AIFinanceApp.TestHost",
                      simulator_udid="dedicated-1", test_script_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        self.open_db(ios_isolation=policy)
        self.prepare()
        self.approve()
        device = {"udid": "dedicated-1", "isAvailable": True, "state": "Shutdown"}
        simctl = Mock(return_value=result(json.dumps({"devices": {"iOS-26": [device]}})))

        def verify(argv, cwd, env, **kwargs):
            self.assertEqual(env["SIMULATOR_UDID"], "dedicated-1")
            self.assertEqual(env["TEST_APP_BUNDLE_ID"], policy["required_bundle_id"])
            self.assertEqual(env["REX_FLOW_SAFE_MODE"], "1")
            with self.assertRaisesRegex(wrapper.Blocked, "占用"):
                with wrapper._device_lock(self.db.config):
                    self.fail("不允许第二次领取设备")
            return result("Executed 2 tests, with 0 failures (0 unexpected)")
        lease = {"udid": "dedicated-1", "simctl_runner": simctl}
        row, = scheduler.process_verify_queue(self.db, runner=verify, simulator_lease=lease)
        self.assertEqual(row["state"], "ready_to_merge", row)
        simctl.assert_called_once()
        with wrapper._device_lock(self.db.config):
            pass

    def test_no_device_lease_prevents_running_any_verification(self):
        self.open_db(ios_isolation={"simulator_udid": "dedicated-2"})
        self.prepare()
        self.approve()
        run = Mock()
        row, = scheduler.process_verify_queue(self.db, runner=run)
        self.assertEqual(row["state"], "blocked")
        self.assertIn("租约", row["blocked_reason"])
        run.assert_not_called()

    def test_external_preset_is_human_only_and_doctor_reports_blockers_without_mutation(self):
        path = ROOT / "presets/ai-finance-assistant.json"
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            with self.assertRaises(PermissionError):
                scheduler.apply_preset(self.main, path)
        injected = self.main / ".rex-flow.json"
        injected.write_text('{"verify_cmd":["false"]}')
        with self.assertRaises(ValueError):
            scheduler.apply_preset(self.main, injected)
        external = self.root / "policy.json"
        external.write_text('{"project_id":"other","main_repo":"elsewhere"}')
        with self.assertRaises(ValueError):
            scheduler.apply_preset(self.main, external)
        policy = scheduler.apply_preset(self.main, path)
        self.assertEqual(policy["project_id"], self.policy["project_id"])
        self.assertEqual(policy["main_repo"], str(self.main))
        self.assertNotEqual(policy["gate_version"], self.db.config["gate_version"])
        before = git(self.main, "status", "--porcelain")
        rex, simctl = Mock(), Mock()
        rex.version.return_value = "1.0.1"
        rex.rex_bin = "/stub/rex"
        with patch("rex_flow.scheduler.shutil.which", return_value=None):
            checks = scheduler.doctor(self.main, rex=rex, simctl_runner=simctl)
        by_name = {item["name"]: item for item in checks}
        self.assertTrue(by_name["state"]["ok"])
        self.assertTrue(by_name["rex"]["ok"])
        self.assertFalse(by_name["ios_simulator"]["ok"])
        for tool in ("codex", "agy", "git"):
            self.assertFalse(by_name[tool]["ok"])
            self.assertTrue(by_name[tool]["reason"])
        simctl.assert_not_called()
        self.assertEqual(git(self.main, "status", "--porcelain"), before)

