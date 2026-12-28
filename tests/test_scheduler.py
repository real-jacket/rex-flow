"""Scheduler integration with disposable Git worktrees, SQLite and an offline verifier."""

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

from rex_flow import config, git_ops, scheduler
from rex_flow.db import Database
from rex_flow.git_ops import git


def commit(repo, name, contents):
    (repo / name).write_text(contents)
    git(repo, "add", "--", name)
    git(repo, "commit", "-qm", "隔离测试提交")
    return git(repo, "rev-parse", "HEAD")


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".scheduler-"))
        root = Path(tmp)
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": tmp, "HOME": tmp,
            "REX_FLOW_ROLE": "human", "REX_FLOW_STATE_DIR": str(root / "state"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True))
        self.main = root / "main"
        self.main.mkdir()
        git(self.main, "init", "-q", "-b", "main")
        git(self.main, "config", "user.name", "Test")
        git(self.main, "config", "user.email", "test@example.invalid")
        self.base = commit(self.main, ".gitignore", "*.local\n")
        settings = config.init_project(self.main)
        config.save_config(self.main, dict(settings, verify_cmd=["fake-verifier"]))
        self.db = self.enterContext(Database(self.main))

    def add(self, name):
        return self.db.add(name, owned_paths=[name])["task_id"]

    def start(self, tid, base):
        ref = f"refs/heads/flow/{tid}"
        path = self.db.directory / "worktrees" / tid
        wt = git_ops.create_worktree(self.main, path, ref, base)
        attempt = self.db.start_attempt(tid, "coder", base, worktree=wt, task_ref=ref)
        return wt, attempt

    def enqueue(self, tid, base):
        wt, coder = self.start(tid, base)
        head = commit(wt, self.db.task(tid)["owned_paths"][0], "task change\n")
        self.db.record_report(tid, "coder", payload={"status": "done", "head_sha": head}, **coder)
        candidate = self.db.prepare(tid)
        reviewer = self.db.start_attempt(tid, "reviewer", head)
        payload = {"decision": "approve", "candidate_key": candidate["candidate_key"],
                   "base_sha": base, "head_sha": head, "risk": "low", "findings": [],
                   "tool_denied": False, "context_complete": True}
        self.db.record_report(tid, "reviewer", payload=payload, **reviewer)
        self.assertEqual(self.db.task(tid)["state"], "verify_queued")
        return candidate

    def dispatch_fix(self, tid, note=None):
        with patch.object(scheduler.rex_bridge, "new_window", return_value={}) as launch:
            result = scheduler.dispatch_coder(self.db, tid, session_id="offline", note=note)
        task = self.db.task(tid)
        self.assertEqual((task["state"], task["round"], task["candidate_key"]), ("coding", 2, None))
        if note:
            self.assertNotIn(note.splitlines()[0], str(launch.call_args))
        brief = self.db.directory / "briefs" / f"{tid}-v2.md"
        self.assertEqual(brief.stat().st_mode & 0o777, 0o400)
        context = json.loads(brief.read_text().split("本轮上下文\n")[1].splitlines()[0])
        self.db.stop_attempt(tid, result["attempt_id"])
        return context

    def test_reopen_prepare_conflict_preserves_worktree_and_forwards_both_notes(self):
        tid = self.add("conflict")
        candidate = self.enqueue(tid, self.base)
        tree = Path(candidate["worktree"])
        # Ignored files force prepare to retain the conflict in a detached copy.
        (tree / "cache.local").write_text("private")
        commit(self.main, "conflict", "upstream change\n")
        with self.assertRaisesRegex(ValueError, "rebase_conflict"):
            self.db.prepare(tid)
        blocked = self.db.task(tid)
        self.assertEqual((blocked["state"], blocked["blocked_from_state"]), ("blocked", "preparing"))
        reason = "保留上游修正并解决冲突"
        reopened = self.db.reopen_for_fix(tid, reason)
        self.assertEqual((reopened["state"], reopened["round"]), ("fixing", 1))
        self.assertEqual(git(tree, "rev-parse", "HEAD"), candidate["head_sha"])
        self.assertEqual((tree / "conflict").read_text(), "task change\n")
        self.assertEqual((tree / "cache.local").read_text(), "private")
        note = "补充边界用例\n不修改其他路径"
        context = self.dispatch_fix(tid, note)
        for expected in (blocked["blocked_reason"], reason, note):
            self.assertIn(expected, context["fix_note"])
        self.assertEqual(context["previous_report"]["decision"], "approve")

    def test_reopen_after_review_or_verification_keeps_latest_report(self):
        for state in ("verify_queued", "awaiting_acceptance", "ready_to_merge"):
            with self.subTest(state=state):
                scope = "ios" if state == "awaiting_acceptance" else "none"
                tid = self.db.add(state, owned_paths=[state], ui_scope=scope)["task_id"]
                task = self.enqueue(tid, self.base)
                if state != "verify_queued":
                    verifier = self.db.start_attempt(tid, "verifier", task["head_sha"])
                    report = {"passed": True, "candidate_key": task["candidate_key"]}
                    self.db.record_report(tid, "verifier", payload=report, **verifier)
                self.assertEqual(self.db.task(tid)["state"], state)
                if state == "ready_to_merge":
                    op = self.db.request_merge(tid)
                reason = "复验发现滚动异常"
                with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
                    self.assertEqual(self.db.reopen_for_fix(tid, reason)["state"], "fixing")
                if state == "ready_to_merge":
                    self.assertEqual(self.db.operation_status(op["op_id"])["status"], "superseded")
                context = self.dispatch_fix(tid)
                self.assertIn(reason, context["fix_note"])
                if state == "verify_queued":
                    self.assertEqual(context["previous_report"]["decision"], "approve")
                else:
                    self.assertEqual(context["previous_report"], report)

    def test_second_round_coder_can_deliver_after_rebase_onto_updated_main(self):
        tid = self.add("owned")
        first = self.enqueue(tid, self.base)
        self.db.reopen_for_fix(tid, "变基后修复")
        target = commit(self.main, "upstream", "outside task scope\n")

        def coder(argv, cwd, **kwargs):
            self.assertEqual(git(cwd, "rev-parse", "HEAD"), first["head_sha"])
            git(cwd, "rebase", "main")
            commit(cwd, "owned", "fixed\n")
            return subprocess.CompletedProcess(argv, 0)

        result = scheduler.dispatch_coder(self.db, tid, launch_mode="local", runner=coder)
        self.assertEqual(result["state"], "checking")
        task = self.db.task(tid)
        head = git(task["worktree"], "rev-parse", "HEAD")
        self.assertEqual((task["round"], task["head_sha"]), (2, head))
        self.assertEqual(git(self.main, "merge-base", first["head_sha"], head), self.base)
        candidate = self.db.prepare(tid)
        self.assertEqual((candidate["state"], candidate["base_sha"], candidate["head_sha"]),
                         ("reviewing", target, head))

    def test_fifo_keeps_conflict_requires_fresh_review_and_verifies_tail(self):
        # T-002, T-003, T-001 enter the queue in that order.
        tail, first, middle = (self.add(name) for name in ("tail", "conflict", "independent"))
        conflict = self.enqueue(first, self.base)
        stale = self.enqueue(middle, self.base)
        moved = commit(self.main, "conflict", "upstream change\n")
        current = self.enqueue(tail, moved)
        observed = []

        def verify(command, **kwargs):
            self.assertEqual(command, ["fake-verifier"])
            self.assertEqual(Path(kwargs["cwd"]), Path(current["worktree"]))
            self.assertEqual(self.db.task(first)["state"], "blocked")
            self.assertEqual(self.db.task(middle)["state"], "reviewing")
            observed.append([t["task_id"] for t in self.db.tasks() if t["state"] == "verifying"])
            return subprocess.CompletedProcess(command, 0, stdout="Ran 2 tests in 0.01s\nOK\n", stderr="")

        results = scheduler.process_verify_queue(self.db, runner=verify)
        self.assertEqual([row["task_id"] for row in results], [first, middle, tail])
        self.assertEqual(observed, [[tail]])
        blocked = self.db.task(first)
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("rebase_conflict", blocked["blocked_reason"])
        self.assertIn("conflict", git(conflict["worktree"], "ls-files", "--unmerged"))
        updated = self.db.task(middle)
        self.assertEqual(updated["state"], "reviewing")
        self.assertEqual(updated["base_sha"], moved)
        self.assertNotEqual(updated["head_sha"], stale["head_sha"])
        self.assertNotEqual(updated["candidate_key"], stale["candidate_key"])
        self.assertEqual(self.db.task(tail)["state"], "ready_to_merge")
        records = self.db.conn.execute("SELECT candidate_key, passed FROM verifications")
        self.assertEqual([tuple(r) for r in records], [(current["candidate_key"], 1)])
        self.assertEqual(scheduler.process_verify_queue(self.db, runner=verify), [])
        self.assertEqual(observed, [[tail]])
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), moved)
        self.assertFalse(git(self.main, "status", "--porcelain"))

    def test_verify_next_limits_execution_and_prevents_a_second_consumer(self):
        first, second = self.add("one"), self.add("two")
        self.enqueue(first, self.base)
        self.enqueue(second, self.base)

        def verify(command, **kwargs):
            # A second scheduler sees the claimed slot even while the verifier runs.
            with Database(self.main) as peer:
                self.assertEqual(peer.task(first)["state"], "verifying")
                self.assertEqual(scheduler.process_verify_queue(peer, runner=self.fail), [])
                self.assertEqual(peer.task(second)["state"], "verify_queued")
            return subprocess.CompletedProcess(command, 0, stdout="Ran 2 tests in 0.01s\nOK\n", stderr="")

        result, = scheduler.process_verify_queue(self.db, runner=verify, limit=1)
        self.assertEqual(result["task_id"], first)
        self.assertEqual(self.db.task(first)["state"], "ready_to_merge")
        self.assertEqual(self.db.task(second)["state"], "verify_queued")

    def test_cancelling_verifier_retains_slot_until_process_exit(self):
        first, second = self.add("running"), self.add("next")
        current = self.enqueue(first, self.base)
        self.enqueue(second, self.base)
        attempt = self.db.start_attempt(first, "verifier", current["head_sha"])
        self.assertEqual(self.db.cancel(first)["state"], "cancelling")
        self.assertEqual(scheduler.process_verify_queue(self.db, runner=self.fail), [])
        self.db.stop_attempt(first, attempt["attempt_id"])
        self.assertFalse(self.db.verifier_busy())
        self.assertEqual(self.db.task(second)["state"], "verify_queued")

    def test_cleanup_waits_for_confirmed_cancellation(self):
        tid = self.add("unfinished")
        wt, attempt = self.start(tid, self.base)
        with patch.object(git_ops, "safe_cleanup_worktree") as remove:
            with self.assertRaises(ValueError):
                scheduler.cleanup_task(self.db, tid)
            self.assertEqual(self.db.cancel(tid)["state"], "cancelling")
            with self.assertRaises(ValueError):
                scheduler.cleanup_task(self.db, tid)
            remove.assert_not_called()
        self.assertTrue(wt.is_dir())
        self.db.stop_attempt(tid, attempt["attempt_id"])
        self.assertEqual(self.db.task(tid)["state"], "cancelled")
        scheduler.cleanup_task(self.db, tid)
        self.assertEqual(self.db.task(tid)["cleanup_state"], "cleaned")
        self.assertFalse(wt.exists())
        self.assertEqual(git(self.main, "rev-parse", f"flow/{tid}"), self.base)

    def test_adopt_external_merge_supersedes_request_and_force_only_removes_ignored_files(self):
        tid = self.add("logic")
        task = self.enqueue(tid, self.base)
        head = task["head_sha"]
        verifier = self.db.start_attempt(tid, "verifier", head)
        self.db.record_report(tid, "verifier", **verifier,
                              payload={"passed": True, "candidate_key": task["candidate_key"]})
        op = self.db.request_merge(tid)
        git(self.main, "merge", "--ff-only", task["task_ref"])
        target = commit(self.main, "subsequent", "later change")
        tree = Path(task["worktree"])
        cache = tree / "build.local" / "output"
        cache.parent.mkdir()
        cache.write_text("generated")

        self.db.reconcile(adopt_merged=True)
        merged = self.db.task(tid)
        self.assertEqual((merged["state"], merged["head_sha"], merged["base_sha"]),
                         ("merged", head, target))
        self.assertEqual(self.db.operation_status(op["op_id"])["status"], "superseded")
        audit, = [e["payload"] for e in self.db.wait_events() if e["kind"] == "external_merge_adopted"]
        self.assertEqual((audit["previous_state"], audit["adopted_head_sha"], audit["target_sha"]),
                         ("ready_to_merge", head, target))

        for name in ("logic", "untracked"):
            with self.subTest(name=name):
                source = tree / name
                source.write_text("unfinished")
                result = scheduler.cleanup_task(self.db, tid, force_ignored=True)
                self.assertEqual((result["state"], result["cleanup_state"]), ("merged", "cleanup_pending"))
                self.assertEqual(source.read_text(), "unfinished")
                self.assertEqual(cache.read_text(), "generated")
                if name == "logic":
                    git(tree, "restore", "--", name)
                else:
                    source.unlink()

        cleaned = scheduler.cleanup_task(self.db, tid, force_ignored=True)
        self.assertEqual((cleaned["state"], cleaned["cleanup_state"]), ("merged", "cleaned"))
        self.assertFalse(tree.exists())
        self.assertEqual(git(self.main, "rev-parse", task["task_ref"]), head)
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), target)

    def test_merged_survives_pending_cleanup_until_exact_file_is_allowed(self):
        tid = self.add("logic")
        task = self.enqueue(tid, self.base)
        key = task["candidate_key"]
        verifier = self.db.start_attempt(tid, "verifier", task["head_sha"])
        self.db.record_report(tid, "verifier", payload={"passed": True, "candidate_key": key},
                              **verifier)
        op = self.db.request_merge(tid)
        self.db.merge(tid, op["op_id"], key)
        wt = Path(task["worktree"])
        file = wt / "output.local"
        file.write_text("preserve until explicitly allowed")
        scheduler.cleanup_task(self.db, tid)
        pending = self.db.task(tid)
        self.assertEqual(pending["state"], "merged")
        self.assertEqual(pending["cleanup_state"], "cleanup_pending")
        self.assertEqual(file.read_text(), "preserve until explicitly allowed")
        event = self.db.wait_events()[-1]
        self.assertEqual((event["task_id"], event["kind"]), (tid, "cleanup"))
        self.assertIn("output.local", event["payload"]["reason"])
        scheduler.cleanup_task(self.db, tid, allowed_generated_paths=[file.name])
        cleaned = self.db.task(tid)
        self.assertEqual(cleaned["state"], "merged")
        self.assertEqual(cleaned["cleanup_state"], "cleaned")
        self.assertFalse(wt.exists())
        self.assertEqual(git(self.main, "rev-parse", "HEAD"), task["head_sha"])
        self.assertEqual(git(self.main, "rev-parse", task["task_ref"]), task["head_sha"])
        with patch.object(git_ops, "safe_cleanup_worktree") as remove:
            scheduler.cleanup_task(self.db, tid)
            remove.assert_not_called()
        self.assertEqual(self.db.task(tid), cleaned)


if __name__ == "__main__":
    unittest.main()
