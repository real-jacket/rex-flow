"""Recovery of a stopped Coder in an isolated Git project."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, git_ops, scheduler, wrapper
from rex_flow.db import Database
from rex_flow.git_ops import git


def commit(tree, name, text):
    (tree / name).write_text(text)
    git(tree, "add", "--", name)
    git(tree, "commit", "-qm", "测试交付")
    return git(tree, "rev-parse", "HEAD")


class SealTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".seal-"))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp,
            "REX_FLOW_STATE_DIR": str(Path(tmp) / "state"), "REX_FLOW_ROLE": "human",
        }, clear=True))
        self.main = Path(tmp) / "main"
        self.main.mkdir()
        git(self.main, "init", "-qb", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        commit(self.main, "owned", "base")
        config.init_project(self.main)
        self.db = self.enterContext(Database(self.main))
        self.tid = self.db.add("补封存", owned_paths=["owned"])["task_id"]

        def interrupted(argv, cwd, **kwargs):
            self.tree = cwd
            self.first = commit(cwd, "owned", "first")
            return subprocess.CompletedProcess(argv, 1)

        with self.assertRaisesRegex(ValueError, "退出码"):
            scheduler.dispatch_coder(self.db, self.tid, launch_mode="local", runner=interrupted)

    def stop_next_round(self):
        attempt = self.db.start_attempt(self.tid, "coder", self.first, worktree=self.tree,
                                        task_ref=self.db.task(self.tid)["task_ref"])
        with self.assertRaises(ValueError):
            self.db.seal_stalled_coding(self.tid)
        self.db.stop_attempt(self.tid, attempt["attempt_id"])

    def assert_refused(self, reason):
        before = self.db.task(self.tid), self.db.wait_events()
        with self.assertRaisesRegex(ValueError, reason):
            self.db.seal_stalled_coding(self.tid)
        self.assertEqual((self.db.task(self.tid), self.db.wait_events()), before)
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reports").fetchone()[0], 0)

    def test_reject_unchanged_latest_start_dirty_tree_and_wrong_branch(self):
        self.stop_next_round()
        # This HEAD already descends from main, but predates this attempt.
        self.assert_refused("新提交")
        commit(self.tree, "owned", "second")
        (self.tree / "owned").write_text("unsaved")
        self.assert_refused("未提交")
        self.assertEqual((self.tree / "owned").read_text(), "unsaved")
        git(self.tree, "switch", "-qc", "wrong")
        self.assert_refused("分支")

    def test_rebased_delivery_still_requires_current_target_and_owned_paths(self):
        self.stop_next_round()
        commit(self.main, "upstream", "outside scope")
        git(self.tree, "rebase", "main")
        commit(self.tree, "unowned", "unauthorized")
        self.assert_refused("scope_violation")
        commit(self.main, "later", "target moved again")
        self.assert_refused("新提交")

    def test_recover_rebased_attempt_preserves_launch_for_cross_family_review(self):
        target = commit(self.main, "upstream", "outside scope")

        def interrupted(argv, cwd, **kwargs):
            git(cwd, "rebase", "main")
            commit(cwd, "owned", "fixed")
            return subprocess.CompletedProcess(argv, 1)

        with self.assertRaisesRegex(ValueError, "退出码"):
            scheduler.dispatch_coder(self.db, self.tid, launch_mode="local", runner=interrupted,
                                      coder_spec={"cli": "codex"})
        task = self.db.seal_stalled_coding(self.tid)
        self.assertEqual((task["round"], task["state"]), (2, "checking"))
        self.assertFalse(git_ops.is_ancestor(self.tree, self.first, task["head_sha"]))
        self.assertEqual(wrapper.coder_spec(self.db, task).cli, "codex")
        with self.assertRaises(ValueError):
            self.db.seal_stalled_coding(self.tid)
        candidate = self.db.prepare(self.tid)
        self.assertEqual((candidate["state"], candidate["base_sha"]), ("reviewing", target))

    def test_seal_cannot_skip_configured_coder_check(self):
        config.save_config(self.main, dict(self.db.config, coder_check=[sys.executable, "-c", "exit(1)"]))
        self.db = self.enterContext(Database(self.main))
        self.assert_refused("快速检查失败")

    def assert_no_adoption(self):
        before = self.db.tasks(), self.db.wait_events()
        self.db.reconcile(adopt_merged=True)
        self.assertEqual((self.db.tasks(), self.db.wait_events()), before)

    def test_adoption_requires_merged_ref_and_clean_task_tree(self):
        task = self.db.seal_stalled_coding(self.tid)
        self.assert_no_adoption()
        git(self.main, "merge", "--ff-only", task["task_ref"])
        for name in ("owned", "untracked"):
            with self.subTest(name=name):
                path = self.tree / name
                path.write_text("local edits")
                self.assert_no_adoption()
                self.assertEqual(path.read_text(), "local edits")
                if name == "owned":
                    path.write_text("first")

    def test_adoption_skips_active_reviewer_even_after_manual_merge(self):
        self.db.seal_stalled_coding(self.tid)
        task = self.db.prepare(self.tid)
        reviewer = self.db.start_attempt(self.tid, "reviewer", task["head_sha"])
        git(self.main, "merge", "--ff-only", task["task_ref"])
        self.assert_no_adoption()
        self.assertEqual(self.db.validate_token("reviewer", reviewer["token"]), self.tid)

    def test_adoption_skips_initial_branch_without_a_delivery(self):
        tid = self.db.add("未交付", owned_paths=["other"])["task_id"]
        with self.assertRaisesRegex(ValueError, "退出码"):
            scheduler.dispatch_coder(self.db, tid, launch_mode="local",
                                     runner=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1))
        task = self.db.task(tid)
        self.assertEqual(task["round"], 1)
        self.assertEqual(git(self.main, "rev-parse", task["task_ref"]), git(self.main, "rev-parse", "HEAD"))
        self.assert_no_adoption()
