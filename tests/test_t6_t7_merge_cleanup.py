"""Git integration tests use real, disposable repositories under rex-flow only."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow.git_ops import (
    GitError, changed_entries, changed_paths_with_renames, check_merge_preconditions,
    create_worktree, git, inspect_worktree_delivery, main_worktree, merge_ff_only_fixed_sha,
    merge_recovery_state, normalize_common_dir, prepare_candidate_ff, safe_cleanup_worktree,
)


def commit(repo, name, contents):
    (repo / name).write_text(contents)
    git(repo, "add", "-f", "--", name)
    git(repo, "commit", "-qm", "隔离测试提交")
    return git(repo, "rev-parse", "HEAD")


class WorktreeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT, prefix=".t6-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.main = self.root / "main repo"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        self.base = commit(self.main, ".gitignore", "*.local\ncache/\n")
        self.task = create_worktree(self.main, self.root / "task 1", "flow/t1", self.base)

    def merge_args(self, head):
        return self.main, "refs/heads/main", self.base, head, "refs/heads/flow/t1"

    def recover(self, head):
        return merge_recovery_state(self.main, "main", self.base, head)

    def test_fixed_head_recovers_after_ref_update_without_second_merge(self):
        head = commit(self.task, "code", "verified")
        self.assertEqual(self.recover(head), "aborted")
        # Inherited Git variables must not redirect writes to the task worktree.
        with patch.dict(os.environ, GIT_DIR=str(self.task / ".git"), GIT_WORK_TREE=str(self.task)):
            self.assertEqual(merge_ff_only_fixed_sha(*self.merge_args(head)), head)
        self.assertEqual(self.recover(head), "merged")
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), head)
        with self.assertRaises(GitError):
            merge_ff_only_fixed_sha(*self.merge_args(head))
        commit(self.main, "other", "subsequent")
        self.assertEqual(self.recover(head), "needs_audit")

    def test_task_drift_and_base_drift_are_independent_vetoes(self):
        head = commit(self.task, "code", "verified")
        later = commit(self.task, "code", "unreviewed")
        with self.assertRaises(GitError):
            merge_ff_only_fixed_sha(*self.merge_args(head))
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), self.base)
        moved = commit(self.main, "main-only", "new base")
        with self.assertRaises(GitError):
            merge_ff_only_fixed_sha(*self.merge_args(later))
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), moved)
        self.assertEqual(self.recover(later), "dirty_or_diverged")
        with self.assertRaises(GitError):
            check_merge_preconditions(self.main, "main", moved, later, "flow/t1")

    def test_reject_wrong_tree_branch_in_progress_and_hidden_or_dirty_files(self):
        head = commit(self.task, "code", "H")
        args = self.merge_args(head)
        with self.assertRaises(GitError):
            check_merge_preconditions(self.task, "flow/t1", *args[2:])
        git(self.main, "switch", "-qc", "other")
        with self.assertRaises(GitError):
            merge_ff_only_fixed_sha(*args)
        git(self.main, "switch", "-q", "main")
        for marker in ["MERGE_HEAD", "rebase-merge"]:
            with self.subTest(marker=marker):
                path = self.main / ".git" / marker
                path.write_text(head)
                with self.assertRaises(GitError):
                    check_merge_preconditions(*args)
                path.unlink()
        git(self.main, "update-index", "--assume-unchanged", ".gitignore")
        with self.assertRaises(GitError):
            check_merge_preconditions(*args)
        git(self.main, "update-index", "--no-assume-unchanged", ".gitignore")
        local = self.main / "scratch"
        local.write_text("user data")
        with self.assertRaises(GitError):
            check_merge_preconditions(*args)
        git(self.main, "add", "--", "scratch")
        with self.assertRaises(GitError):
            check_merge_preconditions(*args)
        self.assertEqual(self.recover(head), "dirty_or_diverged")
        self.assertEqual(local.read_text(), "user data")

    def test_ignored_name_collision_keeps_original(self):
        head = commit(self.task, "secret.local", "candidate")
        secret = self.main / "secret.local"
        secret.write_text("personal")
        self.assertEqual(git(self.main, "status", "--porcelain"), "")
        with self.assertRaises(GitError):
            merge_ff_only_fixed_sha(*self.merge_args(head))
        self.assertEqual(secret.read_text(), "personal")
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), self.base)

    def test_rebase_is_local_and_preserves_other_branch(self):
        old = commit(self.task, "old\tname", "old")
        git(self.task, "branch", "backup", old)
        git(self.task, "config", "rebase.updateRefs", "true")
        git(self.task, "mv", "--", "old\tname", "new\nname")
        git(self.task, "commit", "-qm", "测试重命名")
        h = inspect_worktree_delivery(self.task, "flow/t1", old)
        self.assertEqual(changed_paths_with_renames(self.task, old, h), {"old\tname", "new\nname"})
        self.assertEqual(changed_entries(self.task, old, h), [("R", "old\tname"), ("R", "new\nname")])
        moved = commit(self.main, "main-only", "base")
        with self.assertRaises(GitError):
            prepare_candidate_ff(self.main, "flow/t1", h)
        result = prepare_candidate_ff(self.task, "main", moved)
        self.assertEqual(result["status"], "prepared")
        self.assertEqual(result["head_sha"], inspect_worktree_delivery(self.task, "flow/t1", moved))
        self.assertEqual(git(self.main, "rev-parse", "backup"), old)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), moved)

    def test_conflict_is_left_in_task_only(self):
        commit(self.task, "same", "worker")
        moved = commit(self.main, "same", "owner")
        result = prepare_candidate_ff(self.task, "main", moved)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["conflicts"], ["same"])
        self.assertTrue(git(self.task, "ls-files", "--unmerged"))
        self.assertEqual((self.main / "same").read_text(), "owner")
        self.assertFalse(git(self.main, "status", "--porcelain"))
        self.assertEqual(safe_cleanup_worktree(self.main, self.task)["status"], "cleanup_pending")

    def test_cleanup_checks_each_ignored_file_and_keeps_branch(self):
        cache = self.task / "cache"
        cache.mkdir()
        (cache / "generated").write_text("disposable")
        personal = cache / "personal"
        personal.write_text("not disposable")
        self.assertFalse(git(self.task, "status", "--porcelain"))
        result = safe_cleanup_worktree(self.main, self.task, ["cache/generated", "cache"])
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertEqual(personal.read_text(), "not disposable")
        personal.unlink()
        result = safe_cleanup_worktree(self.main, self.task, ["cache/generated"])
        self.assertEqual(result["status"], "cleaned")
        self.assertFalse(self.task.exists())
        self.assertEqual(git(self.main, "rev-parse", "flow/t1"), self.base)

    def test_force_ignored_preserves_changed_head_and_switched_branch(self):
        head = commit(self.task, "code", "unmerged")
        cache = self.task / "output.local"
        cache.write_text("generated")
        for expected in (self.base, head):
            with self.subTest(expected=expected):
                if expected == head:
                    git(self.task, "switch", "-qc", "personal")
                result = safe_cleanup_worktree(self.main, self.task, expected_head_sha=expected,
                                               force_ignored=True)
                self.assertEqual(result["status"], "cleanup_pending")
                self.assertEqual(cache.read_text(), "generated")
                self.assertEqual((self.task / "code").read_text(), "unmerged")

    def test_cleanup_preserves_replacement_tree_and_moved_original(self):
        moved = self.root / "moved task"
        git(self.main, "worktree", "move", str(self.task), str(moved))
        git(self.main, "worktree", "add", "-b", "personal", str(self.task), self.base)
        for path, branch in ((self.task, "personal"), (moved, "flow/t1")):
            with self.subTest(path=path):
                self.assertEqual(git(path, "status", "--porcelain"), "")
                self.assertEqual(safe_cleanup_worktree(self.main, path)["status"], "cleanup_pending")
                self.assertEqual(git(path, "branch", "--show-current"), branch)

    def test_cleanup_preserves_tree_after_branch_switch_at_same_commit(self):
        git(self.task, "switch", "-c", "personal")
        result = safe_cleanup_worktree(self.main, self.task, expected_head_sha=self.base)
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertEqual(git(self.task, "branch", "--show-current"), "personal")

    def test_cleanup_rechecks_expected_head_when_supplied(self):
        head = commit(self.task, "later", "new work")
        result = safe_cleanup_worktree(self.main, self.task, expected_head_sha=self.base)
        self.assertEqual(result["status"], "cleanup_pending")
        self.assertEqual((self.task / "later").read_text(), "new work")
        result = safe_cleanup_worktree(self.main, self.task, expected_head_sha=head)
        self.assertEqual(result["status"], "cleaned")
        self.assertEqual(git(self.main, "rev-parse", "flow/t1"), head)

    def test_cleanup_refuses_primary_unregistered_symlink_and_dirty_tree(self):
        self.assertEqual(normalize_common_dir(self.main), normalize_common_dir(self.task))
        self.assertEqual(main_worktree(self.task), self.main)
        unknown = self.root / "other"
        unknown.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(self.task)
        for forbidden in (self.main, unknown, alias):
            with self.subTest(path=forbidden):
                self.assertEqual(safe_cleanup_worktree(self.main, forbidden)["status"], "cleanup_pending")
                self.assertTrue(forbidden.is_dir())
        git(self.task, "switch", "--detach")
        self.assertEqual(safe_cleanup_worktree(self.main, self.task)["status"], "cleanup_pending")
        git(self.task, "switch", "flow/t1")
        scratch = self.task / "work"
        scratch.write_text("unfinished")
        self.assertEqual(safe_cleanup_worktree(self.main, self.task, ["work"])["status"], "cleanup_pending")
        self.assertEqual(scratch.read_text(), "unfinished")


if __name__ == "__main__":
    unittest.main()
