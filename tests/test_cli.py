"""Stage A CLI checks through the executable, isolated Git trees and actual WAL DB."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import cli
from rex_flow.db import Database
from rex_flow.git_ops import create_worktree, git


class CliTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".cli-")))
        self.enterContext(patch.dict(os.environ, REX_FLOW_STATE_DIR=str(self.root / "state"),
                                     REX_FLOW_ROLE="human", TMPDIR=str(self.root),
                                     PYTHONDONTWRITEBYTECODE="1"))
        os.environ.pop("REX_FLOW_ATTEMPT_TOKEN", None)
        self.repo = self.root / "main repo"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "commit", "-qm", "初始提交", "--allow-empty")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.config = self.cli("--repo", self.repo, "init", cwd=self.root)

    def cli(self, *args, role="human", token=None, code=0, cwd=None):
        env = dict(os.environ, REX_FLOW_ROLE=role)
        if token is not None:
            env["REX_FLOW_ATTEMPT_TOKEN"] = token
        result = subprocess.run([ROOT / "bin/rex-flow", *args], cwd=cwd or self.repo,
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        self.assertEqual(result.stdout if code else result.stderr, "")
        body = json.loads(result.stderr if code else result.stdout)
        if code:
            self.assertTrue(body["error"])
        return body

    def test_registration_add_design_and_cancel(self):
        self.assertEqual(self.config["main_repo"], str(self.repo))
        self.assertEqual(self.config["target_ref"], "refs/heads/main")
        task = self.cli("add", "设计规范", "--brief", "先核对提案", "--owned-path", "DESIGN.md",
                        "--owned-path", "docs/", "--shared-resource", "guide", "--ui-scope",
                        "design_spec", "--repo", self.repo, cwd=self.root, role="lead")
        self.assertEqual(task["owned_paths"], ["DESIGN.md", "docs"])
        self.assertEqual(task["required_scopes"], ["design_spec"])
        self.assertIn("guide", task["shared_resources"])
        tid = task["task_id"]
        self.assertEqual(self.cli("status"), [task])
        self.assertEqual(self.cli("show", tid), task)
        self.cli("approve-design", tid, "--proposal-version", "v2", role="lead", code=3)
        approval = self.cli("approve-design", tid, "--proposal-version", "v2")
        self.assertTrue(approval["design_approval_id"])
        child = self.cli("add", "依赖任务", "--depends-on", tid)
        self.assertEqual(self.cli("cancel", tid)["state"], "cancelled")
        self.assertEqual(self.cli("show", child["task_id"])["state"], "blocked")
        self.assertEqual(self.cli("reconcile"), [])

    def test_read_replay_and_explicit_ack(self):
        self.cli("add", "第一项")
        self.cli("add", "第二项")
        events = self.cli("events", "--consumer", "reader")
        self.assertEqual(len(events), 2)
        first, last = (str(event["seq"]) for event in events)
        self.assertEqual(self.cli("wait-events", "--consumer", "reader", "--timeout", "0"), events)
        self.assertEqual(self.cli("events", "--consumer", "reader", "--ack", first, role="lead"),
                         events[1:])
        self.assertEqual(self.cli("events", "--consumer", "reader"), events[1:])
        self.assertEqual(self.cli("events", "--consumer", "other"), events)
        self.assertEqual(self.cli("wait-events", "--after", last, "--timeout", "0"), [])
        self.assertEqual(self.cli("events", "--consumer", "reader", "--after", "0"), events)
        self.cli("events", "--consumer", "reader", "--ack", last, "--after", str(2**63), code=2)
        self.assertEqual(self.cli("events", "--consumer", "reader"), events[1:])

    def test_block_snapshot_is_scoped_read_only_and_bounded(self):
        identity = self.cli("status", "--board-identity")
        empty = self.cli("board", "--json")
        self.assertEqual(empty["key"], identity["key"])
        self.assertEqual((empty["total"], empty["tasks"]), (0, []))
        with Database(self.repo) as db:
            for i in range(99):
                db.add(f"任务 {i}")
            db.add("审核候选")
            db.add("测试\033]0;title\007", brief="一\n二\u202e" + "文" * 500)
            db.conn.execute("UPDATE tasks SET state='blocked', blocked_from_state='preparing', "
                            "blocked_reason=? WHERE task_id='T-099'",
                            ('rebase_conflict ["src/列表.swift","b"] 副本 /tmp/private',))
            db.conn.execute("UPDATE tasks SET state='ready_to_merge', candidate_key='sha' "
                            "WHERE task_id IN ('T-100', 'T-101')")
            db.conn.execute("INSERT INTO merge_ops VALUES ('private-op','T-100','sha','secret','main','queued')")
            before = db.conn.execute("PRAGMA data_version").fetchone()[0]
            snap = self.cli("board", "--json", "--once", role="lead")
            self.assertEqual(db.conn.execute("PRAGMA data_version").fetchone()[0], before)
            self.assertEqual(snap["seq"], db.wait_events()[-1]["seq"])
        self.assertEqual((snap["total"], len(snap["tasks"])), (101, 100))
        pending, queued = snap["tasks"][:2]
        self.assertEqual((pending["id"], pending["label"], pending["attention"]), ("T-101", "待确认", True))
        self.assertEqual((queued["state"], queued["attention"]), ("merge_queued", False))
        self.assertEqual(snap["tasks"][2]["reason"], "列表.swift ×2")
        self.assertNotIn("/tmp/private", str(snap))
        self.assertTrue(pending["title"].isprintable() and pending["brief"].isprintable())
        self.assertEqual(len(pending["brief"]), 320)
        self.assertEqual(set(pending), {"id", "title", "state", "attention", "reason", "label", "brief", "time"})
        self.assertNotIn("private-op", str(snap))
        self.assertNotIn(str(self.repo), str(snap))
        for option in ("--plain", "--osc-status", "--panel=tasks"):
            self.cli("board", "--json", option, code=2)

    def test_restored_panel_scopes_root_and_requires_human_interactive_mode(self):
        parser = cli.build_parser()
        root = os.environ["REX_FLOW_STATE_DIR"]
        command = ["--repo", str(self.repo), "board", "--panel", "arch", "--workspace-root"]
        with patch("rex_flow.board.run") as run_board:
            for extra in (["relative"], [str(self.root / "other")], [root, "--once"],
                          [root, "--plain"], [root, "--json"], [root, "--panel", "all"]):
                with self.subTest(extra=extra), self.assertRaises(cli.UsageError):
                    cli.run(parser.parse_args(command + extra))
            args = parser.parse_args(command + [root])
            for env in (dict(REX_FLOW_ROLE="lead"), dict(REX_FLOW_ATTEMPT_TOKEN="worker"),
                        dict(REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN="worker")):
                with patch.dict(os.environ, env), self.assertRaises(PermissionError):
                    cli.run(args)
            run_board.assert_not_called()
            del os.environ["REX_FLOW_STATE_DIR"]
            def check_root(*args, **kwargs):
                self.assertEqual(os.environ["REX_FLOW_STATE_DIR"], root)
                raise RuntimeError("panel exit")
            run_board.side_effect = check_root
            with self.assertRaisesRegex(RuntimeError, "panel exit"):
                cli.run(args)
            run_board.assert_called_once_with(self.repo, panel="arch", workspace=True)
            self.assertNotIn("REX_FLOW_STATE_DIR", os.environ)

    def test_workspace_validates_session_role_and_uses_main_checkout(self):
        command = ["--repo", str(self.repo), "workspace", "--session-id", "session:demo"]
        parser = cli.build_parser()
        with patch("rex_flow.rex_bridge.open_workspace", return_value={"created": True}) as launch:
            for mode, options in (("board3", []), ("lead3", ["--mode", "lead3"])):
                self.assertEqual(cli.run(parser.parse_args(command + options)), {"created": True})
                launch.assert_called_once_with("session:demo", self.repo, mode)
                launch.reset_mock()
            for role in ("coder", "reviewer", "verifier", "lead"):
                with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN="restricted"):
                    with self.assertRaises(PermissionError):
                        cli.run(parser.parse_args(command))
            launch.assert_not_called()
        self.cli("workspace", code=2)
        self.cli("workspace", "--session-id", "  ", code=2)
        self.cli("workspace", "--session-id", "s", "--mode", "other", code=2)
        self.assertEqual(self.cli("events"), [])

    def test_panel_defaults_and_standard_library_snapshots(self):
        self.assertEqual(cli.build_parser().parse_args(["board"]).panel, "all")
        self.cli("board", "--panel", "unknown", code=2)
        self.cli("add", "中文窗格任务")
        for name, expected in (("composer", "最近加入"), ("arch", "流程状态"),
                               ("tasks", "中文窗格任务"), ("all", "中文窗格任务")):
            output = subprocess.check_output(
                [sys.executable, "-I", "-S", "-B", ROOT / "bin/rex-flow", "board",
                 "--panel", name, "--once", "--plain"], cwd=self.repo, text=True, timeout=15)
            self.assertIn(expected, output)
            self.assertIn("T-001", output)
            self.assertNotIn("\x1b", output)

    def test_cli_errors_and_denied_roles(self):
        self.cli("show", code=2)
        self.cli("add", "不合法", "--owned-path", "../outside", code=1)
        self.cli("events", "--ack", "1", code=2)
        self.cli("wait-events", "--timeout", "nan", code=2)
        self.cli("merge", "T-001", "--op-id", "x", code=2)
        self.cli("init", role="lead", code=3)
        self.cli("add", "越权", role="coder", token="invalid", code=3)
        self.cli("status", role="coder", code=3)
        self.cli("status", role="reviewer", token="invalid", code=3)
        self.cli("cancel", "T-001", token="invalid", code=3)
        self.assertEqual(self.cli("status"), [])

    def start_coder(self, db, tid):
        ref = f"flow/{tid}"
        wt = create_worktree(self.repo, self.root / "worktree", ref, self.base)
        return wt, db.start_attempt(tid, "coder", self.base, task_ref=ref, worktree=wt)

    def test_reopen_requires_idle_task_authorized_role_and_reason(self):
        tid = self.cli("add", "修复回归")["task_id"]
        self.cli("reopen", tid, code=2)
        self.cli("reopen", tid, "--reason", "未派发", code=1)
        with Database(self.repo) as db:
            wt, attempt = self.start_coder(db, tid)
            before, events = db.task(tid), db.wait_events()
            self.cli("reopen", tid, "--reason", "越权", role="coder",
                     token=attempt["token"], cwd=wt, code=3)
            with self.assertRaisesRegex(ValueError, "正在执行"):
                db.reopen_for_fix(tid, "仍在执行")
            self.assertEqual((db.task(tid), db.wait_events()), (before, events))
            blocked = db.stop_attempt(tid, attempt["attempt_id"], "原诊断", blocked=True)
            self.cli("reopen", tid, "--reason", "  ", code=1)
            self.assertEqual(db.task(tid), blocked)
            result = self.cli("reopen", tid, "--reason", " 补充回归 ", role="lead")
            self.assertEqual(result["state"], "fixing")
            self.assertEqual(result["brief_digest"], blocked["brief_digest"])
            self.cli("reopen", tid, "--reason", "重复打回", code=1)
            reopened = [e for e in db.wait_events() if e["kind"] == "task_reopened"]
            self.assertEqual(len(reopened), 1)
            self.assertEqual(reopened[0]["payload"], {
                "role": "lead", "previous": "blocked", "blocked_from_state": "coding",
                "reason": "补充回归",
            })

    def test_lead_seals_stalled_coder_delivery_before_prepare(self):
        tid = self.cli("add", "补封存", "--owned-path", "logic")["task_id"]
        with Database(self.repo) as db:
            wt, attempt = self.start_coder(db, tid)
            (wt / "logic").write_text("fixed\n")
            git(wt, "add", "--", "logic")
            git(wt, "commit", "-qm", "交付后中断")
            head = git(wt, "rev-parse", "HEAD")
            self.cli("seal", tid, role="coder", token=attempt["token"], cwd=wt, code=3)
            stalled = db.stop_attempt(tid, attempt["attempt_id"])
            self.assertEqual((stalled["state"], stalled["blocked_from_state"]), ("stalled", "coding"))
        sealed = self.cli("seal", tid, role="lead")
        self.assertEqual((sealed["state"], sealed["head_sha"]), ("checking", head))
        events = self.cli("events")
        self.assertEqual([e["task_id"] for e in events if e["kind"] == "delivery_sealed"], [tid])
        prepared = self.cli("prepare", tid)
        self.assertEqual((prepared["state"], prepared["head_sha"]), ("reviewing", head))

    def test_human_adopts_external_fast_forward_and_cleans_ignored_build_tree(self):
        tid = self.cli("add", "外部合入")["task_id"]
        with Database(self.repo) as db:
            wt, coder = self.start_coder(db, tid)
            (wt / ".gitignore").write_text("DerivedData/\n")
            (wt / "logic").write_text("delivered\n")
            git(wt, "add", "--", ".gitignore", "logic")
            git(wt, "commit", "-qm", "本地交付")
            db.record_report(tid, "coder", payload={"status": "done"}, **coder)
            before = db.task(tid)
            git(self.repo, "merge", "--ff-only", before["task_ref"])
            git(self.repo, "commit", "-qm", "后续提交", "--allow-empty")
            target = git(self.repo, "rev-parse", "HEAD")
            cache = wt / "DerivedData" / "output"
            cache.parent.mkdir()
            cache.write_text("generated")

            self.cli("reconcile")
            self.cli("reconcile", "--adopt-merged", role="lead", code=3)
            self.assertEqual(db.task(tid), before)
            self.cli("reconcile", "--adopt-merged")
            adopted = db.task(tid)
            self.assertEqual((adopted["state"], adopted["head_sha"], adopted["base_sha"]),
                             ("merged", before["head_sha"], target))
            self.assertEqual(adopted["version"], before["version"] + 1)
            self.cli("reconcile", "--adopt-merged")
            self.assertEqual(db.task(tid), adopted)
            event, = [e for e in db.wait_events() if e["kind"] == "external_merge_adopted"]
            self.assertEqual(event["task_id"], tid)
            self.assertEqual(event["payload"]["previous_state"], before["state"])
            self.assertEqual(event["payload"]["adopted_head_sha"], before["head_sha"])
            self.assertEqual(event["payload"]["target_sha"], target)

            self.assertEqual(cache.read_text(), "generated")
            self.cli("cleanup", tid, "--force-ignored")
            self.assertFalse(wt.exists())
            self.assertEqual(db.task(tid)["state"], "merged")
            self.assertEqual(db.task(tid)["cleanup_state"], "cleaned")
            self.assertEqual(git(self.repo, "rev-parse", before["task_ref"]), before["head_sha"])
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), target)

    def test_worker_scope_role_and_expiry(self):
        other = self.cli("add", "不可见")["task_id"]
        tid = self.cli("add", "可见")["task_id"]
        with Database(self.repo) as db:
            wt, attempt = self.start_coder(db, tid)
            worker = dict(role="coder", token=attempt["token"], cwd=wt)
            self.assertEqual(self.cli("status", **worker), [db.task(tid)])
            self.cli("board", "--json", **worker, code=3)
            self.assertEqual(self.cli("show", tid, **worker), db.task(tid))
            self.cli("show", other, code=3, **worker)
            events = self.cli("events", **worker)
            self.assertEqual({event["task_id"] for event in events}, {tid})
            self.cli("events", "--consumer", "reader", "--ack", str(events[0]["seq"]),
                     code=3, **worker)
            self.assertEqual(db.cursor("reader"), 0)
            self.cli("status", role="reviewer", token=attempt["token"], code=3)
            # Expire the token after a long poll starts and before it returns.
            wait = db.wait_events

            def expire_while_waiting(after, timeout):
                # Simulate the trusted launcher stopping the attempt in a separate process.
                with patch.dict(os.environ, REX_FLOW_ROLE="human"):
                    os.environ.pop("REX_FLOW_ATTEMPT_TOKEN", None)
                    db.stop_attempt(tid, attempt["attempt_id"])
                return wait(after, timeout)

            args = cli.build_parser().parse_args(["wait-events", "--repo", str(wt), "--timeout", "0"])
            with patch.dict(os.environ, REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN=attempt["token"]):
                with patch.object(Database, "wait_events", side_effect=expire_while_waiting):
                    with self.assertRaises(PermissionError):
                        cli.run(args)
            self.cli("status", code=3, **worker)

    def test_accept_ui_request_and_confirm_exact_candidate(self):
        tid = self.cli("add", "Web 验收", "--owned-path", "web")["task_id"]
        with Database(self.repo) as db:
            wt, coder = self.start_coder(db, tid)
            (wt / "web").mkdir()
            (wt / "web/page").write_text("test")
            git(wt, "add", "--", "web/page")
            git(wt, "commit", "-qm", "隔离测试")
            head = git(wt, "rev-parse", "HEAD")
            db.record_report(tid, "coder", payload={"status": "done"}, **coder)
            key = db.prepare(tid)["candidate_key"]
            for role, result in (("reviewer", {"decision": "approve"}), ("verifier", {"passed": True})):
                attempt = db.start_attempt(tid, role, head)
                db.record_report(tid, role, payload={"candidate_key": key, **result}, **attempt)
        self.cli("request-merge", tid, role="lead", code=1)
        evidence = self.root / "report.txt"
        evidence.write_bytes(b"web test report")
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "candidate_key": key, "scenes": [{"platform": "web", "path": evidence.name,
                                              "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}],
        }))
        self.cli("accept-ui", tid, "--manifest", manifest, role="lead", code=3)
        accepted = self.cli("accept-ui", tid, "--manifest", manifest)
        self.assertEqual(accepted["state"], "ready_to_merge")
        request = self.cli("request-merge", tid, role="lead")
        self.assertEqual(str(UUID(request["op_id"])), request["op_id"])
        self.assertEqual(request["candidate_key"], key)
        command = ("merge", tid, "--op-id", request["op_id"], "--confirm")
        self.cli(*command, key, role="lead", code=3)
        self.cli(*command, key[:8], code=1)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.cli(*command, key)["status"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)


if __name__ == "__main__":
    unittest.main()
