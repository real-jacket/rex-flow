"""Restart only a private Rex server. Never stop or send to the user's sessions."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow.rex_bridge import find_rex_bin


class RestoreTests(unittest.TestCase):
    def test_private_server_restores_each_panel_with_its_state_root(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        repo, state = tmp / "项目 with spaces", tmp / "outside state"
        socket, init = "unix://" + str(tmp / "rex.sock"), tmp / "init.lua"
        rex_bin = find_rex_bin()
        env = dict(HOME=str(tmp), ZDOTDIR=str(tmp), PATH=os.environ["PATH"], TMPDIR=str(tmp),
                   REX_SERVER=socket, REX_CONFIG=str(init), REX_BIN=rex_bin)
        init.write_text(f'local root={json.dumps(str(ROOT), ensure_ascii=False)}\n'
                        'dofile(root .. "/lua/rex_flow_plugin.lua").setup{bin=root .. "/bin/rex-flow"}\n')
        binary = [rex_bin, "--autostart=false", "-S", socket]

        def run(*args, extra=None):
            result = subprocess.run(args, cwd=tmp, env=env | (extra or {}), text=True,
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            return result.stdout

        def rex(*args):
            return run(*binary, *args)

        def flow(*args):
            return json.loads(run(ROOT / "bin/rex-flow", "--repo", repo, *args,
                                  extra={"REX_FLOW_STATE_DIR": str(state)}))

        check = json.loads(rex("config", "check", "--json"))
        self.assertEqual(check["diagnostics"], [])
        if "plugins" not in check:
            self.skipTest("requires the preview server's script detection")
        rule, = [r["rule"] for r in check["resume_rules"] if r["name"] == "rexflow-board"]
        self.assertTrue(rule["detect"])
        self.assertEqual(rule["command"][0], str(ROOT / "bin/rex-flow"))
        self.assertNotIn("flags", rule)
        self.assertNotIn("env", rule)
        run("git", "init", "-qb", "main", repo)
        run("git", "-C", repo, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
            "commit", "-qm", "Initial", "--allow-empty")
        flow("init")
        flow("add", "隔离恢复测试")
        log = self.enterContext((tmp / "server.log").open("w"))
        previous = set()
        for cycle in range(2):
            server = subprocess.Popen([*binary, "server", "run", "--listen", socket, "--no-fs",
                                       "--state-dir", tmp / "server", "--config", init],
                                      cwd=tmp, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 20
                while not (tmp / "rex.sock").is_socket():
                    self.assertIsNone(server.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.05)
                if not cycle:
                    sid = rex("session", "new", "restore", "--shell=none", "--", "/bin/sleep", "90").strip()
                    tab = flow("workspace", "--session-id", sid)
                else:
                    same = flow("workspace", "--session-id", sid)
                    self.assertFalse(same["created"])
                    self.assertEqual(same["window_id"], tab["window_id"])
                current = set()
                for bid, name, label in zip(tab["block_ids"], ("composer", "arch", "tasks"),
                                            ("新建任务", "流程架构", "隔离恢复测试"), strict=True):
                    target = ["-s", sid, "-b", bid]
                    while True:
                        records = json.loads(rex("block", "call", *target, "program_resume_records"))["records"]
                        if records and label in rex("block", "capture", *target, "--trim"):
                            break
                        self.assertLess(time.monotonic(), deadline, (cycle, name))
                        time.sleep(.15)
                    record, = [r for r in records if r.get("chosen")]
                    self.assertTrue(record["trusted"])
                    self.assertEqual(record["rule"], "rexflow-board")
                    self.assertEqual(record["command"][1:], ["--repo", str(repo), "board", "--panel",
                                                             name, "--workspace-root", str(state)])
                    current.add(record["owner"]["pid"])
                self.assertEqual(len(current), 3)
                self.assertFalse(previous & current)
                previous = current
                self.assertFalse(list(state.glob("*/lead.json")))
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
