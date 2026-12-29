"""Real project DB, synthetic Rex identities. Never open a real window or send agent input."""

from contextlib import nullcontext
from functools import partial
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import cli, config, lead, models, watcher
from rex_flow.db import Database
from rex_flow.git_ops import git
from rex_flow.rex_bridge import RexBridge, RexError

SID, BID = "session:chosen", "block:agent"


class LeadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".lead-")))
        tools = self.root / "tools"
        tools.mkdir()
        self.exe = tools / "codex"
        self.exe.touch(mode=0o700)
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(tools) + ":" + os.environ["PATH"], "HOME": str(self.root),
            "TMPDIR": str(self.root), "REX_FLOW_STATE_DIR": str(self.root / "state"),
        }, clear=True))
        self.repo = self.repository("示例 项目")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))
        self.bridge = Mock(spec=RexBridge)
        self.bridge.whoami.return_value = {"host_id": "local"}
        self.bridge.block_exists.return_value = True
        self.bridge.prompt_methods.return_value = {"format"}
        self.bridge.has_draft.return_value = False
        self.bridge.send_prompt.return_value = {"submitted": True}
        self.bridge.create_tab.return_value = dict(session_id=SID, window_id="window:agent", block_ids=[BID])
        self.block = {"block_id": BID, "host_id": "local"}
        self.win = {"window_id": "window:agent", "focused_block_id": BID, "layers": [{"blocks": [self.block]}]}
        self.view = {"session_id": SID, "active_window_id": "window:other", "windows": [self.win]}
        self.bridge._api.return_value = self.view
        self.fg = dict(user_id=os.getuid(), pid=42, path=str(self.exe), cwd=str(self.repo))
        self.bridge.block_process.return_value = dict(foreground=self.fg)
        self.record = dict(effective_app="codex", owner={"pid": 42}, state="idle", updated_at="stamp1")
        self.bridge.block_status.return_value = {"records": [self.record]}
        self.stop = threading.Event()
        self.parser = cli.build_parser()

    def repository(self, name):
        repo = self.root / name
        repo.mkdir()
        git(repo, "init", "-qb", "main")
        return repo

    def command(self, *args, repo=None):
        return lead.command(repo or self.repo, self.parser.parse_args(["lead", *args]), self.bridge)

    def inspect(self):
        return self.command("inspect", "--session-id", SID, "--lead-block", self.block["block_id"])

    def bind(self, *extra):
        return self.command("bind", "--session-id", SID, "--lead-block", self.block["block_id"],
                            "--expect", self.command("status")["generation"], "--target-ref", "main",
                            "--confirm", self.inspect()["fingerprint"], *extra)

    def tick(self, db=None):
        return lead._tick(db or self.db, self.bridge, self.stop, debounce=0)

    def state(self):
        return lead.binding(self.db.directory)

    def test_only_human_can_manage_and_no_approval_powers(self):
        for role in ("lead", "coder", "human"):
            with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN="token"):
                with self.assertRaises(PermissionError):
                    self.command("status")
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            for cmd in ("lead", "approve-design", "accept-ui", "merge"):
                with self.assertRaises(PermissionError):
                    models.authorize(cmd)
        self.assertEqual(self.bridge.mock_calls, [])

    def test_context_uses_current_subdir_no_implicit_initialization(self):
        repo = self.repository("other")
        sub = repo / "src"
        sub.mkdir()
        self.fg["cwd"] = str(sub)
        self.assertEqual(self.inspect()["repo"], str(repo))
        self.assertEqual(self.command("context", "--session-id", SID, "--lead-block", BID)["repo"], str(repo))
        self.assertFalse(self.command("status", repo=repo)["registered"])
        self.assertFalse(config.project_dir(repo).exists())
        with self.assertRaisesRegex(RexError, "目录"):
            self.bind()
        self.assertEqual(self.command("status")["status"], "unbound")

    def test_reject_wrong_host_shell_worker_and_stale_identity(self):
        fingerprint = self.inspect()["fingerprint"]
        for obj, key, value in ((self.view, "session_id", "session:other"), (self.block, "host_id", "remote"),
                                (self.win, "label", "↪ T-123"), (self.fg, "path", "/bin/sh"),
                                (self.fg, "user_id", os.getuid()+1), (self.block, "block_id", "block:gone")):
            with patch.dict(obj, {key: value}), self.assertRaises(RexError):
                self.command("inspect", "--session-id", SID, "--lead-block", BID)
        self.fg["pid"] += 1
        with self.assertRaisesRegex(RexError, "变化"):
            self.command("bind", "--expect", "none", "--target-ref", "main", "--confirm", fingerprint,
                         "--session-id", SID, "--lead-block", BID)
        self.assertFalse(self.state())
        self.bridge.send_prompt.assert_not_called()

    def test_create_register_and_stale_preview_cannot_create_twice(self):
        project = self.repository("尚未初始化")
        self.fg["cwd"] = str(project)
        args = ("new", "--agent", "codex", "--group", "新分组", "--target-ref", "main",
                "--expect", "none", "--register")
        result = self.command(*args, repo=project)
        self.assertEqual(result["target"]["block_id"], BID)
        self.assertTrue(result["registered"])
        self.assertEqual(self.bridge.create_tab.call_args.args[:4], (None, "新分组", project, "lead"))
        with self.assertRaisesRegex(RexError, "绑定已变化"):
            self.command(*args, repo=project)
        self.bridge.create_tab.assert_called_once()
        self.bridge.open_workspace.assert_not_called()

    def test_view_never_binds_and_open_requires_listener(self):
        self.command("view", "--session-id", SID)
        key = models.digest([str(self.repo), str(self.db.directory.parent), "refs/heads/main"])[:16]
        self.bridge.open_workspace.assert_called_once_with(SID, self.repo, "view", board_key=key)
        self.assertFalse(self.state())
        with self.assertRaises(RexError):
            self.command("open")
        self.bind()
        with patch.object(lead, "_ensure", side_effect=RexError("offline")), self.assertRaises(RexError):
            self.command("open")
        self.bridge.open_workspace.assert_called_once()
        self.tick()
        with watcher.exclusive(self.db.directory / "listener.lock"):
            self.command("open")
        self.bridge.open_workspace.assert_called_with(SID, self.repo)
        self.bridge.create_tab.assert_not_called()

    def test_project_lock_excludes_manual_listener_in_both_directions(self):
        with watcher.manual_listener(self.db.directory):
            with self.assertRaises(BlockingIOError):
                self.bind()
            with self.assertRaises(BlockingIOError):
                lead.listen(self.db, self.bridge)
        self.bind()
        with self.assertRaisesRegex(ValueError, "托管"):
            watcher.watch_lead(self.db, "session:another", "block:another", once=True, bridge=self.bridge)
        self.bridge.send_prompt.assert_not_called()

    def test_managed_coder_ready_keeps_latest_payload_and_ignores_old_round(self):
        self.bind()
        task = self.db.add("检查修复")
        self.db._move(task, "coding")
        for summary in ("旧摘要", "\x1b[31m修复\x1b[0m\r\n完成\x07"):
            self.db._event("T-001", "coder_ready", round=task["round"], head_sha="a" * 40, summary=summary)
        self.tick()
        prompt = self.bridge.send_prompt.call_args.args[2]
        for value in ("coder_ready", "检查修复", "flow/T-001", "a" * 12, "修复 完成", "独立代码审查"):
            self.assertIn(value, prompt)
        self.assertNotRegex(prompt, r"旧摘要|\x1b|\x07|\r|\n")
        self.record["updated_at"] = "stamp2"
        self.db._event("T-001", "coder_ready", round=task["round"], head_sha="b" * 40, summary="过期")
        self.db.conn.execute("UPDATE tasks SET round=round+1")
        self.tick()
        self.bridge.send_prompt.assert_called_once()

    def test_snapshot_only_current_work_then_restart_and_handoff(self):
        old = self.db.add("已结束")
        self.db.cancel(old["task_id"])
        self.db.add("仍在排队")
        before = self.db.config["gate_version"]
        self.bind()
        self.assertEqual(self.state()["pending"], ["T-002"])
        self.db.add("启动期间加入")
        self.tick()
        prompt = self.bridge.send_prompt.call_args.args[2]
        self.assertNotIn("已结束", prompt)
        self.assertIn("仍在排队", prompt)
        self.assertIn("启动期间加入", prompt)
        self.assertIn("REX_FLOW_ROLE=lead", prompt)
        self.assertEqual(before, config.load_config(self.repo)["gate_version"])
        self.tick()
        self.bridge.send_prompt.assert_called_once()
        self.block["block_id"] = "block:second"
        self.win["focused_block_id"] = "block:second"
        self.bind()
        self.tick()
        self.assertEqual(self.bridge.send_prompt.call_args.args[1], "block:second")
        self.assertIn("仍在排队", self.bridge.send_prompt.call_args.args[2])
        with patch.dict(os.environ, REX_FLOW_ROLE="lead", REX_BLOCK=BID):
            with self.assertRaisesRegex(PermissionError, "窗格"):
                cli.run(self.parser.parse_args(["--repo", str(self.repo), "update", "T-002", "--title", "旧对话"]))

    def test_no_delivery_while_busy_focused_unknown_or_process_changed(self):
        self.bind()
        self.db.add("待转交")
        for state in ["working", "blocked", "unknown"]:
            self.record["state"] = state
            self.tick()
        self.record["state"] = "idle"
        self.view["active_window_id"] = self.win["window_id"]
        self.tick()
        self.view["active_window_id"] = "window:other"
        self.record["owner"]["pid"] = 7
        self.tick()
        self.record["owner"]["pid"] = self.fg["pid"] = 100
        self.assertFalse(self.tick())
        self.assertEqual(self.state()["last_seq"], 0)
        self.assertEqual(lead.badge(self.db.directory), "离线")
        self.bridge.send_prompt.assert_not_called()

    def resume_record(self, agent="codex"):
        exe = self.exe.with_name(agent)
        exe.touch(mode=0o700)
        self.fg.update(name=agent, path=str(exe))
        self.record["owner"]["name"] = agent
        self.record["effective_app"] = "antigravity" if agent == "agy" else agent
        uuid = "12345678-1111-2222-3333-0123456789ab"
        args = {"agy": ["--conversation=" + uuid], "codex": ["resume", uuid],
                "claude": ["--resume", uuid]}[agent]
        resume = dict(owner=self.record["owner"], trusted=True, chosen=True, cwd=str(self.repo),
                      command=[agent, *args], env=["API_KEY=private-value"])
        self.bridge.whoami.return_value["instance_id"] = "before"
        self.bridge.block_resume.return_value = {"records": [resume]}
        return resume

    def test_restarted_agent_requires_same_trusted_thread_without_replay(self):
        resume = self.resume_record()
        self.db.add("已通知")
        info = self.bind()
        self.tick()
        self.assertEqual(self.bridge.send_prompt.call_count, 1)
        self.assertNotIn("private-value", json.dumps(self.state()))
        self.assertNotIn(resume["command"][-1], json.dumps(self.state()))
        self.fg["pid"] = self.record["owner"]["pid"] = 100
        self.bridge.whoami.return_value["instance_id"] = "after"
        self.record["updated_at"] = "stamp2"
        self.db.add("重启期间新增")
        for change in (dict(trusted=False), dict(chosen=False), dict(cwd="/"),
                       dict(owner=dict(pid=7, name="codex")), dict(owner=dict(pid=100, name="sh")),
                       dict(command=["codex", "resume", "12345678-1111-2222-3333-0123456789ac"]),
                       dict(command=["codex", "resume", "--last"]),
                       dict(command=resume["command"] + ["--fork-session"])):
            with self.subTest(change=change), patch.dict(resume, change):
                self.assertFalse(self.tick())
                self.assertEqual(self.state()["last_seq"], 1)
                self.assertEqual(self.state()["target"]["pid"], 42)
        with patch.object(self.bridge, "block_resume", side_effect=RexError("unavailable")):
            self.assertFalse(self.tick())
        with patch.dict(self.win, window_id="window:other"):
            self.assertFalse(self.tick())
        self.assertEqual(self.bridge.send_prompt.call_count, 1)
        self.assertTrue(self.tick())
        self.assertEqual(self.state()["target"]["pid"], 100)
        self.assertEqual(self.state()["generation"], info["generation"])
        self.assertEqual(self.state()["last_seq"], 2)
        self.assertNotIn("已通知", self.bridge.send_prompt.call_args.args[2])
        self.assertIn("重启期间新增", self.bridge.send_prompt.call_args.args[2])
        self.tick()
        self.assertEqual(self.bridge.send_prompt.call_count, 2)

    def test_late_antigravity_report_pins_but_does_not_reuse_idle_receipt(self):
        resume = self.resume_record("agy")
        with patch.object(self.bridge, "block_resume", return_value={"records": []}):
            self.bind()
            self.db.add("已通知")
            self.tick()
            self.bridge.send_prompt.assert_called_once()
            self.assertNotIn("conversation", self.state()["target"])
            self.bridge.whoami.return_value["instance_id"] = "changed"
            self.assertFalse(self.tick())  # PID reuse on a new server
            self.bridge.whoami.return_value["instance_id"] = "before"
        self.db.add("下一项")
        self.assertTrue(self.tick())
        self.assertIn("conversation", self.state()["target"])
        self.bridge.send_prompt.assert_called_once()
        self.record["updated_at"] = "stamp2"
        with patch.dict(resume, command=["agy", "--conversation=12345678-1111-2222-3333-0123456789ac"]):
            self.assertFalse(self.tick())  # same PID, switched chat
        self.fg["pid"] = self.record["owner"]["pid"] = 55
        self.tick()
        self.assertEqual(self.bridge.send_prompt.call_count, 2)

    def rotate_agy(self):
        self.resume_record("agy")
        self.bridge.block_resume.return_value = {"records": []}
        self.bind()
        exe = Path(self.fg["path"])
        old = exe.rename(exe.with_name("agy.1798527459106232000.old"))
        exe.touch(mode=0o700)
        self.fg.update(path=str(old), name=old.name)
        self.record["owner"]["name"] = old.name
        return old

    def test_live_agy_update_preserves_binding_and_delivers_created_and_coder_ready(self):
        self.rotate_agy()
        target = self.state()["target"]
        task = self.db.add("事件")
        self.bridge.send_prompt.side_effect = lambda *a, **kw: RexBridge.send_prompt(self.bridge, *a, **kw)
        self.assertTrue(self.tick())
        self.assertIn("created", self.bridge.send_prompt.call_args.args[2])
        self.db._move(task, "coding")
        self.db._event("T-001", "coder_ready", round=task["round"], head_sha="a"*40, summary="完成")
        self.assertTrue(self.tick())
        self.bridge.send_prompt.assert_called_once()  # same idle receipt
        self.record["updated_at"] = "stamp2"
        self.assertTrue(self.tick())
        self.assertIn("coder_ready", self.bridge.send_prompt.call_args.args[2])
        self.assertEqual([c.args[0] for c in self.bridge._run.call_args_list],
                         ["send", "send-key", "send", "send-key"])
        self.assertEqual(self.state()["target"], target)
        self.assertTrue(self.tick())
        self.assertEqual(self.bridge.send_prompt.call_count, 2)

    def test_rotated_agy_requires_existing_process_server_window_and_trusted_path(self):
        old = self.rotate_agy()
        self.db.add("保留")
        with self.assertRaises(RexError):
            self.inspect()  # never offer an .old binary as a new binding
        for obj, changes in [(self.fg, dict(pid=99)), (self.fg, dict(cwd=str(self.root))),
                             (self.bridge.whoami.return_value, dict(instance_id="other")),
                             (self.win, dict(window_id="window:other")), (self.view, dict(windows=[])),
                             (self.fg, dict(name="sh")), (self.fg, dict(path="/bin/sh"))]:
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertFalse(self.tick())
        old.chmod(0o777)
        self.assertFalse(self.tick())
        old.unlink()
        old.symlink_to(self.exe)
        self.assertFalse(self.tick())
        self.assertEqual(self.state()["last_seq"], 0)
        self.bridge.send_prompt.assert_not_called()

    def test_listener_retries_transient_rex_failure_without_losing_event(self):
        self.bind()
        self.db.add("必须送达一次")
        self.bridge._api.side_effect = RexError("Rex 查询超时")

        def advance(seconds):
            self.assertGreater(seconds, 0)
            status = self.command("status")
            self.assertTrue(status["listener_running"])
            if self.bridge._api.side_effect:
                self.assertEqual(status["status"], "offline")
                self.assertIn("超时", status["last_listener_error"]["reason"])
                self.assertEqual(self.state()["last_seq"], 0)
                self.bridge.send_prompt.assert_not_called()
                self.bridge._api.side_effect = None
            else:
                self.assertEqual(status["status"], "busy")
                self.stop.set()

        with patch.object(watcher, "_stop_signals", return_value=nullcontext(self.stop)), \
                patch.object(self.stop, "wait", side_effect=advance), \
                patch.object(lead, "_tick", partial(lead._tick, debounce=0)):
            self.assertEqual(self.command("listen")["reason"], "signal")
        self.assertFalse(self.command("status")["listener_running"])
        self.assertEqual(self.state()["last_seq"], 1)
        self.tick()
        self.bridge.send_prompt.assert_called_once()

    def test_new_pid_never_crosses_paste_guard_even_for_same_conversation(self):
        self.resume_record("claude")
        self.bind()
        self.db.add("不要重发")
        def change_pid(*args, guard, enter_guard, **kwargs):
            guard()
            self.fg["pid"] = self.record["owner"]["pid"] = 99
            enter_guard()
        self.bridge.send_prompt.side_effect = change_pid
        self.assertFalse(self.tick())
        self.assertEqual(lead.badge(self.db.directory), "待核对")
        self.assertFalse(self.tick())
        self.bridge.send_prompt.assert_called_once()

    def test_recovery_requires_own_arch_in_matching_workspace_and_one_listener(self):
        info = self.bind()
        arch = dict(block_id="block:arch", label="流程架构", host_id="local")
        panes = [arch, dict(block_id="block:add", label="任务录入"), dict(block_id="block:list", label="任务看板")]
        win = dict(window_id="window:board", layers=[dict(blocks=panes)])
        self.view["windows"].append(win)
        self.bridge.block_process.side_effect = lambda sid, bid: dict(foreground=(
            dict(self.fg, pid=os.getpid()) if bid == "block:arch" else self.fg))
        def recover():
            return lead.recover_listener(self.repo, self.db.directory, self.bridge)
        with patch.object(lead, "_ensure") as start:
            self.assertFalse(recover())
            with patch.dict(os.environ, REX_BLOCK="block:arch", REX_SERVER="unix:///rex"):
                with watcher.exclusive(self.db.directory / "listener.lock"):
                    self.assertFalse(recover())
                with patch.dict(arch, label="任务看板"):
                    self.assertFalse(recover())
                with patch.dict(os.environ, REX_FLOW_ROLE="lead"), self.assertRaises(PermissionError):
                    recover()
                start.assert_not_called()
                self.assertTrue(recover())
                start.assert_called_once()
                self.command("unbind", "--expect", info["generation"])
                self.assertFalse(recover())
                with self.assertRaisesRegex(RexError, "交接"):
                    self.command("listen", "--expect", info["generation"])
        self.bridge.send_prompt.assert_not_called()
        self.bridge.open_workspace.assert_not_called()

    def managed_send(self, *, atomic=False):
        self.bind()
        self.db.add("任务")
        if atomic:
            self.bridge.prompt_methods.return_value = {"format", "input"}
        self.bridge.send_prompt.side_effect = lambda *a, **kw: RexBridge.send_prompt(self.bridge, *a, **kw)

    def test_legacy_enter_allows_own_paste_activity_and_timestamp_change(self):
        self.managed_send()
        def write(command, *args, **kwargs):
            if command == "send":
                self.record.update(state="working", updated_at="stamp2")
        self.bridge._run.side_effect = write
        self.assertTrue(self.tick())
        self.assertEqual([c.args for c in self.bridge._run.call_args_list],
                         [("send", "-s", SID, "-b", BID), ("send-key", "-s", SID, "-b", BID, "enter")])
        self.assertNotIn("inflight", self.state())
        self.assertEqual(self.state()["last_seq"], 1)

    def test_legacy_disappearance_after_paste_records_reason_no_enter(self):
        self.managed_send()
        self.bridge._run.side_effect = lambda *a, **kw: self.view["windows"].clear()
        self.assertFalse(self.tick())
        flight = self.command("status")["inflight"]
        self.assertEqual(flight["stage"], "before_enter")
        self.assertIn("窗格", flight["reason"])
        self.assertEqual(self.state()["last_seq"], 0)
        self.assertFalse(self.tick())
        self.bridge._run.assert_called_once()

    def test_draft_and_preflight_failure_retry_without_shared_marker(self):
        self.managed_send(atomic=True)
        self.bridge.has_draft.return_value = True
        self.assertTrue(self.tick())
        self.assertIn("草稿", self.command("status")["last_delivery_error"]["reason"])
        self.bridge.has_draft.return_value = False
        self.bridge.block_exists.return_value = False
        self.assertTrue(self.tick())
        self.assertNotIn("inflight", self.state())
        self.assertFalse(list(self.db.directory.parent.glob("lead-*.json")))
        self.bridge._run.assert_not_called()
        self.bridge.block_exists.return_value = True
        self.bridge._run.return_value = '{"bytes_written":0}'
        self.assertTrue(self.tick())
        self.assertNotIn("inflight", self.state())
        self.assertEqual(self.state()["last_seq"], 0)
        self.db.add("新任务")
        self.bridge._run.return_value = '{"bytes_written":4096}'
        self.assertTrue(self.tick())
        self.assertEqual(self.state()["last_seq"], 2)
        self.assertEqual(self.bridge._run.call_count, 2)
        self.assertIn("新任务", self.bridge._run.call_args.kwargs["text"])

    def test_ambiguous_atomic_write_never_falls_back_or_retries(self):
        self.managed_send(atomic=True)
        self.bridge._run.side_effect = RexError("Rex input 超时")
        self.assertFalse(self.tick())
        self.assertFalse(self.tick())
        self.assertEqual(self.command("listen")["reason"], "uncertain")
        self.bridge._run.assert_called_once()
        state = self.command("status")
        self.assertEqual(state["status"], "uncertain")
        self.assertEqual(state["inflight"]["stage"], "input")
        self.assertIn("超时", state["inflight"]["reason"])
        self.assertEqual(self.state()["last_seq"], 0)

    def test_guard_between_paste_and_enter_and_explicit_recovery(self):
        self.bind()
        self.db.add("安全\x1b[31m提醒\x07")
        def send(sid, bid, body, submit, guard, enter_guard, atomic):
            self.assertNotIn("\x1b", body)
            self.assertNotIn("\x07", body)
            guard()
            self.view["active_window_id"] = self.win["window_id"]
            enter_guard()
        self.bridge.send_prompt.side_effect = send
        self.assertFalse(self.tick())
        state = self.state()
        self.assertEqual(state["last_seq"], 0)
        self.assertEqual(lead.badge(self.db.directory), "待核对")
        self.assertFalse(self.tick())
        self.bridge.send_prompt.assert_called_once()
        with self.assertRaisesRegex(RexError, "核对"):
            self.command("unbind", "--expect", state["generation"])
        self.command("resolve", "--expect", state["generation"], "--confirm", state["inflight"]["id"],
                     "--outcome", "received")
        self.tick()
        self.assertEqual(self.state()["last_seq"], 1)
        self.bridge.send_prompt.assert_called_once()

    def test_global_opt_in_pins_target_and_serializes_shared_input(self):
        info = self.bind("--share")
        other = self.repository("另一项目")
        config.init_project(other)
        db = self.enterContext(Database(other))
        db.add("其他项目数据")
        self.assertEqual(self.command("status", repo=other)["status"], "unbound")
        self.assertFalse(self.tick(db))
        args = ("use-global", "--target-ref", "main", "--expect", "none", "--confirm")
        with self.assertRaises(RexError):
            self.command(*args, "expired", repo=other)
        fingerprint = info["shared"]["fingerprint"]
        self.command(*args, fingerprint, repo=other)
        self.db.add("项目一")
        self.tick()
        self.tick(db)
        self.bridge.send_prompt.assert_called_once()
        self.assertNotIn("其他项目数据", self.bridge.send_prompt.call_args.args[2])
        self.record["updated_at"] = "stamp2"
        self.tick(db)
        self.assertIn(str(other), self.bridge.send_prompt.call_args.args[2])
        self.command("forget-global", "--confirm", fingerprint)
        self.assertIsNone(self.command("status")["shared"])
        self.assertEqual(self.command("status", repo=other)["target"]["fingerprint"], fingerprint)

    def test_unbind_and_heartbeat_expiry_no_prompt_or_kill(self):
        info = self.bind()
        self.tick()
        self.assertEqual(lead.badge(self.db.directory), "在线")
        with patch.object(lead.time, "time", return_value=time.time()+30):
            self.assertEqual(lead.badge(self.db.directory), "离线")
        self.command("unbind", "--expect", info["generation"])
        self.assertFalse(self.tick())
        self.assertEqual(lead.badge(self.db.directory), "未绑定")
        self.bridge.close_window.assert_not_called()
        self.bridge.send_prompt.assert_not_called()

    def test_existing_agent_without_role_cannot_approve_or_merge(self):
        self.bind()
        with patch.dict(os.environ, REX_BLOCK=BID):
            for command in ("approve-design", "accept-ui", "merge", "cancel"):
                with self.assertRaisesRegex(PermissionError, "人工操作"):
                    lead.check_origin(self.db.directory, "human", command)
            lead.check_origin(self.db.directory, "human", "dispatch")

    def test_interrupted_delivery_retries_only_on_explicit_decision(self):
        self.bind()
        self.db.add("待重试")
        self.bridge.send_prompt.return_value = {"submitted": False}
        self.assertFalse(self.tick())
        state = self.state()
        self.assertFalse(self.tick())
        self.command("resolve", "--expect", state["generation"], "--confirm", state["inflight"]["id"],
                     "--outcome", "retry")
        self.bridge.send_prompt.return_value = {"submitted": True}
        self.assertTrue(self.tick())
        self.assertEqual(self.bridge.send_prompt.call_count, 2)
        self.assertEqual(self.state()["last_seq"], 1)

    def test_process_listener_exits_on_unbind_without_sending_to_any_terminal(self):
        info = self.bind()
        fake = self.root / "tools" / "rex"
        # The child sees only this synthetic Rex. Reject all mutation APIs.
        values = {"whoami": self.bridge.whoami.return_value,
                  "session.view": self.view, "process": {"foreground": self.fg},
                  "program_status": {"records": [self.record]}}
        fake.write_text("#!/bin/sh\ncase \"$*\" in\n" + "".join(
            f"*{key}*) echo {shlex.quote(json.dumps(value, ensure_ascii=False))} ;;\n"
            for key, value in values.items()) + "*) exit 2 ;;\nesac\n")
        fake.chmod(0o700)
        from rex_flow.lead_target import check
        self.assertEqual(check(RexBridge(rex_bin=fake), self.state()["target"])[0], "online")
        child = subprocess.Popen([sys.executable, "-I", "-B", str(ROOT / "bin/rex-flow"),
                                  "--repo", str(self.repo), "lead", "listen"],
                                 env=dict(os.environ, REX_BIN=str(fake)), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 20
            while child.poll() is None and time.monotonic() < deadline:
                if lead.badge(self.db.directory) == "在线":
                    break
                time.sleep(0.1)
            if child.poll() is not None:
                self.fail(f"监听提前退出 {child.communicate()} {self.state()}")
            self.assertEqual(lead.badge(self.db.directory), "在线")
            self.assertTrue(lead._running(self.db.directory))
            self.command("unbind", "--expect", info["generation"])
            result, error = child.communicate(timeout=10)
            self.assertEqual((child.returncode, error), (0, ""))
            self.assertTrue(json.loads(result)["stopped"])
            self.assertEqual(json.loads(result)["reason"], "unbound")
            self.assertFalse(lead._running(self.db.directory))
        finally:
            if child.poll() is None:
                child.terminate()
            child.communicate(timeout=10)
