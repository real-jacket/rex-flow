-- Load in init.lua with dofile("/absolute/path/rex_flow_plugin.lua").setup{bin=..., repo=...}
local M = {}
local here = assert(debug.getinfo(1, "S").source:gsub("^@", ""):match("^(.*)/[^/]+$"))
local wizard = dofile(here .. "/lead.lua")

local function text(value, length)
    local s = tostring(value or ""):gsub("%c", " ")
    -- Rex 1.0.1 has no utf8 library. Count leading bytes of valid JSON text.
    local count = 0
    for pos in s:gmatch("()[^\128-\191]") do
        count = count + 1
        if count > (length or 120) then return s:sub(1, pos - 1) .. "…" end
    end
    return s
end

local function range(task)
    if not task.base_sha and not task.head_sha then return "未记录提交" end
    return (task.base_sha or "—"):sub(1, 7) .. "→" .. (task.head_sha or "—"):sub(1, 7)
end

-- Use one wall-clock budget across both prompts, exec timeouts and recovery.
-- Reserve time for Rex to terminate a timed-out child before the 30 s cutoff.
local function remaining(deadline)
    local seconds = deadline.finish - os.time()
    if seconds < 1 then error("操作超时，请重新核对任务状态", 0) end
    return seconds
end

local function pick(deadline, title, items, reserve)
    local timeout = remaining(deadline) - (reserve or 0)
    if timeout < 1 then return nil end
    return rex.ui.pick{title=title, items=items, timeout=timeout}
end

local function select_task(deadline, tasks, ready, context)
    local choices, by_id = {}, {}
    for _, task in ipairs(tasks) do
        if not ready or task.state == "ready_to_merge" then
            local id = task.task_id
            by_id[id] = task
            choices[#choices+1] = {
                id=id, title=id .. "  " .. text(task.title), detail=task.state,
                subtitle="v" .. task.version .. "  " .. range(task) .. "  " .. text(task.blocked_reason),
            }
        end
    end
    if #choices == 0 then error(ready and "暂无待合入任务" or "暂无任务", 0) end
    local first = 1
    repeat
        local items = {}
        for i = first, math.min(first+1998, #choices) do items[#items+1] = choices[i] end
        if first+1998 < #choices then items[#items+1] = {id="more", title="下一页"} end
        local id = pick(deadline, context .. (ready and "选择一个待合入任务" or "任务状态"), items, 5)
        if id ~= "more" then return by_id[id] end
        first = first + 1999
    until first > #choices
end

function M.setup(opts)
    local bin, repo = opts.bin, opts.repo
    assert(type(bin) == "string" and bin:sub(1,1) == "/", "bin 需要绝对路径")
    assert(not repo or (type(repo) == "string" and repo:sub(1,1) == "/"), "repo 需要绝对路径")
    -- Rex matches interpreted scripts by their absolute path. Never trust a
    -- general Python runner, an Agent, a worker board or arbitrary CLI flags.
    local root = here:match("^(/.+)/lua$")
    if opts.resume ~= false and root and rex.set and rex.match and rex.match.under then
        rex.set("resume.trust.rexflow-board", {
            command={root .. "/bin/rex-flow", "--repo", rex.match.under("/"), "board",
                     "--panel", {"composer", "arch", "tasks"}, "--workspace-root", rex.match.under("/")},
            detect=true,
        })
    end
    local function argv(deadline, ...)
        return {bin, "--repo", deadline.repo or "/", ...}
    end

    local function query(deadline, ...)
        local cmd = argv(deadline, ...)
        local budget = cmd[4] == "lead" and (cmd[5] == "open" and 8 or 6) or 3
        local cwd = cmd[4] == "lead" and "/" or deadline.repo
        local r, err = rex.exec(cmd, {cwd=cwd, timeout=math.min(budget, remaining(deadline))})
        if not r then error(err or "rex-flow 未启动", 0) end
        if not r.ok or r.timed_out then
            local info = rex.json.decode(r.stderr or "")
            error(text(info and info.error or "操作结果未知，请先查询状态，勿重复提交", 240), 0)
        end
        local data = rex.json.decode(r.stdout)
        if type(data) ~= "table" then error("rex-flow 返回无效，请先查询状态", 0) end
        return data
    end

    -- Resolve only at invocation, so reloading the plugin needs no live project.
    local function identity(deadline)
        local id = query(deadline, "status", "--board-identity")
        assert(type(id.key) == "string" and #id.key == 16 and id.key:match("^%x+$")
               and id.repo and id.state_root and id.project and id.branch, "缺少看板项目身份")
        return text(id.project, 24) .. " → " .. text(id.branch, 24) .. " · ", id
    end

    local function action(name, title, run, args)
        -- Mac's palette searches titles even when it ignores category and keywords.
        rex.action{name=name, title="rex-flow · " .. title, category="rex-flow", args=args,
                   keywords="rex-flow rexflow " .. name:gsub("^rexflow_", ""):gsub("_", " "),
                   run=function(ctx, values)
                       ctx = ctx or {}
                       local d = {finish=os.time()+26, repo=repo}
                       local entry = name == "rexflow_board" or name == "rexflow_lead" or name == "rexflow_workspace"
                       if ctx.server then error("请从本机分组打开 rex-flow", 0) end
                       if ctx.session_id ~= nil and (type(ctx.session_id) ~= "string" or
                               not ctx.session_id:match("^session:[%w%-]+$")) then error("无效分组", 0) end
                       if ctx.block_id and ctx.session_id then
                           local ok, project = pcall(query, d, "lead", "context", "--session-id", ctx.session_id,
                                                     "--lead-block", ctx.block_id)
                           if ok then d.repo, d.selectable = project.repo, project.selectable
                           elseif not entry then error(project, 0)
                           else d.repo = nil end
                       end
                       if not entry and not d.repo then error("请先从项目目录打开看板", 0) end
                       return run(d, ctx, values or {})
                   end}
    end

    action("rexflow_add", "添加任务", function(deadline)
        local context = identity(deadline)
        local title = rex.ui.input{title=context .. "添加任务", placeholder="未填路径，派发时独占仓库", confirm="加入队列",
                                   timeout=remaining(deadline)-4}
        if type(title) ~= "string" or not title:find("%S") then return end
        title = title:match("^%s*(.-)%s*$")
        return query(deadline, "add", "--", title)
    end)

    action("rexflow_status", "查看任务状态", function(deadline, ctx, args)
        if args.op_id then return query(deadline, "status", "--op-id", args.op_id) end
        local context = identity(deadline)
        local choice = select_task(deadline, query(deadline, "status"), false, context)
        if not choice then return end
        local task = query(deadline, "show", choice.task_id, "--with-merge")
        if task.task_id ~= choice.task_id then error("任务编号不一致", 0) end
        local details = {
            {id="close", title="返回", subtitle=task.state .. "  " .. range(task)},
            {id="brief", title="简报", subtitle=text(task.brief, 300)},
        }
        if task.blocked_reason then
            details[#details+1] = {id="reason", title="阻塞原因", subtitle=text(task.blocked_reason)}
        end
        if task.merge_op then
            details[#details+1] = {id="op", title="合入操作  " .. task.merge_op.status,
                                   subtitle=task.merge_op.op_id}
        end
        local label = task.version ~= choice.version and "（已更新）" or ""
        pick(deadline, context .. task.task_id .. " v" .. task.version .. label .. "  " .. text(task.title), details)
        return task
    end, {op_id="string?"})

    action("rexflow_confirm_merge", "确认合入固定提交", function(deadline)
        local context = identity(deadline)
        local task = select_task(deadline, query(deadline, "status"), true, context)
        if not task then return end
        local p = query(deadline, "request-merge", task.task_id, "--preview")
        if p.task_id ~= task.task_id or p.version ~= task.version or
           p.candidate_key ~= task.candidate_key or p.base_sha ~= task.base_sha or
           p.head_sha ~= task.head_sha then error("候选已更新，请重新选择", 0) end

        -- Information rows and the default selection all fail closed.
        local confirm = "confirm/" .. p.op_id
        local answer = pick(deadline, context .. p.task_id .. "  " .. range(p) .. "  风险 " .. text(p.risk), {
            {id="cancel", title="取消"},
            {id="base", title="B  " .. p.base_sha, subtitle=text(p.target_ref)},
            {id="head", title="H  " .. p.head_sha, subtitle=text(p.title)},
            {id="key", title="K  " .. p.candidate_key, subtitle="操作号  " .. p.op_id},
            {id="risk", title="审查风险  " .. text(p.risk), subtitle=text(table.concat(p.findings, " · "))},
            {id="evidence", title="验证通过  " .. (p.test_count or "—") .. " 项  " ..
                table.concat(p.required_scopes, ", "), subtitle="证据  " .. p.evidence_digest},
            {id=confirm, title="确认合入固定提交", subtitle=p.task_id .. "  " .. range(p)},
        }, 5)
        if answer ~= confirm or remaining(deadline) < 4 then return end

        -- The enqueue commits first. Losing its reply must never resubmit or
        -- create a second worker. Even after a reload status is queryable by ID.
        local ok, op = pcall(query, deadline, "merge", p.task_id, "--op-id", p.op_id,
                             "--confirm", p.candidate_key, "--enqueue", "--version", tostring(p.version),
                             "--evidence-digest", p.evidence_digest)
        if not ok or op.op_id ~= p.op_id or op.candidate_key ~= p.candidate_key then
            local found, known = pcall(query, deadline, "status", "--op-id", p.op_id)
            if found and known.op_id == p.op_id and known.status ~= "unknown" then return known end
            error("合入结果待核对，请查询 status --op-id " .. p.op_id, 0)
        end
        if op.enqueued == true and op.status == "queued" then
            local started, handle = pcall(rex.exec.start, argv(deadline, "_run-merge", "--op-id", p.op_id),
                                          {cwd=deadline.repo, detach=true, stdout=false, stderr=false})
            if not started or not handle then
                error("已入队，后台启动未确认，请查询 status --op-id " .. p.op_id, 0)
            end
        end
        return op
    end)

    local function session_id(ctx)
        local sid = ctx and ctx.session_id
        if type(sid) ~= "string" or not sid:find("%S") or sid:find("%c") or sid:sub(1,1) == "-" then
            error("缺少有效的会话 ID", 0)
        end
        return sid
    end

    local manage = wizard(query, argv, remaining, pick, text)
    action("rexflow_board", "打开任务看板", function(deadline, ctx)
        return manage(deadline, ctx, "board3", false)
    end)
    action("rexflow_lead", "管理 Lead · 绑定与交接", function(deadline, ctx)
        return manage(deadline, ctx, "board3", true)
    end)

    action("rexflow_web", "打开只读 Web 看板链接", function(deadline, ctx)
        local sid = session_id(ctx)
        local context, id = identity(deadline)
        local label = "Web · " .. context .. id.key
        local view = assert(rex.session.view{session_id=sid})
        assert(not view.session_id or view.session_id == sid, "会话 ID 不一致")
        for _, window in ipairs(view.windows or {}) do
            if window.label == label and window.window_id then
                return assert(rex.session.focus_window{session_id=sid, window_id=window.window_id})
            end
        end
        assert(type(view.revision) == "number" and view.revision >= 0, "缺少会话版本")
        return assert(rex.session.new_window{
            session_id=sid, window_label=label, focus=true,
            idempotency_key="rexflow_web/" .. id.key .. "/" .. sid .. "/" .. tostring(view.revision),
            layout={block={flavor="com.superlogical.terminal.shell", label=label,
                           options={shell="none", cwd=id.repo, command={bin, "--repo", id.repo, "web"},
                                    env={REX_FLOW_STATE_DIR=id.state_root}}}},
        })
    end)

    action("rexflow_workspace", "打开工作区 · 三窗格或只读", function(deadline, ctx, args)
        local mode = args.mode
        if mode == nil then
            mode = pick(deadline, "选择工作区布局", {
                {id="board3", title="看板工作区（board3）", subtitle="任务录入 · 流程架构 · 任务列表"},
                {id="lead3", title="总控工作区（lead3）", subtitle="交互式 Lead · 流程架构 · 任务列表"},
                {id="view", title="仅查看看板", subtitle="单窗任务与详情 · 不绑定或唤醒 Lead"},
            }, 5)
            if mode == nil then return end
        end
        return manage(deadline, ctx, mode, false)
    end, {mode="string?"})
end

return M
