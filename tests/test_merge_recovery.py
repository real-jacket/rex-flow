"""T3/T6: crash injection across the durable merge intent and the Git ref update."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, git_ops
from rex_flow.db import Database
from rex_flow.git_ops import git


def commit(repo, filename, text):
    (repo / filename).write_text(text)
    git(repo, "add", "--", filename)
    git(repo, "commit", "-qm", "测试提交")
    return git(repo, "rev-parse", "HEAD")


class MergeRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".merge-test-")))
        self.enterContext(patch.dict(os.environ, REX_FLOW_ROLE="human",
                                     REX_FLOW_STATE_DIR=str(root / "state")))
        os.environ.pop("REX_FLOW_ATTEMPT_TOKEN", None)
        self.main = root / "main"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        self.base = commit(self.main, "base", "initial")
        config.init_project(self.main)
        self.db = self.enterContext(Database(self.main))
        self.tid = self.db.add("验证合入边界")["task_id"]
        ref = f"refs/heads/flow/{self.tid}"
        path = self.db.directory / "worktrees" / self.tid
        self.wt = git_ops.create_worktree(self.main, path, ref, self.base)
        coder = self.db.start_attempt(self.tid, "coder", self.base, worktree=self.wt, task_ref=ref)
        self.head = commit(self.wt, "logic", "reviewed")
        self.db.record_report(self.tid, "coder", payload={"status": "done"}, **coder)
        self.key = self.db.prepare(self.tid)["candidate_key"]
        for role, result in (("reviewer", {"decision": "approve"}), ("verifier", {"passed": True})):
            attempt = self.db.start_attempt(self.tid, role, self.head)
            self.db.record_report(self.tid, role, payload={"candidate_key": self.key, **result},
                                  **attempt)
        self.assertEqual(self.db.task(self.tid)["state"], "ready_to_merge")
        self.op = self.db.request_merge(self.tid)["op_id"]

    def op_status(self):
        return self.db.conn.execute("SELECT status FROM merge_ops WHERE op_id=?", (self.op,)).fetchone()[0]

    def interrupt(self, *, after_git):
        real_merge = git_ops.merge_ff_only_fixed_sha

        def crash(*args, **kwargs):
            if after_git:
                real_merge(*args, **kwargs)
            raise KeyboardInterrupt

        with patch("rex_flow.db.git_ops.merge_ff_only_fixed_sha", side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                self.db.merge(self.tid, self.op, self.key)
        # Reopen the actual WAL database to exclude in-memory state from recovery.
        self.db.close()
        self.db = self.enterContext(Database(self.main))
        self.assertEqual(self.db.task(self.tid)["state"], "merging")
        self.assertEqual(self.op_status(), "merging")

    def assert_recovery(self, expected_ref, state, reason=None):
        with patch("rex_flow.db.git_ops.merge_ff_only_fixed_sha") as run:
            self.db.reconcile()
            first = self.db.task(self.tid)
            self.assertEqual(first["state"], state)
            self.assertEqual(first["blocked_reason"], reason)
            self.db.reconcile()
            self.assertEqual(self.db.task(self.tid), first)
            run.assert_not_called()
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), expected_ref)

    def test_interrupt_before_git_requires_new_confirmation(self):
        self.interrupt(after_git=False)
        self.assert_recovery(self.base, "ready_to_merge")
        self.assertEqual(self.op_status(), "aborted")
        self.assertNotEqual(self.db.request_merge(self.tid)["op_id"], self.op)

    def test_interrupt_after_git_records_success_without_retry(self):
        self.interrupt(after_git=True)
        self.assert_recovery(self.head, "merged")
        self.assertEqual(self.op_status(), "merged")

    def test_external_commit_after_git_requires_audit(self):
        self.interrupt(after_git=True)
        later = commit(self.main, "later", "external")
        self.assert_recovery(later, "blocked", "needs_audit")
        task, events = self.db.task(self.tid), self.db.wait_events()
        self.assertEqual(task["blocked_from_state"], "merging")
        with self.assertRaisesRegex(ValueError, "reconcile"):
            self.db.reopen_for_fix(self.tid, "需要修复")
        self.assertEqual((self.db.task(self.tid), self.db.wait_events()), (task, events))

    def test_uncommitted_user_file_survives_recovery(self):
        self.interrupt(after_git=False)
        scratch = self.main / "in-progress"
        scratch.write_text("private")
        self.assert_recovery(self.base, "blocked", "dirty_or_diverged")
        self.assertEqual(scratch.read_text(), "private")

    def test_diverged_target_requires_manual_recovery(self):
        self.interrupt(after_git=False)
        later = commit(self.main, "external", "diverging")
        self.assert_recovery(later, "blocked", "dirty_or_diverged")

    def test_two_clients_confirm_one_operation_once(self):
        ready = Barrier(2, timeout=30)

        def confirm():
            with Database(self.main) as client:
                ready.wait()
                return client.merge(self.tid, self.op, self.key)

        with patch("rex_flow.db.git_ops.merge_ff_only_fixed_sha",
                   wraps=git_ops.merge_ff_only_fixed_sha) as run:
            with ThreadPoolExecutor(max_workers=2) as pool:
                clients = [pool.submit(confirm) for _ in range(2)]
                for result in clients:
                    self.assertEqual(result.result()["status"], "merged")
            self.assertEqual(self.db.merge(self.tid, self.op, self.key)["status"], "merged")
            run.assert_called_once()
        self.assertEqual(self.db.task(self.tid)["state"], "merged")
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.db.conn.execute("SELECT COUNT(*) FROM approvals WHERE op_id=?",
                                              (self.op,)).fetchone()[0], 1)

    def assert_refused(self, expected_ref, key):
        with patch("rex_flow.db.git_ops.merge_ff_only_fixed_sha") as run:
            with self.assertRaises(ValueError):
                self.db.merge(self.tid, self.op, key)
            run.assert_not_called()
        self.assertNotIn(self.db.task(self.tid)["state"], ("merging", "merged"))
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), expected_ref)

    def test_wrong_candidate_cannot_use_request(self):
        self.assert_refused(self.base, "0" * 64)

    def test_appended_commit_invalidates_confirmation(self):
        second = self.db.request_merge(self.tid)["op_id"]
        commit(self.wt, "logic", "unreviewed")
        self.assert_refused(self.base, self.key)
        self.assertEqual(self.op_status(), "superseded")
        self.assertEqual(self.db._operation(second)["status"], "superseded")
        self.assertEqual(self.db.wait_events()[-1]["kind"], "merge_rejected")

    def test_policy_drift_rejects_live_and_reopened_clients(self):
        original = self.db.config
        config.save_config(self.main, dict(original, verify_cmd=["different"]))
        self.assert_refused(self.base, self.key)
        with Database(self.main) as fresh:
            with self.assertRaisesRegex(ValueError, "候选键已失效"):
                fresh.request_merge(self.tid)
        config.save_config(self.main, original)
        self.assert_refused(self.base, self.key)

    def test_repreparation_retires_requests_even_for_identical_key(self):
        candidate = self.db.prepare(self.tid)
        self.assertEqual(candidate["candidate_key"], self.key)
        self.assertEqual(candidate["state"], "reviewing")
        self.assertEqual(self.op_status(), "superseded")
        self.assert_refused(self.base, self.key)

    def test_target_moved_after_request(self):
        moved = commit(self.main, "external", "new base")
        self.assert_refused(moved, self.key)


if __name__ == "__main__":
    unittest.main()
