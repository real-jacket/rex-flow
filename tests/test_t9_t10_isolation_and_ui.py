"""T9/T10. No real device, production account or target project is accessed."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, gates, isolation
from rex_flow.db import Database
from rex_flow.git_ops import create_worktree, git

PRESET = ROOT / "presets/ai-finance-assistant.json"
UDID = "05D6DBCF-2F80-493D-BC97-35018CD41F94"
DEVICE = {"udid": UDID, "state": "Shutdown", "isAvailable": True}
RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-26-0"


class LocalCase(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".isolation-test-"))
        self.root = Path(tmp)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.run_dir = self.root / "runs" / "attempt-1"
        self.run_dir.mkdir(mode=0o700, parents=True)
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": tmp, "HOME": tmp,
            "REX_FLOW_STATE_DIR": str(self.root / "state"),
        }, clear=True))
        self.preset = json.loads(PRESET.read_text())


class SimulatorTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.ios = self.preset["ios_isolation"]
        self.policy = {"verify_cmd": self.preset["verify_cmd"], "ios_isolation": self.ios}
        self.script = self.repo / "scripts/test.sh"
        self.script.parent.mkdir()
        self.script.write_text('#!/bin/sh\nset -eu\n: "$SIMULATOR_UDID" "$TEST_APP_BUNDLE_ID" '
                               '"$DERIVED_DATA_PATH" "$RESULT_BUNDLE_PATH"\nexit 1\n')
        self.script.chmod(0o700)
        self.ios.update(simulator_udid=UDID,
                        test_script_sha256=hashlib.sha256(self.script.read_bytes()).hexdigest())
        self.runner = Mock()
        self.devices(DEVICE)
        self.lease = {"udid": UDID, "attempt_id": self.run_dir.name, "simctl_runner": self.runner}

    def devices(self, *devices):
        body = json.dumps({"devices": {RUNTIME: list(devices)}})
        self.runner.return_value = subprocess.CompletedProcess([], 0, body)

    def report(self):
        rows = isolation.checks(self.repo, self.policy, simctl_runner=self.runner)
        return {row["name"]: row["reason"] for row in rows if not row["ok"]}

    def env(self):
        return isolation.verification_env(self.repo, self.policy, self.run_dir, self.lease)

    def tearDown(self):
        for call in self.runner.call_args_list:
            self.assertEqual(call.args[0], ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"])
            self.assertFalse(call.kwargs.get("shell"))

    def test_preset_is_inert_until_both_device_and_script_are_approved(self):
        self.policy = json.loads(PRESET.read_text())
        issues = self.report()
        self.assertIn("SIMULATOR_UDID", issues["ios_simulator"])
        self.assertIn("test_script_sha256", issues["ios_script"])
        self.runner.assert_not_called()

    def test_invalid_unavailable_and_booted_devices_do_not_fall_back(self):
        other = dict(DEVICE, udid="external", state="Booted")
        for devices in ([], [other], [dict(DEVICE, isAvailable=False)],
                        [dict(DEVICE, state="Booted")], [dict(DEVICE, state="Booting")],
                        [DEVICE, DEVICE]):
            with self.subTest(devices=devices):
                self.devices(*devices)
                self.assertIn("ios_simulator", self.report())
                with self.assertRaises(ValueError):
                    self.env()
        self.devices(other, DEVICE)
        self.assertEqual(self.report(), {})
        self.assertEqual(self.env()["SIMULATOR_UDID"], UDID)

    def test_simctl_failure_and_malformed_reply_block_verification(self):
        for status, body in ((1, ""), (0, "error"), (0, '{"devices":null}'),
                             (0, '{"devices":{"watchOS":[{}]}}')):
            self.runner.return_value = subprocess.CompletedProcess([], status, body)
            self.assertIn("ios_simulator", self.report())
            with self.assertRaises(ValueError):
                self.env()

    def test_wrong_lease_rejected_before_device_query(self):
        for lease in (None, {}, dict(self.lease, attempt_id="attempt-2"),
                      dict(self.lease, udid="external")):
            with self.assertRaisesRegex(ValueError, "租约"):
                isolation.verification_env(self.repo, self.policy, self.run_dir, lease)
        self.runner.assert_not_called()

    def test_testhost_is_fixed_and_only_per_attempt_outputs_are_used(self):
        self.ios["required_bundle_id"] = "wrong.bundle"
        self.assertIn("ios_bundle_id", self.report())
        with self.assertRaisesRegex(ValueError, "TEST_APP_BUNDLE_ID"):
            self.env()
        self.ios["required_bundle_id"] = "com.yourcompany.AIFinanceApp.TestHost"
        with patch.dict(os.environ, SIMULATOR_UDID="borrowed", TEST_APP_BUNDLE_ID="wrong"):
            env = self.env()
        self.assertEqual(env["SIMULATOR_UDID"], UDID)
        self.assertEqual(env["TEST_APP_BUNDLE_ID"], "com.yourcompany.AIFinanceApp.TestHost")
        self.assertEqual(env["DERIVED_DATA_PATH"], str(self.run_dir / "derived"))
        results = self.run_dir / "results.xcresult"
        self.assertEqual(env["RESULT_BUNDLE_PATH"], str(results))
        results.symlink_to(self.root / "other")
        with self.assertRaises(ValueError):
            self.env()
        results.unlink()
        (self.run_dir / "derived").symlink_to(self.repo)
        with self.assertRaises(ValueError):
            self.env()

    def test_unsafe_scripts_and_self_declared_safe_mode_cannot_authorize_execution(self):
        # Model a separate task's result in this test's private TMPDIR.
        sentinel = self.root / "aifinance-test-other.xcresult"
        sentinel.write_text("keep")
        for command, reason in (("echo /tmp/aifinance-test-*.xcresult", "全局"),
                                ("echo 'xcrun simctl list devices booted'", "回退"),
                                ("echo 'resolve-simulator-udid.sh'", "回退"),
                                ("export TEST_APP_BUNDLE_ID=not.testhost", "Bundle ID")):
            self.script.write_text(f"#!/bin/sh\nREX_FLOW_SAFE_MODE=1\n{command}\n")
            self.ios["test_script_sha256"] = hashlib.sha256(self.script.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, reason):
                self.env()
            self.assertIn(reason, self.report()["ios_script"])
        self.script.write_text("#!/bin/sh\nREX_FLOW_SAFE_MODE=1\nexit 0\n")
        with self.assertRaisesRegex(ValueError, "test_script_sha256"):
            self.env()
        self.assertEqual(sentinel.read_text(), "keep")

    def test_failed_local_preflight_makes_no_verifier_device_request(self):
        self.ios["forbid_booted_fallback"] = False
        with self.assertRaisesRegex(ValueError, "隔离规则"):
            self.env()
        self.ios["forbid_booted_fallback"] = True
        self.ios.pop("test_script_sha256")
        with self.assertRaisesRegex(ValueError, "test_script_sha256"):
            self.env()
        self.runner.assert_not_called()

    def test_redirected_script_or_wrapper_is_rejected_even_with_matching_hash(self):
        self.policy["verify_cmd"] = ["/bin/sh", "-c", "echo untrusted"]
        with self.assertRaises(ValueError):
            self.env()
        self.policy["verify_cmd"] = ["./scripts/test.sh"]
        target = self.script.rename(self.root / "outside.sh")
        self.script.symlink_to(target)
        with self.assertRaises(ValueError):
            self.env()


class WorktreeTests(LocalCase):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        self.project = self.preset["managed_project_paths"][0]
        file = self.repo / self.project
        file.parent.mkdir()
        file.write_text("generated project v1")
        git(self.repo, "add", "--", self.project)
        git(self.repo, "commit", "-qm", "initial")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.wt = create_worktree(self.repo, self.root / "candidate", "flow/T1", self.base)

    def test_fresh_tree_requires_local_dependencies_and_pristine_generated_project(self):
        policy = {k: self.preset[k] for k in ("required_paths", "managed_project_paths")}

        def preflight():
            return isolation.verification_env(self.wt, policy, self.run_dir)

        with self.assertRaisesRegex(ValueError, "缺少依赖"):
            preflight()
        for dep in policy["required_paths"]:
            path = self.wt / dep
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("dependency")
        self.assertEqual(preflight(), {})
        project = self.wt / self.project
        project.write_text("different generated output")
        with self.assertRaisesRegex(ValueError, "受管工程"):
            preflight()
        git(self.wt, "add", self.project)
        with self.assertRaisesRegex(ValueError, "受管工程"):
            preflight()
        git(self.wt, "restore", "--staged", "--worktree", self.project)
        self.assertEqual(preflight(), {})
        (self.wt / dep).unlink()
        (self.wt / dep).symlink_to(self.repo / self.project)
        with self.assertRaisesRegex(ValueError, "范围"):
            preflight()

    def test_specific_design_approval_required_before_dispatch(self):
        config.init_project(self.repo)
        with Database(self.repo) as db:
            task_id = db.add("改设计规范", owned_paths=["DESIGN.md"])["task_id"]
            kwargs = dict(worktree=self.wt, task_ref="flow/T1")
            with self.assertRaises(gates.GateError):
                db.start_attempt(task_id, "coder", self.base, **kwargs)
            self.assertEqual(db.task(task_id)["state"], "queued")
            db.approve_design(task_id, "proposal-v2")
            db.start_attempt(task_id, "coder", self.base, **kwargs)
            self.assertEqual(db.task(task_id)["state"], "coding")

    def test_acceptance_requires_all_dark_scenes_and_matching_candidate(self):
        config.init_project(self.repo)
        with Database(self.repo) as db:
            tid = db.add("检查页面", owned_paths=["AIFinanceApp"],
                         shared_resources=["xcode_project"])["task_id"]
            coder = db.start_attempt(tid, "coder", self.base, worktree=self.wt, task_ref="flow/T1")
            view = self.wt / "AIFinanceApp/Features/Screen.swift"
            view.parent.mkdir(parents=True)
            view.write_text("struct Screen {}")
            git(self.wt, "add", "--", "AIFinanceApp")
            git(self.wt, "commit", "-qm", "new view")
            head = git(self.wt, "rev-parse", "HEAD")
            db.record_report(tid, "coder", payload={"status": "done"}, **coder)
            key = db.prepare(tid)["candidate_key"]
            for role, result in (("reviewer", {"decision": "approve"}), ("verifier", {"passed": True})):
                attempt = db.start_attempt(tid, role, head)
                db.record_report(tid, role, payload={"candidate_key": key, **result}, **attempt)
            scenes = []
            for width in (375, 402, 440):
                for appearance in ("light", "dark"):
                    name = f"{width}-{appearance}.png"
                    data = f"{name} {head}".encode()
                    (self.root / name).write_bytes(data)
                    scenes.append({"platform": "ios", "width": width, "appearance": appearance,
                                   "path": name, "sha256": hashlib.sha256(data).hexdigest()})
            path = self.root / "evidence.json"
            old_key = hashlib.sha256(self.base.encode()).hexdigest()
            for candidate, evidence in ((key, scenes[:-1]), (old_key, scenes),
                                        (key, [dict(scenes[0], sha256="0" * 64), *scenes[1:]])):
                path.write_text(json.dumps({"candidate_key": candidate, "scenes": evidence}))
                with self.assertRaises(gates.GateError):
                    db.accept_ui(tid, path)
                self.assertEqual(db.task(tid)["state"], "awaiting_acceptance")
            path.write_text(json.dumps({"candidate_key": key, "scenes": scenes}))
            self.assertEqual(db.accept_ui(tid, path)["state"], "ready_to_merge")
            self.assertEqual(db.request_merge(tid)["candidate_key"], key)
            (self.root / "440-dark.png").write_text("changed")
            with self.assertRaises(gates.GateError):
                db.request_merge(tid)
