"""Offline native workspace requests. No real Rex session or Agent is launched."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import rex_bridge as rex

SID = "session:explicit"
VIEW = {"session_id": SID, "revision": 7, "windows": []}
CREATED = {"window_id": "window:new", "revision": 8,
           "block_ids": ["block:first", "block:arch", "block:tasks"]}


def reply(result, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(result), "")


def complete_tab(label, wid, first="任务录入"):
    return {"label": label, "window_id": wid,
            "layers": [{"blocks": [{"block_id": f"block:{i}", "label": title}
                                   for i, title in enumerate((first, "流程架构", "任务看板"))]}]}


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".workspace-")))
        self.repo = self.home / "甲" / "项目; $(false)"
        self.repo.mkdir(parents=True)
        self.state = self.home / "外部 状态"
        self.state.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "PATH": "/usr/bin:/bin", "HOME": str(self.home), "TMPDIR": str(self.home),
            "REX_FLOW_STATE_DIR": str(self.state), "OPENAI_API_KEY": "never-forward-this",
            "REX_FLOW_ADMIN_KEY": "never-forward-this",
        }, clear=True))
        self.runner = Mock()
        self.bridge = rex.RexBridge(self.runner, rex_bin="/fake rex", timeout=3)
        self.agy = self.home / ".local/bin/agy"
        self.agy.parent.mkdir(parents=True)
        self.agy.touch(mode=0o700)

    def api(self, index, method, sid=SID):
        args, kwargs = self.runner.call_args_list[index]
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["timeout"], 3)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        argv, = args
        self.assertEqual(argv[:-1], ["/fake rex", "--autostart=false", "api", "call",
                                     "-s", sid, "session." + method])
        self.assertNotIn("never-forward-this", argv[-1])
        return json.loads(argv[-1])

    def creation(self, mode="board3", repo=None, view=VIEW):
        self.runner.reset_mock()
        self.runner.side_effect = [reply(view), reply(CREATED)]
        result = self.bridge.open_workspace(view["session_id"], repo or self.repo, mode)
        self.assertTrue(result["created"])
        self.assertEqual(result["mode"], mode)
        self.assertEqual(result["block_ids"], CREATED["block_ids"])
        self.assertEqual(json.loads(json.dumps(result)), result)
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(self.api(0, "view", view["session_id"]), {})
        request = self.api(1, "new_window", view["session_id"])
        self.assertTrue(request["focus"])
        self.assertLessEqual(len(request["window_label"]), 128)
        self.assertLessEqual(len(request["idempotency_key"].encode()), 128)
        self.assertEqual(result["window_label"], request["window_label"])
        return request

    def split(self, node, direction, ratio=0.5):
        self.assertEqual(set(node), {"split"})
        split = node["split"]
        self.assertEqual(split["direction"], direction)
        self.assertEqual(split["ratio"], ratio)
        return split["before"], split["after"]

    def check_pane(self, node, kind):
        self.assertEqual(set(node), {"block"})
        block = node["block"]
        self.assertEqual(block["flavor"], "com.superlogical.terminal.shell")
        self.assertTrue(block["label"])
        options = block["options"]
        if sys.platform == "darwin":
            self.assertNotIn("shell", options)
        else:
            self.assertEqual(options["shell"], "none")
        self.assertEqual(options["cwd"], str(self.repo))
        self.assertNotIn("initial_input", options)
        env = {"REX_FLOW_STATE_DIR": str(self.state)}
        if kind == "lead":
            self.assertEqual(options["command"], [str(self.agy)])
            env["REX_FLOW_ROLE"] = "lead"
        else:
            self.assertEqual(options["command"], [str(ROOT / "bin/rex-flow"), "--repo",
                                                   str(self.repo), "board", "--panel", kind,
                                                   "--workspace-root", str(self.state)])
        self.assertEqual(options["env"], env)

    def test_keyboard_uses_only_invoking_rex_block_and_tolerates_refusal(self):
        self.bridge.board_keyboard(True)
        self.runner.assert_not_called()
        with patch.dict(os.environ, {"REX_BLOCK": "block:explicit", "REX_SERVER": "unix:///isolated"}):
            self.runner.side_effect = [reply({}), reply({}, 1)]
            self.bridge.board_keyboard(True)
            self.bridge.board_keyboard(False)
        self.assertEqual(self.runner.call_count, 2)
        for call, mode in zip(self.runner.call_args_list, ("show", "hide")):
            self.assertEqual(call.args[0], ["/fake rex", "--autostart=false", "do", "-s", "block:explicit",
                                            "-b", "block:explicit", str(ROOT / "lua/board_keyboard.lua"),
                                            "mode=" + mode])

    def test_board3_composer_and_arch_above_full_width_tasks(self):
        top, tasks = self.split(self.creation()["layout"], "vertical", 0.43)
        composer, arch = self.split(top, "horizontal", 0.40)
        self.check_pane(composer, "composer")
        self.check_pane(arch, "arch")
        self.check_pane(tasks, "tasks")

    def test_lead3_starts_only_interactive_agy_on_minimal_path(self):
        lead, right = self.split(self.creation("lead3")["layout"], "horizontal")
        arch, tasks = self.split(right, "vertical")
        self.check_pane(lead, "lead")
        self.check_pane(arch, "arch")
        self.check_pane(tasks, "tasks")

    def test_mac_launch_exposes_agent_and_board_process_to_rex(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(rex.sys, "platform", platform):
                lead, right = self.split(self.creation("lead3")["layout"], "horizontal")
                for node in (lead, *self.split(right, "vertical")):
                    options = node["block"]["options"]
                    if platform == "darwin":
                        self.assertNotIn("shell", options)
                    else:
                        self.assertEqual(options["shell"], "none")

    def test_focus_existing_by_exact_identity_even_if_local_agy_has_gone(self):
        request = self.creation("lead3")
        self.agy.unlink()
        windows = [{"label": "other", "window_id": "window:other"},
                   complete_tab(request["window_label"], "window:owned", "Lead 总控")]
        self.runner.reset_mock()
        self.runner.side_effect = [reply(dict(VIEW, windows=windows)), reply({"revision": 10})]
        result = self.bridge.open_workspace("session alias", self.repo, "lead3")
        self.assertFalse(result["created"])
        self.assertEqual(result["window_id"], "window:owned")
        self.assertEqual(result["revision"], 10)
        self.assertEqual(self.api(0, "view", "session alias"), {})
        self.assertEqual(self.api(1, "focus_window"), {"window_id": "window:owned"})
        self.assertEqual(self.runner.call_count, 2)

    def test_empty_or_partial_workspace_is_not_focused(self):
        label = self.creation()["window_label"]
        partial = complete_tab(label, "window:partial")
        partial["layers"][0]["blocks"].pop()
        self.creation(view=dict(VIEW, windows=[partial, {"label": label, "window_id": "window:empty"}]))

    def test_managed_lead3_only_focus_if_bound_pane_and_two_boards_are_intact(self):
        window = complete_tab("Lead · 示例", "window:lead", "Lead 总控")
        view = dict(VIEW, windows=[window])
        target = dict(session_id=SID, window_id="window:lead", block_id="block:0")
        self.runner.side_effect = [reply(view), reply({"revision": 8})]
        self.assertEqual(self.bridge.focus_lead(target)["window_id"], "window:lead")
        self.assertEqual(self.api(1, "focus_window"), {"window_id": "window:lead"})
        self.runner.reset_mock()
        window["layers"][0]["blocks"].pop()
        self.runner.side_effect = [reply(view)]
        with self.assertRaisesRegex(rex.RexError, "不完整"):
            self.bridge.focus_lead(target)
        self.runner.assert_called_once()

    def test_prompt_rechecks_identity_between_paste_and_enter(self):
        window = complete_tab("Lead", "window:lead", "Lead 总控")
        self.runner.side_effect = [reply(dict(VIEW, windows=[window])), reply({})]
        guard = Mock(side_effect=[None, rex.RexError("进程已变")])
        with self.assertRaisesRegex(rex.RexError, "进程已变"):
            self.bridge.send_prompt(SID, "block:0", "test", guard=guard)
        self.assertEqual(guard.call_count, 2)
        self.assertEqual([c.args[0][2] for c in self.runner.call_args_list], ["api", "send"])

    def test_read_only_tab_does_not_create_a_composer(self):
        self.runner.side_effect = [reply(VIEW), reply(dict(CREATED, block_ids=["block:tasks"]))]
        self.bridge.open_workspace(SID, self.repo, "view")
        self.check_pane(self.api(1, "new_window")["layout"], "tasks")

    def test_view_uses_only_matching_native_registration_and_never_retries_creation(self):
        key = "0123456789abcdef"
        name = "io.github.real-jacket.rexflow"
        flavor = name + ".board_" + key
        item = dict(flavor=flavor, ui=["terminal"])
        plugin = dict(plugin=name, name=name, flavors=[item])
        created = dict(CREATED, block_ids=["block:tasks"])
        for wrong in ({}, dict(plugin, plugin="other"), dict(plugin, flavors=[dict(item, ui=None)]),
                      dict(plugin, flavors=[dict(item, flavor=flavor + "a")])):
            self.runner.reset_mock()
            self.runner.side_effect = [reply({"creators": [wrong]}), reply(VIEW), reply(created)]
            self.bridge.open_workspace(SID, self.repo, "view", board_key=key)
            self.check_pane(self.api(2, "new_window")["layout"], "tasks")
        self.runner.reset_mock()
        self.runner.side_effect = [reply({"creators": [plugin]}), reply(VIEW), reply({}, 1)]
        with self.assertRaises(rex.RexError):
            self.bridge.open_workspace(SID, self.repo, "view", board_key=key)
        self.assertEqual(self.runner.call_count, 3)
        self.assertEqual(self.api(2, "new_window")["layout"]["block"],
                         dict(flavor=flavor, options={}, label="任务看板"))

    def test_new_group_is_atomic_and_pins_role(self):
        window = dict(CREATED, block_ids=["block:lead"])
        self.runner.return_value = reply({"session_id": SID, "initial_windows": [window]})
        result = self.bridge.create_tab(None, "研发", self.repo, "lead", "key", "agy")
        self.assertEqual(result["session_id"], SID)
        argv = self.runner.call_args.args[0]
        self.assertEqual(argv[2:-1], ["api", "call", "session.create"])
        body = json.loads(argv[-1])
        self.assertEqual(body["label"], "研发")
        self.assertEqual(body["idempotency_key"], "key")
        self.check_pane(body["initial_windows"][0]["layout"], "lead")
        self.runner.reset_mock()
        self.runner.return_value = reply(window)
        self.bridge.create_tab(SID, None, self.repo, "lead", "key", "agy")
        self.check_pane(self.api(0, "new_window")["layout"], "lead")

    def test_same_basename_other_repo_mode_state_and_revision(self):
        request = self.creation()
        alias = self.home / "alias"
        alias.symlink_to(self.repo)
        self.assertEqual(self.creation(repo=alias), request)
        other = self.home / "乙" / self.repo.name
        other.mkdir(parents=True)
        view = dict(VIEW, windows=[{"label": request["window_label"], "window_id": "window:old"}])
        variants = [self.creation(repo=other, view=view), self.creation("lead3", view=view)]
        with patch.dict(os.environ, REX_FLOW_STATE_DIR=str(self.home / "other-state")):
            variants.append(self.creation(view=view))
        for other_request in variants:
            self.assertNotEqual(other_request["window_label"], request["window_label"])
            self.assertNotEqual(other_request["idempotency_key"], request["idempotency_key"])
        for changed in (dict(VIEW, revision=12), dict(VIEW, session_id="session:other")):
            self.assertNotEqual(self.creation(view=changed)["idempotency_key"], request["idempotency_key"])

    def test_concurrent_observers_share_one_key_and_no_implicit_state_override(self):
        del os.environ["REX_FLOW_STATE_DIR"]
        barrier = Barrier(2)
        requests = []

        def run(argv, **kwargs):
            if argv[-2] == "session.view":
                barrier.wait(timeout=3)
                return reply(VIEW)
            self.assertEqual(argv[-2], "session.new_window")
            requests.append(json.loads(argv[-1]))
            return reply(CREATED)

        self.runner.side_effect = run
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.bridge.open_workspace(SID, self.repo), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["idempotency_key"], requests[1]["idempotency_key"])
        self.assertNotIn("REX_FLOW_STATE_DIR", json.dumps(requests))

    def test_invalid_inputs_never_contact_a_session(self):
        for sid in ("", "-s", " ", "bad\nname", None):
            with self.subTest(sid=sid), self.assertRaises(rex.RexError):
                self.bridge.open_workspace(sid, self.repo)
        for mode in ("", "board", "lead3 --shell=sh", None, []):
            with self.subTest(mode=mode), self.assertRaises(rex.RexError):
                self.bridge.open_workspace(SID, self.repo, mode)
        for repo in (None, ".", self.home / "missing", self.agy):
            with self.subTest(repo=repo), self.assertRaises(rex.RexError):
                self.bridge.open_workspace(SID, repo)
        self.runner.assert_not_called()

    def test_missing_agy_and_invalid_views_never_create_a_window(self):
        self.runner.return_value = reply(VIEW)
        with patch.object(rex.shutil, "which", return_value=None), self.assertRaisesRegex(rex.RexError, "agy"):
            self.bridge.open_workspace(SID, self.repo, "lead3")
        self.runner.assert_called_once()
        for view in ({}, dict(VIEW, session_id="session:wrong"), dict(VIEW, revision=False),
                     dict(VIEW, windows={}), dict(VIEW, windows=[None])):
            self.runner.reset_mock()
            self.runner.return_value = reply(view)
            with self.subTest(view=view), self.assertRaises(rex.RexError):
                self.bridge.open_workspace(SID, self.repo)
            self.runner.assert_called_once()

    def test_ambiguous_create_or_focus_failure_never_retries_or_creates_again(self):
        request = self.creation()
        existing = dict(VIEW, windows=[complete_tab(request["window_label"], "window:old")])
        for view, method in ((VIEW, "new_window"), (existing, "focus_window")):
            for failure in (subprocess.TimeoutExpired(["rex"], 3), reply({}, 2), reply({})):
                self.runner.reset_mock()
                self.runner.side_effect = [reply(view), failure]
                with self.subTest(method=method, failure=failure), self.assertRaises(rex.RexError):
                    self.bridge.open_workspace(SID, self.repo)
                self.assertEqual(self.runner.call_count, 2)
                self.api(1, method)
        for blocks in (["one"], ["one", "two", "one"], ["one", "two", None]):
            self.runner.reset_mock()
            self.runner.side_effect = [reply(VIEW), reply(dict(CREATED, block_ids=blocks))]
            with self.assertRaises(rex.RexError):
                self.bridge.open_workspace(SID, self.repo)
            self.assertEqual(self.runner.call_count, 2)
