"""Exercise the opt-in module with the selected Rex binary on a private socket."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow.rex_bridge import find_rex_bin


class NativeBlockTest(unittest.TestCase):
    def test_optional_registration_and_preview_rendering(self):
        # Leave room for the socket name on Darwin and never inherit a live Rex endpoint.
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        repo, init = tmp / "demo project", tmp / "init.lua"
        socket = "unix://" + str(tmp / "rex.sock")
        env = dict(HOME=str(tmp), TMPDIR=str(tmp), PATH=os.environ["PATH"], REX_SERVER=socket,
                   REX_CONFIG=str(init), REX_FLOW_STATE_DIR=str(tmp / "state"))
        env["REX_BIN"] = find_rex_bin()
        binary = [env["REX_BIN"], "--autostart=false", "-S", socket]
        opts = dict(cwd=tmp, env=env, text=True)

        def run(*args):
            r = subprocess.run(args, **opts, capture_output=True, timeout=15)
            self.assertEqual(r.returncode, 0, (args, r.stderr))
            return r.stdout

        def rex(*args):
            return run(*binary, *args)

        init.write_text('if rex.plugin then rex.plugin{name="io.github.real-jacket.rexflow", '
                        'module="rex_flow_preview"} end\n')
        (tmp / "rex_flow_preview.lua").write_text(
            f'local root = {json.dumps(str(ROOT), ensure_ascii=False)}\n'
            'dofile(root .. "/lua/rex_flow_block.lua").setup{bin=root .. "/bin/rex-flow", '
            f'repo={json.dumps(str(repo))}}}\n')
        check = json.loads(rex("config", "check", "--json"))
        self.assertEqual(check["diagnostics"], [])
        if "plugins" not in check:  # Stable 1.0.1 must ignore the guarded declaration.
            self.assertEqual(check["actions"], [])
            return
        self.assertEqual([p["module"] for p in check["plugins"]], ["rex_flow_preview"])

        def flow(*args):
            return run(ROOT / "bin/rex-flow", "--repo", repo, *args)

        run("git", "init", "-q", "-b", "main", repo)
        run("git", "-C", repo, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
            "commit", "-qm", "Initial", "--allow-empty")
        flow("init")
        flow("add", "第一项", "--brief", "原任务详情")
        flow("add", "第二项")
        log = self.enterContext((tmp / "server.log").open("w"))
        server = subprocess.Popen([*binary, "server", "run", "--listen", socket, "--restore=false",
                                   "--no-fs", "--state-dir", tmp / "server", "--config", init],
                                  **opts, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 10
            while not (tmp / "rex.sock").is_socket():
                self.assertIsNone(server.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.05)
            session = rex("session", "new", "preview", "--shell=none", "--", "/bin/sleep", "60").strip()
            key = json.loads(flow("status", "--board-identity"))["key"]
            flavor = "io.github.real-jacket.rexflow.board_" + key
            while flavor not in rex("block", "types", "--json"):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.05)
            view = json.loads(flow("lead", "view", "--session-id", session))
            self.assertTrue(view["created"])
            block, = view["block_ids"]
            self.assertEqual(json.loads(rex("block", "inspect", block, "-s", session, "--json"))
                             ["block"]["flavor"], flavor)
            again = json.loads(flow("lead", "view", "--session-id", session))
            self.assertFalse(again["created"])
            self.assertEqual(again["window_id"], view["window_id"])
            target = ["-s", session, "-b", block]

            def expect(needle, *keys, absent=None):
                if keys:
                    rex("block", "send-key", *target, *keys)
                until = time.monotonic() + 8
                while True:
                    screen = rex("block", "capture", *target, "--trim")
                    if needle in screen and (absent is None or absent not in screen):
                        return screen
                    self.assertLess(time.monotonic(), until, screen)
                    time.sleep(.05)

            rex("block", "call", *target, "resize", '{"columns":48,"rows":44}')
            self.assertIn("› T-002", expect("第二项", absent="╭─ 详情"))
            expect("当前筛选没有任务", "Right")
            expect("› T-001", "Left", "j")
            expect("原任务详情", "Enter")
            flow("add", "插入到首行")
            self.assertIn("原任务详情", expect("#3"))  # Native timer, no manual refresh.
            rex("block", "call", *target, "resize", '{"columns":140,"rows":24}')
            screen = expect("╭─ 详情", "Esc", absent="Esc 返回列表")
            self.assertIn("› T-001", screen)
            self.assertIn("插入到首行", screen)
            self.assertIn("╭─ 详情", screen)
            self.assertRegex(screen, r"T-001.*第一项")
            rex("block", "call", *target, "resize", '{"columns":80,"rows":24}')
            expect("↑↓ 选择", absent="╭─ 详情")
            self.assertIn("原任务详情", expect("Esc 返回列表", "Enter"))
            repo.rename(tmp / "offline")
            self.assertNotIn("第一项", expect("读取失败", "r"))
            (tmp / "offline").rename(repo)
            self.assertIn("原任务详情", expect("第一项", "r"))
            # An update can move the active task out of a filter while details are open.
            db, = (tmp / "state").glob("*/state.db")
            conn = sqlite3.connect(db, isolation_level=None)
            self.addCleanup(conn.close)
            conn.execute("UPDATE tasks SET state='ready_to_merge' WHERE task_id='T-001'")
            expect("! 待确认", "Esc", "r", "Right", "Right")
            expect("原任务详情", "Enter")
            conn.execute("UPDATE tasks SET state='merged' WHERE task_id='T-001'")
            screen = expect("已移出当前筛选", "r")
            self.assertIn("✓ 已合入", screen)
            self.assertIn("原任务详情", screen)
            expect("当前筛选没有任务", "Esc")
            self.assertIn("› T-001", expect("✓ 已合入", "Right"))
        finally:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
