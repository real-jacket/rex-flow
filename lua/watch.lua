-- rex --autostart=false do -s "$S" /abs/path/lua/watch.lua session="$S" repo=/abs/repo
-- Run independently of the Lead pane. No input, notifications or task transitions.
local args = rex.args
local source_block = os.getenv("REX_BLOCK")  -- The invoking terminal, never the focused pane.
local session = assert(args.session, "session required")
assert(type(session) == "string" and session ~= "" and session == rex.session_id,
       "session must match the full ID selected by -s")
assert(type(args.repo) == "string" and args.repo:sub(1,1) == "/", "absolute repo required")
local root = assert(debug.getinfo(1, "S").source:gsub("^@", ""):match("^(/.*)/lua/watch%.lua$"),
                    "run watch.lua by absolute path")
local state = args.state_dir or os.getenv("REX_FLOW_STATE_DIR")
assert(not state or state:sub(1,1) == "/", "absolute state_dir required")

local function guarded(fn)
    return function(...)
        local ok, err = pcall(fn, ...)
        if not ok then
            print(rex.json.encode({kind="watch_error", session_id=session,
                                   error=tostring(err):sub(1, 256)}))
        end
    end
end

-- A top-level child belongs to rex do, not to a callback or terminal pane.
-- Closing the pipe releases the kernel lock, including after an unclean exit.
-- The same child handles the read-only lookups off the Lua event loop.
local reader = [=[
import fcntl, hashlib, json, os, sqlite3, sys
src, repo, session = sys.argv[1:]
sys.path.insert(0, src)
from rex_flow.config import project_dir, state_root

def emit(kind, **fields):
    print(json.dumps(dict(kind=kind, session_id=session, **fields)))

path = project_dir(repo) / "state.db"
lock = state_root() / (".watch-" + hashlib.sha256(session.encode()).hexdigest())
fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    emit("already_watching")
    sys.exit(0)

db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
query = """
    SELECT t.task_id, a.attempt_id, a.status, t.state
    FROM events e JOIN tasks t USING(task_id)
    JOIN attempts a ON a.task_id=t.task_id AND a.attempt_id=json_extract(e.payload,'$.attempt_id')
    WHERE e.kind='window_created' AND json_extract(e.payload,'$.session_id')=?
      AND EXISTS (SELECT 1 FROM json_each(e.payload, '$.block_ids') WHERE value=?)
    ORDER BY e.seq DESC LIMIT 1
"""
def snapshot():
    emit("watch_ready", seq=db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0])

pending = {}
snapshot()
for line in sys.stdin:
    try:
        event = json.loads(line)
        kind = event["kind"]
        if kind == "snapshot":
            snapshot()
            continue
        block = event["block_id"]
        key = block, event.get("record_id")
        if kind == "cancel":
            pending.pop(key, None)
            continue
        row = db.execute(query, (session, block)).fetchone()
        if not row:
            continue  # Board, Lead and unrelated panes have no task binding.
        task, attempt, status, state = row
        if kind == "begin":
            pending[key] = attempt if status == "active" else None
            continue
        if kind == "blocked" and (pending.pop(key, None) != attempt
                                  or status != "active" or state != "coding"):
            continue
        emit(kind, task_id=task, attempt_id=attempt, block_id=block, state=state,
             record_id=event.get("record_id"), exit_code=event.get("exit_code"))
    except (ValueError, KeyError, sqlite3.Error) as exc:
        emit("watch_error", error=type(exc).__name__)
]=]

local buffer = ""
local guard = assert(rex.exec.start({"python3", "-I", "-B", "-u", "-c", reader,
                                    root .. "/src", args.repo, session}, {
    stdin=true, clear_env=true,
    env={HOME=os.getenv("HOME"), TMPDIR=os.getenv("TMPDIR"), REX_FLOW_STATE_DIR=state,
         PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
    stdout=guarded(function(chunk)
        buffer = buffer .. chunk
        while true do
            local endpos = buffer:find("\n", 1, true)
            if not endpos then return end
            print(buffer:sub(1, endpos - 1))
            buffer = buffer:sub(endpos + 1)
        end
    end),
}))
rex.every(1, guarded(function()
    if not guard:running() then
        local result = guard:wait(0)
        if not result or not result.ok then
            print(rex.json.encode({kind="watch_offline", session_id=session}))
            rex.stop(1)
        else
            rex.stop(0)
        end
    end
end))

local function send(kind, block, id, code)
    assert(guard:write(rex.json.encode({kind=kind, block_id=block, record_id=id, exit_code=code}) .. "\n"))
end

local ignored = {board=true, watch=true, watcher=true, ["rex-flow-board"]=true,
                 ["rex-flow-watch"]=true, ["rex-flow-watcher"]=true}
local function own(record, id)
    return ignored[record.app] or ignored[record.effective_app] or ignored[record.source]
           or id:sub(1, 5) == "flow/"
end

local function listen(name, fn)
    rex.on(name, guarded(function(ctx, ev)
        local block = ctx.block_id or ev.block_id
        if ctx.session_id ~= session or not block or block == source_block
           or ignored[ctx.source] or ignored[ev.source] then return end
        fn(block, ev)
    end))
end

local pending, count = {}, 0
local function cancel(block, id)
    local entries = pending[block]
    local item = entries and entries[id]
    if not item then return end
    entries[id], count = nil, count - 1
    if not next(entries) then pending[block] = nil end
    if item.timer then item.timer:cancel() end
    send("cancel", block, id)
end

local function owner(record)
    local proc = record.owner or {}
    return tostring(proc.pid) .. "/" .. (proc.name or "")
end

listen("terminal.program_status_changed", function(block, ev)
    local record = ev.record
    local id = ev.id or record.id or ""
    if record.state ~= "blocked" or own(record, id) then return cancel(block, id) end
    local previous = pending[block] and pending[block][id]
    -- Repeated reports during a continuous block must not postpone or repeat the hint.
    if previous and previous.owner == owner(record) then return end
    cancel(block, id)
    assert(count < 512, "watch timer limit")  -- Stay under Rex's hard 1,024 timer cap.
    local item = {owner=owner(record), backoff=5}
    local function check()
        if not pending[block] or pending[block][id] ~= item then return end
        local ok, status = pcall(rex.block.call, "com.superlogical.terminal", "program_status",
                                {session_id=session, block_id=block})
        if not ok or not status then
            item.timer = rex.after(item.backoff, guarded(check))
            item.backoff = math.min(item.backoff * 2, 60)
            error("program_status unavailable")
        end
        if item.backoff > 5 then send("snapshot") end
        for _, current in ipairs(status.records or {}) do
            if (current.id or "") == id and current.state == "blocked"
               and not own(current, id) and owner(current) == item.owner then
                item.timer = nil
                return send("blocked", block, id)
            end
        end
        cancel(block, id)
    end
    send("begin", block, id)
    item.timer = rex.after(5, guarded(check))
    pending[block] = pending[block] or {}
    pending[block][id], count = item, count + 1
end)

listen("terminal.program_status_removed", function(block, ev)
    for _, id in ipairs(ev.ids) do cancel(block, id) end
end)

local function finish(kind)
    return function(block, ev)
        for id in pairs(pending[block] or {}) do cancel(block, id) end
        send(kind, block, nil, ev.exit_code)
    end
end
listen("terminal.child_exited", finish("child_exited"))
listen("block_closed", finish("block_closed"))
