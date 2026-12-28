"""Dogfood regressions: real prepare CLI, disposable Git worktrees and SQLite state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, git_ops
from rex_flow.db import Database
from rex_flow.git_ops import create_worktree, git
from rex_flow.models import CandidateKey, compute_candidate_key


def commit(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", "-f", "--", name)
    git(repo, "commit", "-qm", f"更新 {name}")
    return git(repo, "rev-parse", "HEAD")


class PrepareRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".hotfix-1-"))
        self.root = Path(tmp)
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "PYTHONDONTWRITEBYTECODE": "1",
            "REX_FLOW_STATE_DIR": str(self.root / "state"), "REX_FLOW_ROLE": "human",
        }, clear=True))
        self.main = self.root / "main repo"
        self.main.mkdir()
        git(self.main, "init", "-qb", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        start = commit(self.main, ".gitignore", "DerivedData/\n*.local\n")
        self.policy = config.init_project(self.main)
        self.db = self.enterContext(Database(self.main))
        task = self.db.add("保留构建缓存", owned_paths=["feature"])
        self.tid = task["task_id"]
        self.ref = f"refs/heads/flow/{self.tid}"
        self.runs = self.db.directory / "runs"
        path = self.db.directory / "worktrees" / self.tid
        self.wt = create_worktree(self.main, path, self.ref, start)
        coder = self.db.start_attempt(self.tid, "coder", start, worktree=self.wt, task_ref=self.ref)
        self.old = commit(self.wt, "feature", "task")
        result = self.db.record_report(self.tid, "coder", payload={"status": "done"}, **coder)
        self.assertEqual(result["state"], "checking")
        self.cache = self.wt / "DerivedData/cache.bin"
        self.cache.parent.mkdir()
        self.cache.write_bytes(b"\x00cache\xff")

    def prepare(self, base, *, blocked=False):
        result = subprocess.run([ROOT / "bin/rex-flow", "prepare", self.tid], cwd=self.main,
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, int(blocked), (result.stdout, result.stderr))
        task = self.db.task(self.tid)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), base)
        self.assertEqual(git(self.main, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(git(self.wt, "symbolic-ref", "HEAD"), self.ref)
        self.assertEqual(git(self.main, "rev-parse", self.ref), task["head_sha"])
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), task["head_sha"])
        self.assertEqual((self.wt / "feature").read_text(), "task")
        self.assertEqual(self.cache.read_bytes(), b"\x00cache\xff")
        self.assertEqual(git(self.wt, "status", "--porcelain", "-uall"), "")
        if blocked:
            self.assertTrue(json.loads(result.stderr)["error"])
            self.assertEqual((task["state"], task["blocked_from_state"]), ("blocked", "preparing"))
            self.assertEqual(task["head_sha"], self.old)
            self.assertIsNone(task["candidate_key"])
            return task["blocked_reason"]
        self.assertEqual(json.loads(result.stdout), task)
        self.assertEqual(task["state"], "reviewing")
        self.assertIsNone(task["blocked_from_state"])
        self.assertIsNone(task["blocked_reason"])
        self.assertEqual(task["base_sha"], base)
        self.assertNotEqual(task["head_sha"], self.old)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD^"), base)
        key = CandidateKey(self.policy["project_id"], self.tid, "refs/heads/main", base,
                           task["head_sha"], task["brief_digest"], self.policy["gate_version"])
        self.assertEqual(task["candidate_key"], compute_candidate_key(key))
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_cache_survives_rebase_and_fresh_candidate_is_frozen(self):
        base = commit(self.main, "upstream", "main")
        self.prepare(base)
        self.assertEqual((self.wt / "upstream").read_text(), "main")

    def test_rebase_without_local_identity_uses_task_committer(self):
        git(self.main, "config", "user.name", "Upstream")
        git(self.main, "config", "user.email", "upstream@example.invalid")
        base = commit(self.main, "upstream", "main")
        for key in ("user.name", "user.email"):
            git(self.main, "config", "--unset", key)
        # Disable machine-dependent guesses. Reading this isolated HOME's config must fail.
        git(self.main, "config", "user.useConfigOnly", "true")
        (self.root / ".gitconfig").write_text("[invalid\n")
        local = self.main / ".git/config"
        before = local.read_bytes()

        self.prepare(base)

        self.assertEqual(git(self.wt, "show", "-s", "--format=%cn <%ce>", "HEAD"),
                         "Test <test@example.invalid>")
        self.assertEqual(local.read_bytes(), before)

    def test_new_tracked_file_cannot_overwrite_ignored_private_file(self):
        private = self.wt / "private.local"
        private.write_text("private")
        base = commit(self.main, "private.local", "tracked")
        reason = self.prepare(base, blocked=True)
        self.assertEqual(private.read_text(), "private")
        self.assertEqual((self.main / "private.local").read_text(), "tracked")
        self.assertIn("private.local", reason)

    def test_prepare_retries_after_user_moves_collision_aside(self):
        private = self.wt / "private.local"
        private.write_text("private")
        base = commit(self.main, "private.local", "tracked")
        self.prepare(base, blocked=True)
        saved = private.rename(self.root / "saved.local")
        self.prepare(base)
        self.assertEqual(saved.read_text(), "private")
        self.assertEqual(private.read_text(), "tracked")

    def test_conflict_is_preserved_only_inside_runs(self):
        base = commit(self.main, "feature", "upstream")
        reason = self.prepare(base, blocked=True)
        self.assertIn("rebase_conflict", reason)
        self.assertIn("feature", reason)
        trees = [entry.parent for entry in self.runs.rglob(".git")]
        self.assertEqual(len(trees), 1)
        self.assertIn(str(trees[0]), reason)
        self.assertIn("feature", git(trees[0], "ls-files", "--unmerged"))
        self.assertEqual((self.main / "feature").read_text(), "upstream")

    def test_ignore_rule_removed_blocks_before_branch_move_and_allows_retry(self):
        base = commit(self.main, ".gitignore", "*.local\n")
        self.assertIn("DerivedData/cache.bin", self.prepare(base, blocked=True))
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.old)
        # A later upstream commit restores the rule. No local cache cleanup needed.
        commit(self.main, ".gitignore", "DerivedData/\n*.local\n")
        self.prepare(commit(self.main, "upstream", "main"))

    def test_recheck_local_edits_before_installing_rebase(self):
        base = commit(self.main, "upstream", "main")

        def edit_after_fetch(repo, *args):
            result = git(repo, *args)
            if "fetch" in args:
                (self.wt / "feature").write_text("concurrent edit")
            return result

        with patch.object(git_ops, "git", side_effect=edit_after_fetch):
            with self.assertRaisesRegex(ValueError, "未提交"):
                self.db.prepare(self.tid)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), base)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.old)
        self.assertEqual((self.wt / "feature").read_text(), "concurrent edit")
        self.assertEqual(self.cache.read_bytes(), b"\x00cache\xff")
        self.assertFalse(list(self.runs.iterdir()))

    def test_concurrent_ref_move_is_not_overwritten_by_install(self):
        base = commit(self.main, "upstream", "main")

        def move_after_checkout(repo, *args):
            result = git(repo, *args)
            if args[:2] == ("checkout", "--no-overwrite-ignore"):
                git(self.main, "update-ref", self.ref, base, self.old)
            return result

        with patch.object(git_ops, "git", side_effect=move_after_checkout):
            with self.assertRaisesRegex(ValueError, "更新引用"):
                self.db.prepare(self.tid)
        self.assertEqual(git(self.main, "rev-parse", self.ref), base)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), base)
        self.assertEqual(self.db.task(self.tid)["state"], "blocked")
        self.assertEqual(self.cache.read_bytes(), b"\x00cache\xff")

    def test_base_moves_at_ref_update_restores_clean_original_checkout(self):
        commit(self.main, "upstream", "main")

        def advance_after_checkout(repo, *args):
            result = git(repo, *args)
            if args[:3] == ("checkout", "--no-overwrite-ignore", "--detach"):
                commit(self.main, "later", "later")
            return result

        with patch.object(git_ops, "git", side_effect=advance_after_checkout):
            with self.assertRaisesRegex(ValueError, "更新引用"):
                self.db.prepare(self.tid)
        self.assertEqual(git(self.wt, "symbolic-ref", "HEAD"), self.ref)
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.old)
        self.assertFalse((self.wt / "upstream").exists())
        self.prepare(git(self.main, "rev-parse", "HEAD"))

    def test_new_ignored_file_in_copy_prevents_removal_only(self):
        base = commit(self.main, "upstream", "main")

        def write_after_fetch(repo, *args):
            result = git(repo, *args)
            if "fetch" in args:
                (Path(args[-2]) / "private.local").write_text("keep me")
            return result

        with patch.object(git_ops, "git", side_effect=write_after_fetch):
            task = self.db.prepare(self.tid)
        self.assertEqual((task["state"], task["base_sha"]), ("reviewing", base))
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), task["head_sha"])
        copies = list(self.runs.iterdir())
        self.assertEqual(len(copies), 1)
        self.assertEqual((copies[0] / "private.local").read_text(), "keep me")
        events = [e for e in self.db.wait_events() if e["kind"] == "rebase_cleanup_pending"]
        self.assertEqual(len(events), 1)
        self.assertIn(str(copies[0]), events[0]["payload"]["reason"])

    def block(self, *, preparing=True):
        with self.db.transaction():
            task = self.db.task(self.tid)
            if preparing:
                task = self.db._move(task, "preparing")
            self.db._move(task, "blocked", "保留原始原因")

    def assert_retry_refused(self):
        def snapshot():
            return (self.db.task(self.tid), self.db._active(self.tid),
                    git(self.wt, "symbolic-ref", "HEAD"),
                    git(self.wt, "rev-parse", "HEAD", self.ref, "refs/heads/main"),
                    git(self.wt, "status", "--porcelain", "--ignored", "-uall"),
                    (self.wt / "feature").read_bytes(), self.cache.read_bytes())

        before = snapshot()
        with self.assertRaises(ValueError):
            self.db.prepare(self.tid)
        self.assertEqual(snapshot(), before)

    def test_retry_rejects_other_blocked_origin(self):
        self.block(preparing=False)
        self.assert_retry_refused()

    def test_retry_rejects_active_attempt(self):
        self.block()
        # Simulate a live attempt still owned by the launcher.
        self.db.conn.execute(
            "INSERT INTO attempts(attempt_id,task_id,role,round,start_sha,brief_digest,token_hash,created_at) "
            "SELECT 'live',task_id,role,round,start_sha,brief_digest,'token',created_at FROM attempts"
        )
        self.assertIsNotNone(self.db._active(self.tid))
        self.assert_retry_refused()

    def test_retry_rejects_different_branch_at_identical_head(self):
        self.block()
        git(self.wt, "switch", "-qc", "another-task")
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.old)
        self.assert_retry_refused()

    def test_branch_switch_during_prepare_does_not_rebase_another_branch(self):
        base = commit(self.main, "upstream", "main")
        prepare = git_ops.prepare_candidate_ff

        def switch_before_git(*args, **kwargs):
            git(self.wt, "switch", "-qc", "other")
            return prepare(*args, **kwargs)

        with patch.object(git_ops, "prepare_candidate_ff", side_effect=switch_before_git):
            with self.assertRaisesRegex(ValueError, "任务分支已改变"):
                self.db.prepare(self.tid)
        self.assertEqual(git(self.wt, "rev-parse", "other", self.ref), self.old + "\n" + self.old)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), base)
        self.assertFalse(list(self.runs.iterdir()))

    def test_retry_rejects_unreported_head_drift(self):
        self.block()
        commit(self.wt, "feature", "late edit")
        self.assert_retry_refused()
