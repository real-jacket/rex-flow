"""Offline Rex 1.0.1 tests. Never create a real tab or contact a session."""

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

from rex_flow import rex_bridge as rex


def reply(data, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(data), "")


def layer(identifier, *blocks, **attributes):
    return {"layer_id": identifier, "blocks": [{"block_id": b} for b in blocks], **attributes}


class RexBridgeTest(unittest.TestCase):
    def setUp(self):
        self.runner = Mock()
        self.rex = rex.RexBridge(self.runner, rex_bin="/Applications/Test Rex/rex")
        self.created = {"layer_id": "layer:new", "block_ids": ["block:new"], "revision": 7}

    def args(self, index=-1):
        args, kwargs = self.runner.call_args_list[index]
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertGreater(kwargs["timeout"], 0)
        command, = args
        self.assertIsInstance(command, list)
        self.assertEqual(command[:2], ["/Applications/Test Rex/rex", "--autostart=false"])
        return command[2:]

    def api(self, index, method):
        args = self.args(index)
        self.assertEqual(args[:-1], ["api", "call", "-s", "session:test", method])
        return json.loads(args[-1])

    def test_managed_input_pins_block_and_queues_paste_enter_together(self):
        sid, bid = "session:test", "block:lead"
        info = dict(session_id=sid, block=dict(block_id=bid), api=dict(methods={"input": {}, "format": {}}))
        view = dict(session_id=sid, windows=[dict(layers=[layer("layer:one", bid)])])
        text = "中文 '测试'"
        self.runner.side_effect = [reply(info), reply(view), reply(dict(bytes_written=len(text.encode())+1))]
        self.assertEqual(self.rex.prompt_methods(sid, bid), {"input", "format"})
        guard, enter = Mock(), Mock()
        result = self.rex.send_prompt(sid, bid, text, guard=guard, enter_guard=enter, atomic=True)
        self.assertTrue(result["submitted"])
        guard.assert_called_once()
        enter.assert_not_called()
        self.assertEqual(self.runner.call_count, 3)
        args, kwargs = self.runner.call_args
        self.assertEqual(args[0][2:], ["block", "call", "-s", sid, "-b", bid, "input", "-"])
        self.assertEqual(json.loads(kwargs["input"]), {"parts": [{"paste": text}, {"key": "enter"}]})

    def test_atomic_receipt_distinguishes_zero_from_unknown(self):
        sid, bid = "session:test", "block:lead"
        view = dict(session_id=sid, windows=[dict(layers=[layer("layer:one", bid)])])
        for value in (0, False, None, 2, "0"):
            self.runner.side_effect = [reply(view), reply(dict(bytes_written=value))]
            with self.assertRaises(rex.RexError) as exc:
                self.rex.send_prompt(sid, bid, "中文", atomic=True)
            self.assertEqual(isinstance(exc.exception, rex.PromptNotSent), type(value) is int and value == 0)

    def test_draft_inspection_uses_live_screen_and_last_prompt(self):
        for text, draft in (("> 上一条\n回复\n>\n────\n? for shortcuts", False),
                            ("› Ask Codex to do anything", False), ("› 待发送", True),
                            ("❯ draft", True), (">用户正在写\n────", True),
                            (">\n  第二行\n────", True)):
            self.runner.return_value = reply(dict(content=text))
            self.assertEqual(self.rex.has_draft("session:test", "block:one"), draft)
        args = self.args()
        self.assertEqual(args[:-1], ["block", "call", "-s", "session:test", "-b", "block:one", "format"])
        self.assertEqual(json.loads(args[-1])["area"]["from"]["tag"], "active")
        self.runner.return_value = reply(dict(id=42, content=">"))
        with self.assertRaises(rex.RexError):
            self.rex.has_draft("session:test", "block:one")

    def test_discovery_order_and_non_executable_override(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            root = Path(tmp)
            override, binary, app, server = (root / name for name in ("custom", "rex", "App", "Server"))
            for path in (override, binary, app, server):
                path.touch(mode=0o700)
            with (patch.dict(os.environ, REX_BIN=str(override), PATH=tmp, HOME=tmp),
                  patch.object(rex, "_APP", str(app)), patch.object(rex, "_SERVER", "~/Server")):
                for chosen in (override, binary, app, server):
                    self.assertEqual(rex.find_rex_bin(), str(chosen))
                    chosen.chmod(0o600)
                with self.assertRaises(FileNotFoundError):
                    rex.find_rex_bin()

    def test_module_import_and_default_version_are_lazy(self):
        with (patch.object(rex, "find_rex_bin", return_value="fake-rex"),
              patch.object(rex.subprocess, "run", return_value=reply({"rex_version": "1.0.1"})) as run):
            self.assertEqual(rex.version(), "1.0.1")
            self.assertEqual(run.call_args.args[0], ["fake-rex", "--autostart=false", "version", "--json"])

    def test_injected_runner_uses_discovery_and_supports_offline_hosts(self):
        self.runner.return_value = reply({"rex_version": "1.0.1"})
        bridge = rex.RexBridge(self.runner)
        with patch.object(rex, "find_rex_bin", side_effect=["/custom/rex", FileNotFoundError()]):
            for expected in ("/custom/rex", "rex"):
                self.assertEqual(bridge.version(), "1.0.1")
                self.assertEqual(self.runner.call_args.args[0][0], expected)

    def test_reads_use_explicit_ids_and_return_json(self):
        self.runner.return_value = reply({"revision": 1})
        self.assertEqual(self.rex.whoami(), {"revision": 1})
        self.assertEqual(self.args(), ["whoami", "--json"])
        self.rex.session_inspect("session:test")
        self.assertEqual(self.args(), ["session", "inspect", "session:test", "--json"])
        for method, name in ((self.rex.block_process, "process"), (self.rex.block_status, "program_status")):
            self.assertEqual(method("session:test", "block:1"), {"revision": 1})
            self.assertEqual(self.args(), ["block", "call", "-s", "session:test", "-b", "block:1", name])

    def test_label_and_close_never_use_focused_targets(self):
        self.runner.return_value = reply({"revision": 42})
        label = '--autostart=true "中文"'
        self.rex.set_block_label("session:test", "block:1", label)
        self.assertEqual(self.api(0, "session.set_block_label"), {"block_id": "block:1", "label": label})
        self.rex.close_block("session:test", "block:1")
        self.assertEqual(self.api(1, "block.close"), {"block_id": "block:1"})
        self.rex.close_window("session:test", "window:2")
        self.assertEqual(self.api(2, "session.close_window"), {"window_id": "window:2"})
        for target in (None, "", " ", "--autostart=true"):
            with self.assertRaises(rex.RexError):
                self.rex.close_window("session:test", target)
            with self.assertRaises(rex.RexError):
                self.rex.close_block(target, "block:1")
        self.assertEqual(self.runner.call_count, 3)

    def test_tab_name_focus_and_direct_argv(self):
        self.runner.return_value = reply({"window_id": "w", "block_ids": ["b"]})
        argv = ["/path with spaces/worker", "--autostart=true", "a; $(false)", "line\nbreak"]
        result = self.rex.new_window("session:test", "↪ T-001 示例", ROOT, argv)
        self.assertEqual(result["block_ids"], ["b"])
        self.assertEqual(self.args(), ["window", "new", "-s", "session:test", "-c", str(ROOT),
                                       "--shell=none", "--focus=false", "--json", "↪ T-001 示例",
                                       "--", *argv])
        self.rex.new_window("session:test", "Task", ROOT, argv, focus=True)
        self.assertIn("--focus=true", self.args())

    def test_invalid_launch_never_starts_a_shell_or_falls_back_to_home(self):
        for cwd, argv in ((ROOT, []), (ROOT, "worker"), (ROOT, [""]), (ROOT, ["bad\0arg"]),
                          (ROOT / "missing-cwd", ["worker"]), ("relative", ["worker"])):
            with self.subTest(cwd=cwd, argv=argv), self.assertRaises(rex.RexError):
                self.rex.new_window("s", "task", cwd, argv)
        for bounds in (None, {}, [0, 0], [0, 0, True, 1], [0.5, 0, 0.6, 1], [0, 0, 0, 1]):
            with self.subTest(bounds=bounds), self.assertRaises(rex.RexError):
                self.rex.new_layer("s", "w", bounds, "task", ROOT, ["worker"])
        self.runner.assert_not_called()

    def create_layer(self, *responses, minimize=True):
        self.runner.reset_mock()
        self.runner.side_effect = [reply(self.created), *responses]
        result = self.rex.new_layer("session:test", "w", [0, 0, 1, 1], "任务", ROOT,
                                    ["worker", "name; $var"], minimize=minimize)
        self.assertEqual(result, self.created)

    def test_layer_layout_does_not_use_the_login_shell(self):
        self.create_layer(minimize=False)
        self.assertEqual(self.runner.call_count, 1)
        request = self.api(0, "session.new_layer")
        self.assertEqual(request["window_id"], "w")
        self.assertEqual(request["bounds"], [0, 0, 1, 1])
        self.assertFalse(request["focus"])
        self.assertEqual(request["layout"]["block"], {
            "flavor": "com.superlogical.terminal.shell", "label": "任务",
            "options": {"command": ["worker", "name; $var"], "shell": "none", "cwd": str(ROOT)},
        })

    def test_does_not_minimize_last_visible_pane(self):
        new = layer("layer:new", "block:new")
        for layers in ([new], [new, layer("empty")], [new, layer("hidden", "b", state="minimized")],
                       [layer("stale", "b")], None):
            with self.subTest(layers=layers):
                view = {"windows": [{"window_id": "other", "layers": [layer("other", "b")]},
                                    {"window_id": "w", "layers": layers}]}
                self.create_layer(reply(view))
                self.assertEqual(self.runner.call_count, 2)
                self.assertEqual(self.api(1, "session.view"), {})

    def test_minimize_is_best_effort_after_exactly_one_creation(self):
        layers = [layer("old", "other"), layer("layer:new", "block:new")]
        view = {"windows": [{"window_id": "w", "layers": layers}]}
        for code in (0, 1):  # The other pane may have closed after session.view.
            self.create_layer(reply(view), reply({}, code))
            self.assertEqual(self.runner.call_count, 3)
            self.assertEqual(self.api(2, "session.set_layer_state"),
                             {"layer_id": "layer:new", "state": "minimized"})
        self.create_layer(subprocess.TimeoutExpired(["rex"], 15))
        self.assertEqual(self.runner.call_count, 2)

    def test_malformed_results_and_cli_failures_are_not_retried(self):
        for failure in (reply({}, 3), reply([]), reply({"window_id": "w"}), reply({"block_ids": ["b"]}),
                        subprocess.CompletedProcess([], 0, "not JSON", ""),
                        subprocess.TimeoutExpired(["rex"], 15), OSError("offline")):
            self.runner.reset_mock()
            self.runner.side_effect = [failure]
            with self.assertRaises(rex.RexError):
                self.rex.new_window("s", "tab", ROOT, ["task"])
            self.runner.assert_called_once()


if __name__ == "__main__":
    unittest.main()
