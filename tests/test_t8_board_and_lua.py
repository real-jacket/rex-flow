"""T8: Rex 1.0.1 config VM, simulated clients and a real isolated CLI/Git/SQLite project."""

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, git_ops, rex_bridge
from rex_flow.db import Database
from rex_flow.git_ops import git

BIN = ROOT / "bin/rex-flow"
PLUGIN = ROOT / "lua/rex_flow_plugin.lua"
WATCH = ROOT / "lua/watch.lua"
ACTIONS = {"rexflow_add", "rexflow_status", "rexflow_confirm_merge", "rexflow_board", "rexflow_web", "rexflow_workspace", "rexflow_lead"}

# Keep native Lua, JSON and exec. Intercept only UI, registration, and detached
# launch. A test can drop a real CLI reply after SQLite has committed.
CLIENT = r"""
local actions, calls, starts = {}, {}, {}
local exec, lost, preview = rex.exec, false, nil
local replay, identity = nil, nil
local lead = {repo=repo, branch="main", registered=true, status="online", layout="lead3",
              target={session_id="session:explicit",block_id="block:lead"}, generation="first",pending=0}
local lead_calls = {}
local function result(value) return {ok=true,stdout=rex.json.encode(value)} end
local clock = 1000
os.time = function() return clock end
rex.action = function(def)
    assert(not actions[def.name])
    actions[def.name] = def.run
end
rex.exec = setmetatable({
    start=function(argv, opts)
        assert(opts.detach and opts.cwd == repo)
        if argv[4] == "lead" then
            assert(argv[5] == "listen")
            starts[#starts+1] = argv
            return {pid=1234}
        end
        assert(argv[4] == "_run-merge")
        assert(argv[5] == "--op-id" and argv[6] == preview.op_id)
        starts[#starts+1] = argv
        return {pid=1234}
    end,
}, {__call=function(_, argv, opts)
    if argv[4] == "lead" then
        assert(opts.cwd == "/" and opts.timeout > 0 and opts.timeout <= 8)
        lead_calls[#lead_calls+1] = argv
        if argv[5] == "context" then return result({repo=repo}) end
        if argv[5] == "inspect" then return result({repo=repo,agent="codex",session_id=argv[7],
                                                  block_id=argv[9],fingerprint="verified"}) end
        if argv[5] == "status" then return result(lead) end
        if argv[5] == "open" then
            assert(argv[3] == repo and argv[8] == "--expect" and argv[9] == lead.generation)
            calls[#calls+1] = argv
            if lost == "timeout" then return {ok=false,timed_out=true,stderr=""} end
            return result({session_id=lead.target.session_id,window_id="window:board",mode=argv[7]})
        end
        if argv[5] == "view" then return result({session_id=argv[7],mode="view"}) end
        assert(argv[5] == "--expect" and argv[6] == lead.generation and argv[7] == "--target-ref")
        lead.target = {session_id="session:selected",block_id="block:chosen"}
        lead.status, lead.generation = "offline", "second"
        return result(lead)
    end
    assert(opts.cwd == repo and opts.timeout > 0 and opts.timeout <= 3)
    assert(argv[1] == bin and argv[2] == "--repo" and argv[3] == repo)
    if argv[4] == "status" and argv[5] == "--board-identity" then
        -- Cache this read in the harness only, to fit the config VM startup budget.
        identity = identity or assert(exec(argv, opts))
        return identity
    end
    calls[#calls+1] = argv
    if argv[4] == "workspace" then
        -- Never send a workspace request to a real session.
        if lost == "timeout" then return {ok=false, timed_out=true, stderr=""} end
        return {ok=true, stdout=rex.json.encode({mode=argv[8]})}
    end
    -- Exercise the first real preview, then replay only identical reads across
    -- cancellation cases within the config loader's short startup budget.
    local cacheable = replay and (argv[4] == "status" or argv[4] == "request-merge")
    local key = table.concat(argv, "|")
    local r = (cacheable and replay[key]) or assert(exec(argv, opts))
    if cacheable then replay[key] = r end
    assert(r.ok, r.stderr)
    if argv[4] == "request-merge" then
        assert(argv[6] == "--preview")
        preview = assert(rex.json.decode(r.stdout))
    elseif argv[4] == "merge" then
        assert(argv[5] == preview.task_id and argv[7] == preview.op_id)
        assert(argv[9] == preview.candidate_key and argv[10] == "--enqueue")
        if lost == "disconnect" then error("client disconnected") end
        if lost == "timeout" then return {ok=false, timed_out=true, stderr=""} end
    end
    return r
end})
local function run(name, args)
    return actions["rexflow_" .. name]({session_id="session:explicit"}, args)
end
local function choose(opts)
    assert(opts.title:find("项目 with spaces → main", 1, true))
    assert(opts.timeout > 0 and opts.timeout < 30)
    if opts.items[1].id ~= "cancel" then
        assert(#opts.items == 1 and opts.items[1].id == "T-002")
        assert(opts.items[1].detail == "ready_to_merge")
        return opts.items[1].id
    end
    local s = rex.json.encode(opts.items)
    for _, v in ipairs({preview.base_sha, preview.head_sha, preview.candidate_key,
                        preview.evidence_digest, preview.op_id, "medium", "边界", "确认合入固定提交"}) do
        assert(s:find(v, 1, true), v)
    end
    return opts.items[#opts.items].id
end
"""


class IsolatedRex(unittest.TestCase):
    def setUp(self):
        self.rex = rex_bridge.find_rex_bin()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".t8-")))
        self.repo = self.root / "项目 with spaces"
        self.repo.mkdir()
        self.init = self.root / "init.lua"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": os.environ["PATH"], "TMPDIR": str(self.root),
            "PYTHONDONTWRITEBYTECODE": "1", "REX_FLOW_STATE_DIR": str(self.root / "state"),
            "REX_CONFIG": str(self.init), "REX_FLOW_ROLE": "human",
        }, clear=True))

    def check(self, source):
        self.init.write_text(source, encoding="utf-8")
        result = subprocess.run([self.rex, "--autostart=false", "config", "check", "--json"],
                                cwd=self.root, capture_output=True, text=True, timeout=30)
        report = json.loads(result.stdout)
        self.assertEqual(report["path"], str(self.init))
        self.assertTrue(report["exists"])
        self.assertEqual(report["diagnostics"], [], result.stderr)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return report

    def client(self, body):
        values = dict(repo=self.repo, bin=BIN, plugin=PLUGIN, watch=WATCH)
        prefix = "".join(f"local {k} = {json.dumps(str(v), ensure_ascii=False)}\n"
                         for k, v in values.items())
        self.check(prefix + CLIENT + "\ndofile(plugin).setup{bin=bin, repo=repo}\n" + body)


class BoardKeyboardTests(IsolatedRex):
    def test_keyboard_only_targets_focused_connected_ios_owner(self):
        script = json.dumps(str(ROOT / "lua/board_keyboard.lua"), ensure_ascii=False)
        self.check("local script = " + script + "\n" + """
            local bid, sid, owner = "block:local", "session:local", "client:phone"
            local block = {block_id=bid, owner=owner}
            local win = {window_id="w", focused_block_id=bid, layers={{blocks={block}}}}
            local view = {session_id=sid, active_window_id="w", windows={win}}
            local app = {client_id=owner, connection_state="connected", session_ids={sid},
                         info={kind="app", platform="ios"}}
            local actions = {{kind="client",name="client.keyboard.show"}, {kind="client",name="client.keyboard.hide"}}
            local calls, switched, denied = {}, false, false
            local getenv = os.getenv
            os.getenv = function(name) if name == "REX_BLOCK" then return bid end return getenv(name) end
            rex.block_id, rex.session_id, rex.args = bid, sid, {mode="show"}
            rex.session.view = function() return view end
            rex.call = function(method, args)
                assert(args.client_id == owner)
                if method == "client.inspect" then
                    if switched then block.owner = "client:other" end
                    return {client=app, actions=actions}
                end
                assert(method == "client.perform" and args.block_id == bid and args.session_id == sid)
                assert(args.timeout_ms <= 500)
                table.insert(calls, args.action)
                if denied then return nil, "refused" end
                return {performed_by=owner}
            end
            assert(dofile(script))
            rex.args.mode="hide"
            assert(dofile(script))
            denied=true
            assert(not dofile(script))
            assert(#calls == 3 and calls[1] == "client.keyboard.show" and calls[2] == "client.keyboard.hide")
            rex.args.mode="toggle"; dofile(script); rex.args.mode="show"
            rex.block_id="block:other"; dofile(script); rex.block_id=bid
            view.session_id="other"; dofile(script); view.session_id=sid
            view.active_window_id="other"; dofile(script); view.active_window_id="w"
            win.focused_block_id="other"; dofile(script); win.focused_block_id=bid
            block.owner=nil; dofile(script); block.owner=owner
            app.info.platform="macos"; dofile(script); app.info.platform="ios"
            app.connection_state="lost"; dofile(script); app.connection_state="connected"
            app.session_ids={"other"}; dofile(script); app.session_ids={sid}
            app.client_id="other"; dofile(script); app.client_id=owner
            switched=true; dofile(script); switched=false; block.owner=owner
            actions={}; dofile(script)
            assert(#calls == 3)
        """)


class NativeActionsTest(IsolatedRex):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-qb", "main")
        config.init_project(self.repo)
        with Database(self.repo):
            pass

    def test_real_rex_loads_native_actions_without_diagnostics(self):
        quote = lambda p: json.dumps(str(p), ensure_ascii=False)
        report = self.check(f"dofile({quote(PLUGIN)}).setup({{bin={quote(BIN)},repo={quote(self.repo)}}})")
        self.assertEqual(len(report["actions"]), len(ACTIONS))
        self.assertEqual({a["name"] for a in report["actions"] if a["kind"] == "lua"}, ACTIONS)
        for action in report["actions"]:
            self.assertTrue(action["title"].startswith("rex-flow · "))
            terms = action["keywords"].split()
            self.assertIn("rex-flow", terms)
            self.assertIn("rexflow", terms)
            self.assertTrue(set(action["name"].split("_")[1:]).issubset(terms))
        args = next(a["args"] for a in report["actions"] if a["name"] == "rexflow_workspace")
        self.assertEqual(args["properties"], {"mode": {"type": "string"}})
        self.assertNotIn("mode", args.get("required", []))

    def test_opt_out_of_board_resume_keeps_all_actions(self):
        report = self.check(f'dofile({json.dumps(str(PLUGIN), ensure_ascii=False)}).setup'
                            f'{{bin={json.dumps(str(BIN), ensure_ascii=False)},resume=false}}')
        self.assertEqual({a["name"] for a in report["actions"]}, ACTIONS)
        self.assertNotIn("rexflow-board", {rule["name"] for rule in report.get("resume_rules", [])})

    def test_board_reuses_board3_for_mac_phone_and_cli_without_extra_tabs(self):
        self.client("""
            local sid = "session:explicit"
            rex.call = function() error("不应猜测设备或焦点") end
            rex.ui.pick = function() error("打开看板不应询问布局") end
            rex.session.new_window = function() error("不应另建单窗") end
            local selections = 0
            rex.client.queue = function(action, args)
                assert(action=="session.select" and args.session_id==sid and args.window_id=="window:board")
                selections = selections + 1
            end
            for _, ctx in ipairs({{session_id=sid,client_id="client:mac"},
                                   {session_id=sid,client_id="client:phone"}, {session_id=sid}}) do
                assert(actions.rexflow_board(ctx, {mode="lead3",session_id="other"}).mode == "board3")
            end
            assert(run("workspace", {mode="board3"}).mode == "board3")
            assert(not pcall(actions.rexflow_board, {session_id="-s"}))
            assert(actions.rexflow_board({}).mode == "board3")
            assert(selections==2)
            lost = "timeout"
            assert(not pcall(run, "board"))
            assert(#calls == 6 and #starts == 0 and not identity)
            for _, cmd in ipairs(calls) do
                assert(cmd[4] == "lead" and cmd[5] == "open" and cmd[6] == "--mode" and cmd[7] == "board3")
            end
        """)

    def test_cold_start_new_group_confirm_and_native_selection(self):
        self.client("""
            lead.target, lead.status, lead.registered = nil, "unbound", false
            local choices = {"new", "here", "codex", "new", "yes"}
            local inputs = {"工程组", "main"}
            rex.call = function(name) assert(name=="session.list"); return {sessions={}} end
            rex.ui.pick = function(o) return table.remove(choices, 1) end
            rex.ui.input = function(o) return table.remove(inputs, 1) end
            local selected
            rex.client.queue = function(action, args) assert(action=="session.select"); selected=args end
            assert(actions.rexflow_board({client_id="client:phone"}).mode=="board3")
            assert(selected.session_id=="session:selected" and selected.window_id=="window:board")
            assert(#starts==1 and #calls==1 and #choices==0)
            local args = table.concat(lead_calls[2],"|")
            assert(args:find("--target-ref|main|--mode|board3|new|--agent|codex|--group|工程组|--register",1,true))
        """)

    def test_cross_group_existing_cancel_and_view_never_create_an_agent(self):
        self.client("""
            lead.target, lead.status = nil, "unbound"
            local choices = {"existing","session:selected","block:chosen","cancel","view","here"}
            rex.ui.pick = function(o) return table.remove(choices,1) end
            rex.call = function() return {sessions={{session_id="session:selected",label="其他组"}}} end
            rex.session.view = function(o)
                return {session_id=o.session_id,windows={{layers={{blocks={{block_id="block:chosen"}}}}}}}
            end
            assert(not run("board"))
            assert(lead_calls[2][5]=="inspect" and lead_calls[2][7]=="session:selected"
                   and lead_calls[2][9]=="block:chosen")
            assert(run("board").mode=="view" and not lead.target and #starts==0 and #calls==0)
        """)

    def test_current_conversation_and_global_each_require_confirmation(self):
        self.client("""
            local answers = {"current","share","global","here","yes"}
            rex.ui.pick = function(o) return table.remove(answers,1) end
            local ctx = {session_id="session:selected",block_id="block:chosen"}
            assert(actions.rexflow_lead(ctx).mode=="board3")
            assert(lead_calls[3][5]=="inspect" and lead_calls[3][9]=="block:chosen")
            assert(table.concat(lead_calls[5],"|"):find("bind|--session-id|session:selected|--lead-block|block:chosen|--confirm|verified|--share",1,true))
            lead.shared = {agent="codex",block_id="block:chosen",fingerprint="pinned"}
            assert(actions.rexflow_lead(ctx).mode=="board3")
            assert(table.concat(lead_calls[#lead_calls-1],"|"):find("use-global|--confirm|pinned",1,true))
        """)

    def test_web_action_uses_dedicated_readonly_tab(self):
        self.client("""
            local windows = {}
            rex.session.view = function(p) return {windows=windows, revision=42} end
            rex.session.new_window = function(p)
                local id = rex.json.decode(identity.stdout)
                local opts = p.layout.block.options
                assert(opts.command[4] == "web" and #opts.command == 4)
                assert(opts.command[3] == repo and opts.env.REX_FLOW_STATE_DIR == id.state_root)
                assert(p.idempotency_key:find("rexflow_web/" .. id.key, 1, true))
                assert(p.window_label:find("Web · 项目 with spaces → main", 1, true))
                windows[#windows+1] = {label=p.window_label, window_id="window:web"}
                return windows[#windows]
            end
            rex.session.focus_window = function(p)
                assert(p.window_id == "window:web")
                return {revision=43}
            end
            assert(run("web").window_id == "window:web" and run("web").revision == 43)
            assert(#windows == 1 and #calls == 0)
        """)

    def test_workspace_uses_exact_cli_argv_for_explicit_and_picked_modes(self):
        self.client("""
            local picks = 0
            for _, mode in ipairs({"board3", "lead3"}) do
                rex.ui.pick = function() error("显式布局不应弹窗") end
                assert(run("workspace", {mode=mode, session_id="other"}).mode == mode)
                rex.ui.pick = function(opts)
                    picks = picks + 1
                    assert(opts.timeout > 0 and opts.timeout < 26)
                    assert(opts.title:find("工作区") and #opts.items == 3)
                    assert(opts.items[1].id == "board3" and opts.items[1].title:find("看板"))
                    assert(opts.items[2].id == "lead3" and opts.items[2].title:find("总控"))
                    assert(opts.items[3].id == "view" and opts.items[3].title:find("仅查看"))
                    return mode
                end
                assert(run("workspace").mode == mode)
            end
            assert(picks == 2 and #calls == 4 and #starts == 0)
            for i, cmd in ipairs(calls) do
                assert(cmd[4] == "lead" and cmd[5] == "open")
                assert(cmd[6] == "--mode" and cmd[7] == (i <= 2 and "board3" or "lead3"))
            end
        """)

    def test_view_shortcut_never_reconnects_a_bound_lead(self):
        self.client("""
            lead.status = "offline"
            local answers = {"view", "here"}
            rex.ui.pick = function() return table.remove(answers, 1) end
            assert(run("workspace").mode == "view")
            assert(#starts == 0 and #calls == 0 and #lead_calls == 2)
            assert(lead_calls[2][5] == "view" and lead_calls[2][7] == "session:explicit")
        """)

    def test_workspace_cancellation_and_invalid_inputs_never_create_or_retry(self):
        self.client(r"""
            for _, reason in ipairs({"cancelled", "timeout", "unsupported", "no_client"}) do
                rex.ui.pick = function() return nil, reason end
                assert(run("workspace") == nil)
            end
            for _, value in ipairs({"", "board3 --mode lead3", "unknown", false, 1}) do
                assert(not pcall(run, "workspace", {mode=value}))
                rex.ui.pick = function() return value end
                assert(not pcall(run, "workspace"))
            end
            for _, sid in ipairs({"", "   ", "-s", "bad\nvalue", 42}) do
                assert(not pcall(actions.rexflow_workspace, {session_id=sid}, {mode="board3"}))
            end
            rex.ui.pick = function() clock = clock + 31; return "board3" end
            assert(not pcall(run, "workspace"))
            assert(#calls == 0 and #starts == 0)
            lost = "timeout"
            assert(not pcall(run, "workspace", {mode="board3"}))
            assert(#calls == 1 and #starts == 0)
        """)

    def test_watcher_suppresses_self_and_board_and_cancels_five_second_timer(self):
        self.client("""
            local events, timer, sent = {}, nil, {}
            rex.args = {session="session:explicit", repo=repo}
            rex.session_id = rex.args.session
            rex.on = function(name, fn) events[name] = fn end
            rex.every = function() end
            rex.after = function(delay, fn)
                assert(delay == 5 and not timer)
                timer = {fire=fn, cancel=function(self) self.cancelled=true end}
                return timer
            end
            rex.exec.start = function()
                return {write=function(_, line)
                    sent[#sent+1] = rex.json.decode(line).kind
                    return true
                end}
            end
            dofile(watch)
            local change = events["terminal.program_status_changed"]
            local ctx = {session_id=rex.session_id, block_id="b"}
            change(ctx, {record={state="blocked", app="rex-flow-board"}})
            change(ctx, {record={state="blocked", app="rex-flow-watch"}})
            change(ctx, {id="flow/p/T-001", record={state="blocked"}})
            assert(not timer and #sent == 0)
            change(ctx, {record={state="blocked"}})
            change(ctx, {record={state="working"}})
            assert(timer.cancelled)
            timer.fire()
            assert(table.concat(sent, ",") == "begin,cancel")
        """)

    def test_last_visible_pane_stays_visible(self):
        def runner(argv, **kwargs):
            requests.append(argv[-2])
            view = {"windows": [{"window_id": "w", "layers": [
                {"layer_id": "only", "blocks": [{"block_id": "pane"}]}]}]}
            data = {"layer_id": "only", "block_ids": ["pane"]} if len(requests) == 1 else view
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

        requests = []
        bridge = rex_bridge.RexBridge(runner=runner, rex_bin=self.rex)
        result = bridge.new_layer("s", "w", [0, 0, 1, 1], "Coder", self.repo, ["tool"], minimize=True)
        self.assertEqual(result["block_ids"], ["pane"])
        self.assertEqual(requests, ["session.new_layer", "session.view"])


class ActionFlowTests(IsolatedRex):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "commit", "-qm", "base", "--allow-empty")
        self.base = git(self.repo, "rev-parse", "HEAD")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))
        self.db.add("待派发")
        self.tid = "T-002"

    def ready(self):
        self.assertEqual(self.db.add("风险核对")["task_id"], self.tid)
        ref = "refs/heads/flow/" + self.tid
        tree = git_ops.create_worktree(self.repo, self.db.directory / "worktrees" / self.tid, ref, self.base)
        coder = self.db.start_attempt(self.tid, "coder", self.base, task_ref=ref, worktree=tree)
        (tree / "item").write_text("reviewed")
        git(tree, "add", "item")
        git(tree, "commit", "-qm", "独立候选")
        self.head = git(tree, "rev-parse", "HEAD")
        self.db.record_report(self.tid, "coder", payload={"status": "done"}, **coder)
        self.key = self.db.prepare(self.tid)["candidate_key"]
        for role, payload in (
            ("reviewer", dict(decision="approve", risk="medium", findings=["注意边界"])),
            ("verifier", dict(passed=True, test_count=9, log_path="evidence/verify.log")),
        ):
            attempt = self.db.start_attempt(self.tid, role, self.head)
            self.db.record_report(self.tid, role, payload=dict(payload, candidate_key=self.key), **attempt)

    def cli(self, *args, role="human", code=0):
        result = subprocess.run([BIN, "--repo", self.repo, *args], cwd=self.root,
                                env=dict(os.environ, REX_FLOW_ROLE=role, PATH="/usr/bin:/bin"),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        if code:
            return json.loads(result.stderr)["error"]
        self.assertEqual(result.stderr, "")
        return result.stdout if args[0] == "board" else json.loads(result.stdout)

    def test_canonical_board_identity_includes_main_tree_state_and_branch(self):
        def lookup(path):
            return json.loads(subprocess.check_output([BIN, "--repo", path, "status", "--board-identity"]))
        identity = lookup(self.repo)
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        self.assertEqual(lookup(alias), identity)
        self.assertEqual(identity["branch"], "main")
        other = self.root / "other" / self.repo.name
        other.mkdir(parents=True)
        git(other, "init", "-qb", "main")
        config.init_project(other)
        with Database(other):
            self.assertNotEqual(lookup(other)["key"], identity["key"])
        with patch.dict(os.environ, REX_FLOW_STATE_DIR=str(self.root / "second")):
            config.init_project(self.repo)
            with Database(self.repo):
                self.assertNotEqual(lookup(self.repo)["key"], identity["key"])
        self.cli("status", "--board-identity", role="coder", code=3)

    def test_cli_board_snapshot_and_precise_osc_cleanup_are_read_only(self):
        self.ready()
        self.db.conn.execute("UPDATE tasks SET state='blocked',blocked_reason=?,title=? WHERE task_id='T-001'",
                             ("等待处理\0\x07" + "验" * 1000, "\033中" + "文" * 100))
        events = self.db.wait_events()
        before = self.db.conn.execute("PRAGMA data_version").fetchone()[0]
        plain = self.cli("board", "--once", "--plain", role="lead")
        for value in (self.db.project_id, "refs/heads/main", f"seq={events[-1]['seq']}", "T-001",
                      "blocked", "等待处理", f"{self.base[:7]}→{self.head[:7]}", "ready_to_merge",
                      "rex-flow request-merge T-002", "evidence/verify.log"):
            self.assertIn(value, plain)
        self.assertNotIn("\033", plain)
        self.assertFalse(plain.rstrip().endswith("null"))
        annotated = self.cli("board", "--once", "--plain", "--osc-status")
        records = [dict(pair.split("=", 1) for pair in body.split(":"))
                   for body in re.findall(r"\x1b\]7501;([^\x1b]*)\x1b\\", annotated)]
        expected = {"flow/" + self.db.project_id[:12] + "/" + tid for tid in ("T-001", "T-002")}
        for clear in (True, False):
            self.assertCountEqual([r["id"] for r in records if (r["state"] == "clear") == clear], expected)
        for row in records:
            if row["state"] != "clear":
                for name, limit in (("title", 192), ("msg", 2048)):
                    value = base64.b64decode(row[name], validate=True)
                    self.assertLessEqual(len(value), limit)
                    self.assertTrue(value.decode().isprintable())
        self.assertEqual(self.db.wait_events(), events)
        self.assertEqual(self.db.conn.execute("PRAGMA data_version").fetchone()[0], before)
        with patch.dict(os.environ, REX_FLOW_ATTEMPT_TOKEN="worker"):
            self.cli("board", "--once", role="coder", code=3)
            self.cli("board", role="lead", code=3)

    def test_add_is_literal_and_status_looks_up_the_selected_id(self):
        self.client(r"""
            for _, reason in ipairs({"cancelled", "timeout", "unsupported", "no_client"}) do
                rex.ui.input = function() return nil, reason end
                run("add")
            end
            rex.ui.input = function() return " \t  " end
            run("add")
            assert(#calls == 0)
            local title = "--repo /unexpected $(exit) ; 任务"
            rex.ui.input = function(opts)
                assert(opts.title:find("项目 with spaces → main", 1, true))
                assert(opts.placeholder:find("独占仓库"))
                assert(opts.timeout > 0 and opts.timeout < 30)
                return title
            end
            assert(run("add").title == title and calls[1][5] == "--" and calls[1][6] == title)
            rex.ui.pick = function(opts)
                assert(opts.title:find("项目 with spaces → main", 1, true))
                if opts.items[1].id == "close" then return "close" end
                assert(opts.items[2].id == "T-002" and opts.items[2].detail == "queued")
                return "T-002"
            end
            assert(run("status").title == title)
            assert(calls[3][4] == "show" and calls[3][5] == "T-002")
            rex.ui.pick = function() return 1 end
            run("status")
            assert(#calls == 4 and #starts == 0)
        """)
        self.assertEqual(len(self.db.tasks()), 2)

    def test_cancel_timeout_and_no_client_do_not_write_even_an_intent(self):
        self.ready()
        before = self.db.conn.execute("PRAGMA data_version").fetchone()[0]
        self.client("""
            replay = {}
            rex.ui.pick = function() return nil, "cancelled" end
            run("confirm_merge")
            for _, reason in ipairs({"cancelled", "timeout", "no_client", "unsupported", "failed"}) do
                rex.ui.pick = function(opts)
                    if opts.items[1].id == "cancel" then return nil, reason end
                    return choose(opts)
                end
                run("confirm_merge")
            end
            for _, answer in ipairs({"cancel", "key", "confirm", 2}) do
                rex.ui.pick = function(opts)
                    if opts.items[1].id == "cancel" then return answer end
                    return choose(opts)
                end
                run("confirm_merge")
            end
            rex.ui.pick = function(opts)
                if opts.items[1].id == "cancel" then clock = clock + 31 end
                return choose(opts)
            end
            assert(not pcall(run, "confirm_merge"))
            for _, cmd in ipairs(calls) do assert(cmd[4] ~= "merge") end
            assert(#starts == 0)
        """)
        self.assertEqual(self.db.conn.execute("PRAGMA data_version").fetchone()[0], before)
        self.assertIsNone(self.db.latest_operation(self.tid))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_explicit_confirmation_persists_before_async_execution(self):
        self.ready()
        self.client("""
            rex.ui.pick = choose
            local op = run("confirm_merge")
            assert(op.status == "queued" and op.enqueued and #starts == 1)
            assert(run("status", {op_id=op.op_id}).status == "queued")
            assert(not pcall(run, "confirm_merge"))
            assert(#starts == 1)
        """)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        op = self.cli("show", self.tid, "--with-merge")["merge_op"]
        self.assertEqual((op["status"], op["candidate_key"]), ("queued", self.key))
        self.assertIn(op["op_id"], self.cli("board", "--plain"))
        self.cli("_run-merge", "--op-id", op["op_id"], role="lead", code=3)
        self.assertEqual(self.cli("_run-merge", "--op-id", op["op_id"])["status"], "merged")
        self.cli("_run-merge", "--op-id", op["op_id"], code=1)
        self.assertEqual(self.cli("status", "--op-id", op["op_id"], role="lead")["status"], "merged")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(sum(e["kind"] == "merge_started" for e in self.db.wait_events()), 1)

    def lost_reply(self, mode):
        self.ready()
        self.client(f'lost = "{mode}"\n' + """
            rex.ui.pick = choose
            local found = run("confirm_merge")
            assert(found.op_id == preview.op_id and found.status == "queued")
            assert(#calls == 4 and calls[3][4] == "merge" and calls[4][4] == "status")
            assert(calls[4][5] == "--op-id" and calls[4][6] == preview.op_id and #starts == 0)
        """)
        self.assertEqual(sum(e["kind"] == "merge_queued" for e in self.db.wait_events()), 1)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_timeout_after_commit_only_queries_same_id(self):
        self.lost_reply("timeout")

    def test_disconnect_after_commit_only_queries_same_id(self):
        self.lost_reply("disconnect")

    def test_two_clients_queue_only_one_bound_candidate(self):
        self.ready()
        previews = [self.db.preview_merge(self.tid) for _ in range(2)]
        barrier = Barrier(2, timeout=15)

        def enqueue(p):
            with Database(self.repo) as db:
                barrier.wait()
                try:
                    return db.enqueue_merge(self.tid, p["op_id"], self.key, p["version"], p["evidence_digest"])
                except ValueError as exc:
                    self.assertIn("已确认入队", str(exc))
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = filter(None, pool.map(enqueue, previews))
        self.assertTrue(winner["enqueued"])
        duplicate = self.db.enqueue_merge(self.tid, winner["op_id"], self.key, previews[0]["version"],
                                          winner["evidence_digest"])
        self.assertFalse(duplicate["enqueued"])
        self.assertEqual(sum(e["kind"] == "merge_queued" for e in self.db.wait_events()), 1)

    def test_rejected_merge_retires_open_preview_and_reused_approval_ids(self):
        self.ready()
        p = self.db.preview_merge(self.tid)
        args = ["merge", self.tid, "--op-id", p["op_id"], "--confirm", self.key, "--enqueue",
                "--version", str(p["version"]), "--evidence-digest", p["evidence_digest"]]
        self.cli(*args, role="lead", code=3)
        self.cli(*args[:-1], "0" * 64, code=1)
        approval = self.db.approve_design("T-001", "v1")["design_approval_id"]
        self.cli(*args[:3], approval, *args[4:], code=1)
        self.cli("request-merge", self.tid, "--op-id", approval, code=1)
        self.assertIsNone(self.db.latest_operation(self.tid))
        other = self.db.request_merge(self.tid)
        with patch.object(git_ops, "check_merge_preconditions", side_effect=ValueError("drift")):
            with self.assertRaisesRegex(ValueError, "drift"):
                self.db.merge(self.tid, other["op_id"], self.key)
        self.cli(*args, code=1)
        self.assertEqual(self.cli("status", "--op-id", p["op_id"])["status"], "unknown")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_detail_prefers_executed_op_over_later_superseded_request(self):
        self.ready()
        op = self.db.request_merge(self.tid)
        unused = self.db.request_merge(self.tid)
        self.cli("_run-merge", "--op-id", unused["op_id"], code=1)
        self.db.merge(self.tid, op["op_id"], self.key)
        self.assertEqual(self.db.latest_operation(self.tid)["op_id"], op["op_id"])
        self.assertEqual(self.db.operation_status(unused["op_id"])["status"], "superseded")


if __name__ == "__main__":
    unittest.main()
