"""State and authority tests using disposable local repositories and separate DB clients."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, git_ops
from rex_flow.db import Database
from rex_flow.git_ops import git


def commit(repo, filename="source", content="update"):
    (repo / filename).write_text(content)
    git(repo, "add", "--", filename)
    git(repo, "commit", "-qm", "隔离测试提交")
    return git(repo, "rev-parse", "HEAD")


class StateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".state-test-")))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": str(self.root), "HOME": str(self.root),
            "REX_FLOW_STATE_DIR": str(self.root / "state"), "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True))
        self.repo = self.root / "main"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        self.base = commit(self.repo, content="base")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))

    def start(self, **kwargs):
        self.tid = self.db.add("编写测试", **kwargs)["task_id"]
        self.ref = "flow/" + self.tid
        self.wt = git_ops.create_worktree(
            self.repo, self.db.directory / "worktrees" / self.tid, self.ref, self.base)
        self.coder = self.db.start_attempt(self.tid, "coder", self.base, worktree=self.wt, task_ref=self.ref)

    def report(self, **extra):
        return self.db.record_report(self.tid, "coder", payload={"status": "done", **extra}, **self.coder)

    def test_no_commit_dirty_staged_untracked_empty_or_wrong_branch_cannot_report_done(self):
        self.start()
        path = self.wt / "source"
        with self.assertRaises(ValueError):
            self.report()
        path.write_text("staged")
        with self.assertRaises(ValueError):
            self.report()
        git(self.wt, "add", "source")
        with self.assertRaises(ValueError):
            self.report()
        path.write_text("base")
        git(self.wt, "add", "source")
        git(self.wt, "commit", "--allow-empty", "-qm", "空提交")
        with self.assertRaises(ValueError):
            self.report()
        commit(self.wt)
        loose = self.wt / "loose.swift"
        loose.write_text("loose")
        with self.assertRaises(ValueError):
            self.report()
        loose.unlink()
        git(self.wt, "switch", "-qc", "wrong")
        with self.assertRaises(ValueError):
            self.report()
        self.assertEqual(self.db.task(self.tid)["state"], "coding")
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reports").fetchone()[0], 0)

    def test_same_payload_returns_original_different_payload_role_or_bad_token_audited(self):
        self.start()
        commit(self.wt)
        self.assertEqual(self.db.validate_token("coder", self.coder["token"]), self.tid)
        with self.assertRaises(ValueError):
            self.db.record_report(self.tid, "reviewer", payload={}, **self.coder)
        with self.assertRaises(ValueError):
            self.db.record_report(self.tid, "coder", self.coder["attempt_id"], "bad", {})
        first = self.report(summary="完成")
        self.assertEqual(first, self.db.record_report(self.tid, "coder", **self.coder,
                                                       payload={"summary": "完成", "status": "done"}))
        with self.assertRaises(ValueError):
            self.report(summary="不同")
        with self.assertRaises(PermissionError):
            self.db.validate_token("coder", self.coder["token"])
        events = self.db.wait_events()
        self.assertEqual(sum(e["kind"] == "reported" for e in events), 1)
        self.assertEqual(sum(e["kind"] == "report_rejected" for e in events), 3)
        self.assertNotIn(self.coder["token"], str(events))
        self.assertEqual(self.db.task(self.tid)["state"], "checking")

    def test_old_attempt_and_reports_after_cancellation_are_rejected(self):
        self.start()
        old = self.coder
        self.db.stop_attempt(self.tid, old["attempt_id"])
        self.assertEqual(self.db.task(self.tid)["state"], "stalled")
        new = self.db.start_attempt(self.tid, "coder", self.base, worktree=self.wt, task_ref=self.ref)
        commit(self.wt)
        with self.assertRaises(ValueError):
            self.report()
        self.assertEqual(self.db.cancel(self.tid)["state"], "cancelling")
        self.coder = new
        with self.assertRaises(ValueError):
            self.report()
        self.db.stop_attempt(self.tid, new["attempt_id"])
        self.assertEqual(self.db.task(self.tid)["state"], "cancelled")
        with self.assertRaises(ValueError):
            self.report()
        self.assertEqual((self.wt / "source").read_text(), "update")
        self.assertNotEqual(git(self.repo, "rev-parse", self.ref), self.base)

    def test_atomic_rollback_including_event(self):
        self.start()
        commit(self.wt)
        self.assertEqual(self.db.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        before = self.db.wait_events()
        with patch.object(self.db, "_event", side_effect=sqlite3.OperationalError("模拟磁盘故障")):
            with self.assertRaises(sqlite3.OperationalError):
                self.report()
        self.assertEqual(self.db.wait_events(), before)
        self.assertEqual(self.db.task(self.tid)["state"], "coding")
        self.assertEqual(self.db.conn.execute("SELECT count(*) FROM reports").fetchone()[0], 0)
        self.assertEqual(self.report()["state"], "checking")

    def test_processes_race_to_report_once(self):
        self.start()
        commit(self.wt)
        script = """
import json, sys
from rex_flow.db import Database
with Database(sys.argv[1]) as db:
    attempt = json.loads(sys.stdin.readline())
    result = db.record_report(sys.argv[2], "coder", payload={"status":"done"}, **attempt)
    print(json.dumps(result))
"""
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        processes = [self.enterContext(subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(self.repo), self.tid], env=env, cwd=ROOT,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda p: p.communicate(json.dumps(self.coder), timeout=30), processes))
        for p, (out, err) in zip(processes, results):
            self.assertEqual(p.returncode, 0, err)
            self.assertEqual(json.loads(out)["state"], "checking")
        self.assertEqual(json.loads(results[0][0]), json.loads(results[1][0]))
        self.assertEqual(sum(e["kind"] == "reported" for e in self.db.wait_events()), 1)

    def test_concurrent_clients_do_not_lose_updates(self):
        count = 3
        barrier = threading.Barrier(count, timeout=30)

        def write_batch(index):
            with Database(self.repo) as client:
                barrier.wait()
                return [client.add(f"任务 {index}-{i}")["task_id"] for i in range(6)]

        with ThreadPoolExecutor(max_workers=count) as pool:
            ids = {tid for group in pool.map(write_batch, range(count)) for tid in group}
        self.assertEqual(len(ids), count * 6)
        self.assertEqual(len(self.db.tasks()), len(ids))
        self.assertEqual(len(self.db.wait_events()), len(ids))

    def test_failed_or_cancelled_upstream_blocks_entire_chain(self):
        for state in ("failed", "cancelled"):
            top = self.db.add(state)["task_id"]
            mid = self.db.add("下游", depends_on=[top])["task_id"]
            end = self.db.add("间接", depends_on=[mid])["task_id"]
            if state == "failed":
                self.db.fail(top, "测试故障")
            else:
                self.db.cancel(top)
            for tid in [mid, end]:
                self.assertEqual(self.db.task(tid)["state"], "blocked")
                self.assertIn(top, self.db.task(tid)["blocked_reason"])
            self.assertEqual(self.db.add("晚到", depends_on=[mid])["state"], "blocked")
        with self.assertRaises(ValueError):
            self.db.add("非法", depends_on=["unknown"])

    def test_design_requires_prior_authorization_and_actual_scope_is_checked(self):
        tid = self.db.add("改稿", owned_paths=["designs"])["task_id"]
        wt = git_ops.create_worktree(self.repo, self.root / "design", "flow/design", self.base)
        with self.assertRaises(ValueError):
            self.db.start_attempt(tid, "coder", self.base, worktree=wt, task_ref="flow/design")
        self.db.approve_design(tid, "v8-提案-3")
        a = self.db.start_attempt(tid, "coder", self.base, worktree=wt, task_ref="flow/design")
        commit(wt, "unrelated", "超范围")
        with self.assertRaises(ValueError):
            self.db.record_report(tid, "coder", payload={"status": "done"}, **a)
        self.assertEqual(self.db.task(tid)["blocked_reason"], "scope_violation")

    def test_ui_gate_rechecks_files_on_merge(self):
        self.start()
        path = "AIFinanceApp/App/ContentView.swift"
        (self.wt / path).parent.mkdir(parents=True)
        head = commit(self.wt, path)
        self.report()
        key = self.db.prepare(self.tid)["candidate_key"]
        for role, result in (("reviewer", {"decision": "approve"}), ("verifier", {"passed": True})):
            attempt = self.db.start_attempt(self.tid, role, head)
            with self.assertRaises(ValueError):
                self.db.record_report(self.tid, role, payload={"candidate_key": "wrong", **result},
                                      **attempt)
            self.db.record_report(self.tid, role, payload={"candidate_key": key, **result}, **attempt)
        self.assertEqual(self.db.task(self.tid)["state"], "awaiting_acceptance")
        with self.assertRaises(ValueError):
            self.db.request_merge(self.tid)
        scenes = []
        for width in (375, 402, 440):
            for appearance in ("light", "dark"):
                image = self.root / f"{width}-{appearance}.png"
                image.write_bytes(image.name.encode())
                scenes.append({"platform": "ios", "width": width, "appearance": appearance,
                               "path": image.name, "sha256": hashlib.sha256(image.read_bytes()).hexdigest()})
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({"candidate_key": key, "scenes": scenes}))
        self.db.accept_ui(self.tid, manifest)
        op = self.db.request_merge(self.tid)
        image.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.db.merge(self.tid, op["op_id"], key)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_disjoint_tasks_still_require_separate_worktrees(self):
        self.start(owned_paths=["source"])
        other = self.db.add("不同目录", owned_paths=["other"])["task_id"]
        with self.assertRaisesRegex(ValueError, "已被任务"):
            self.db.start_attempt(other, "coder", self.base, worktree=self.wt, task_ref=self.ref)
        self.assertEqual(self.db.task(other)["state"], "queued")

    def test_new_swift_file_auto_reserves_project_and_undeclared_addition_blocks(self):
        self.assertIn("xcode_project", self.db.add(
            "新文件", owned_paths=["New.swift"])["shared_resources"])
        self.start(owned_paths=["Module"])
        (self.wt / "Module").mkdir()
        commit(self.wt, "Module/New.swift")
        with self.assertRaisesRegex(ValueError, "共享资源未预约"):
            self.report()
        self.assertEqual(self.db.task(self.tid)["blocked_reason"], "scope_violation")
        with self.assertRaises(ValueError):
            self.db.prepare(self.tid)
        self.assertEqual(self.db.task(self.tid)["state"], "blocked")

    def test_review_changes_require_a_new_round_and_old_report_expires(self):
        self.start()
        first = self.coder
        head = commit(self.wt)
        self.report()
        key = self.db.prepare(self.tid)["candidate_key"]
        reviewer = self.db.start_attempt(self.tid, "reviewer", head)
        result = self.db.record_report(self.tid, "reviewer", payload={
            "candidate_key": key, "decision": "changes"}, **reviewer)
        self.assertEqual(result["state"], "fixing")
        self.coder = self.db.start_attempt(
            self.tid, "coder", head, worktree=self.wt, task_ref=self.ref)
        with self.assertRaises(ValueError):
            self.db.record_report(self.tid, "coder", payload={"status": "done"}, **first)
        commit(self.wt, "source", "fixed")
        self.report()
        new = self.db.prepare(self.tid)
        self.assertNotEqual(key, new["candidate_key"])
        self.assertEqual(new["round"], 2)

    def test_interrupted_review_and_verification_resume_only_the_same_role(self):
        self.start()
        head = commit(self.wt)
        self.report()
        key = self.db.prepare(self.tid)["candidate_key"]
        for role, fields in (("reviewer", {"decision": "approve"}), ("verifier", {"passed": True})):
            old = self.db.start_attempt(self.tid, role, head)
            self.db.stop_attempt(self.tid, old["attempt_id"])
            with self.assertRaisesRegex(ValueError, "中断的角色"):
                self.db.start_attempt(self.tid, "coder", head, worktree=self.wt, task_ref=self.ref)
            current = self.db.start_attempt(self.tid, role, head)
            payload = {"candidate_key": key, **fields}
            with self.assertRaises(ValueError):
                self.db.record_report(self.tid, role, payload=payload, **old)
            self.db.record_report(self.tid, role, payload=payload, **current)
        self.assertEqual(self.db.task(self.tid)["state"], "ready_to_merge")

    def test_resource_lock_persists_across_review(self):
        self.start(owned_paths=["source"], shared_resources=["xcode_project"])
        commit(self.wt)
        self.report()
        self.db.prepare(self.tid)
        tid = self.db.add("另一个模块", owned_paths=["project.yml"])["task_id"]
        wt = git_ops.create_worktree(self.repo, self.root / "other", "flow/other", self.base)
        with self.assertRaisesRegex(ValueError, "共享资源"):
            self.db.start_attempt(tid, "coder", self.base, worktree=wt, task_ref="flow/other")
        self.assertEqual(self.db.task(tid)["state"], "queued")

