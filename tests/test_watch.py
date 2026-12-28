"""Execute the actual watcher with isolated Rex Lua callbacks, no live Rex session."""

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

from rex_flow import config, git_ops, rex_bridge
from rex_flow.db import Database


# Rex 1.0.1 config check supplies real Lua, JSON and exec.start. Only replace the
# event stream, timers and block reads. Tests advance time without sleeping.
STUB = r"""
local events, timers, messages, commands, workers = {}, {}, {}, {}, {}
local snapshot = {}
local start = rex.exec.start
rex.session_id = "session:test"
rex.args = {session=rex.session_id, repo=repo, state_dir=state}
rex.on = function(name, fn) events[name] = fn end
rex.after = function(delay, fn)
    local t = {delay=delay, fire=fn, cancel=function(self) self.cancelled = true end}
    table.insert(timers, t)
    return t
end
rex.every = function(_, fn) heartbeat = fn end
rex.stop = function(code) error("unexpected stop " .. code) end
rex.block.call = function(creator, method, ids)
    assert(creator == "com.superlogical.terminal" and method == "program_status")
    assert(ids.session_id == "session:test" and ids.block_id == "worker")
    if not snapshot then error("offline") end
    return {records=snapshot}
end
print = function(line) table.insert(messages, rex.json.decode(line)) end
rex.exec.start = function(argv, options)
    assert(options.stdin and not options.detach and options.clear_env)
    assert(options.env.REX_FLOW_STATE_DIR == state)
    if real then
        local child = assert(start(argv, options))
        table.insert(workers, child)
        return child
    end
    return {write=function(_, line)
        table.insert(commands, rex.json.decode(line))
        return true
    end}
end
local ctx = {session_id=rex.session_id, block_id="worker"}
local function change(id, state, attrs, context)
    local record = attrs or {}
    record.state = state
    events["terminal.program_status_changed"](context or ctx, {id=id, record=record})
end
local function count(rows, kind)
    local total = 0
    for _, row in ipairs(rows) do if row.kind == kind then total = total + 1 end end
    return total
end
"""


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.rex = rex_bridge.find_rex_bin()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".watch-")))
        self.repo = self.tmp / "repo"
        self.state = self.tmp / "state"
        self.env = {
            "HOME": str(self.tmp), "TMPDIR": str(self.tmp), "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1", "REX_CONFIG": str(self.tmp / "init.lua"),
            "REX_FLOW_STATE_DIR": str(self.state), "REX_BLOCK": "watcher",
        }

    def check(self, body, *, real=False):
        values = {"script": ROOT / "lua/watch.lua", "repo": self.repo, "state": self.state}
        args = "".join(f"local {k} = {json.dumps(str(v), ensure_ascii=False)}\n" for k, v in values.items())
        script = args + f"local real = {str(real).lower()}\n" + STUB + "\ndofile(script)\n" + body
        Path(self.env["REX_CONFIG"]).write_text(script)
        result = subprocess.run([self.rex, "--autostart=false", "config", "check", "--json"],
                                cwd=self.tmp, env=self.env, text=True, capture_output=True, timeout=20)
        report = json.loads(result.stdout)
        self.assertEqual(report["path"], self.env["REX_CONFIG"])
        self.assertEqual(report["diagnostics"], [], result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_explicit_session_filters_board_self_and_other_sessions(self):
        self.check("""
            change("", "blocked", {}, {session_id="other", block_id="worker"})
            change("", "blocked", {}, {session_id=rex.session_id, block_id="watcher"})
            change("", "blocked", {app="rex-flow-board"})
            change("nested", "blocked", {effective_app="rex-flow-watch"})
            change("flow/project/T-001", "blocked")
            assert(#timers == 0 and #commands == 0)
            rex.args.session = "mismatch"
            assert(not pcall(dofile, script))
        """)

    def test_five_second_debounce_rechecks_exact_record_and_ignores_late_timer(self):
        self.check("""
            change("ask", "blocked")
            change("ask", "blocked")
            assert(#timers == 1 and timers[1].delay == 5)
            change("ask", "working")
            assert(timers[1].cancelled)
            change("ask", "blocked")
            snapshot = {{id="ask", state="blocked"}}
            timers[1].fire()
            assert(count(commands, "blocked") == 0)
            snapshot = {{id="different", state="blocked"}, {id="ask", state="working"}}
            timers[2].fire()
            assert(count(commands, "blocked") == 0)
            change("ask", "blocked", {owner={pid=1, name="old"}})
            snapshot = {{id="ask", state="blocked", owner={pid=2, name="new"}}}
            timers[3].fire()
            assert(count(commands, "blocked") == 0)
            change("", "blocked")
            snapshot = {{state="blocked"}}
            timers[4].fire()
            change("", "blocked")
            assert(#timers == 4 and count(commands, "blocked") == 1 and #messages == 0)
        """)

    def test_osc_removal_exit_and_close_cancel_only_matching_timers(self):
        self.check("""
            change("a", "blocked")
            change("b", "blocked")
            events["terminal.program_status_removed"](ctx, {ids={"a"}})
            assert(timers[1].cancelled and not timers[2].cancelled)
            events.block_closed({session_id=rex.session_id}, {block_id="lead"})
            assert(not timers[2].cancelled)
            events["terminal.child_exited"](ctx, {exit_code=7})
            assert(timers[2].cancelled and commands[#commands].exit_code == 7)
            change("", "blocked")
            events.block_closed({session_id=rex.session_id}, {block_id="worker"})
            assert(timers[3].cancelled and #messages == 0)
        """)

    def test_callback_error_isolation_and_status_retry(self):
        self.check("""
            events["terminal.program_status_changed"](ctx, {})
            assert(count(messages, "watch_error") == 1)
            change("", "blocked")
            snapshot = nil
            timers[1].fire()
            timers[2].fire()
            assert(timers[2].delay == 5 and timers[3].delay == 10)
            snapshot = {{state="blocked"}}
            timers[3].fire()
            assert(count(messages, "watch_error") == 3)
            assert(count(commands, "snapshot") == 1 and count(commands, "blocked") == 1)
        """)

    def test_real_session_lock_and_read_only_attempt_lookup(self):
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.repo.mkdir()
        git_ops.git(self.repo, "init", "-q", "-b", "main")
        git_ops.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "base", "--allow-empty")
        base = git_ops.git(self.repo, "rev-parse", "HEAD")
        config.init_project(self.repo)
        db = self.enterContext(Database(self.repo))
        tid = db.add("监听隔离测试")["task_id"]
        ref = "flow/" + tid
        wt = git_ops.create_worktree(self.repo, db.directory / "worktrees" / tid, ref, base)
        attempt = db.start_attempt(tid, "coder", base, worktree=wt, task_ref=ref)
        with db.transaction():
            db._event(tid, "window_created", session_id="session:test", block_ids=["worker"],
                      attempt_id=attempt["attempt_id"])
        before = db.wait_events()
        self.check("""
            local first = workers[1]
            for i=1,50 do
                if count(messages, "watch_ready") == 1 then break end
                first:wait(0.1)
            end
            assert(count(messages, "watch_ready") == 1, "reader did not start")
            change("ask", "blocked")
            snapshot = {{id="ask", state="blocked"}}
            timers[1].fire()
            events.block_closed({session_id=rex.session_id}, {block_id="lead"})
            dofile(script)
            assert(workers[2]:wait(5).ok)
            assert(count(messages, "already_watching") == 1)
            first:close_stdin()
            assert(first:wait(5).ok)
            assert(count(messages, "blocked") == 1 and count(messages, "block_closed") == 0)
            dofile(script)
            workers[3]:close_stdin()
            assert(workers[3]:wait(5).ok and count(messages, "watch_ready") == 2)
        """, real=True)
        self.assertEqual(db.wait_events(), before)
        self.assertEqual(db.task(tid)["state"], "coding")

        # A quick failure can leave a Rex pane behind after this attempt ended.
        db.stop_attempt(tid, attempt["attempt_id"])
        self.check("""
            change("ask", "blocked")
            snapshot = {{id="ask", state="blocked"}}
            timers[1].fire()
            workers[1]:close_stdin()
            assert(workers[1]:wait(5).ok)
            assert(count(messages, "watch_ready") == 1 and count(messages, "blocked") == 0)
        """, real=True)
        self.assertEqual(db.task(tid)["state"], "stalled")


if __name__ == "__main__":
    unittest.main()
