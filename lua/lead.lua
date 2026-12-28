-- Each action owns its deadline and repository. Never carry a selected project
-- over to another client, or infer a Lead from the current keyboard focus.
return function(query, argv, remaining, pick, text)
    local labels = {online="在线", busy="忙碌", waiting="待就绪", offline="离线",
                    unbound="未绑定", uncertain="待核对"}

    local function input(d, title, placeholder, value)
        local timeout = remaining(d) - 4
        if timeout < 1 then return end
        local answer = rex.ui.input{title=title, placeholder=placeholder, value=value, timeout=timeout}
        if type(answer) == "string" and answer:find("%S") then return answer end
    end

    local function group(d, allow_new)
        local choices, known = {}, {}
        for _, s in ipairs(assert(rex.call("session.list", {})).sessions or {}) do
            known[s.session_id] = true
            choices[#choices+1] = {id=s.session_id, title=text(s.label), subtitle=s.session_id}
        end
        if allow_new then choices[#choices+1] = {id="new", title="新建分组"} end
        if #choices == 0 then error("暂无分组，请新建 Lead 对话", 0) end
        local sid = pick(d, "选择 Rex 分组", choices, 5)
        if known[sid] then return sid end
        if allow_new and sid == "new" then return nil, input(d, "新建 Rex 分组", "分组名称") end
    end

    local function conversation(d, ctx, current)
        local sid, bid = ctx.session_id, ctx.block_id
        if not current then
            sid = group(d, false)
            if not sid then return end
            local view = assert(rex.session.view{session_id=sid})
            assert(view.session_id == sid, "分组已变化")
            local panes, known = {}, {}
            for _, w in ipairs(view.windows or {}) do
                for _, layer in ipairs(w.layers or {}) do
                    for _, block in ipairs(layer.blocks or {}) do
                        known[block.block_id] = true
                        panes[#panes+1] = {id=block.block_id, title=text(w.label) .. " · " .. text(block.label),
                                           subtitle=block.block_id}
                    end
                end
            end
            if #panes == 0 then error("分组中没有对话，请新建 Lead", 0) end
            bid = pick(d, "选择专用 Agent 对话", panes, 5)
            if not known[bid] then return end
        end
        if not sid or not bid then return end
        return query(d, "lead", "inspect", "--session-id", sid, "--lead-block", bid)
    end

    local function select_project(d, info, title)
        if info then
            local which = pick(d, title or "绑定到哪个项目？", {
                {id="here", title=text(info.repo, 180), subtitle=text(info.branch)},
                {id="other", title="输入其他项目目录"},
            }, 5)
            if which == "here" then return info end
            if which ~= "other" then return end
        end
        local path = input(d, "项目目录", "本机 Git 仓库绝对路径")
        if not path then return end
        assert(path:sub(1,1)=="/", "请输入项目绝对路径")
        d.repo = path
        return query(d, "lead", "status")
    end

    local function show(ctx, tab)
        -- Server-side focus alone can leave the initiating app on the previous tab.
        if ctx.client_id then
            rex.client.queue("session.select", {session_id=tab.session_id, window_id=tab.window_id})
        end
        return tab
    end

    local function open(d, ctx, mode, info)
        d.repo = info.repo
        if info.status == "offline" then
            assert(rex.exec.start(argv(d, "lead", "listen", "--expect", info.generation),
                {cwd=d.repo, detach=true, stdout=false, stderr=false}), "监听未启动，请重连")
        end
        return show(ctx, query(d, "lead", "open", "--mode", mode, "--expect", info.generation,
                               "--external-listener"))
    end

    local function view(d, ctx, info)
        info = select_project(d, info, "查看哪个项目？")
        if not info then return end
        assert(info.registered, "项目尚未初始化，无法只读查看")
        d.repo = info.repo
        local sid, name = ctx.session_id
        if not sid then sid, name = group(d, true) end
        if not sid and not name then return end
        return show(ctx, query(d, "lead", "view", sid and "--session-id" or "--group", sid or name))
    end

    local function enter(d, ctx, mode, manage)
        if mode == "view" then return view(d, ctx, d.repo and query(d, "lead", "status")) end
        assert(mode == "board3" or mode == "lead3", "无效工作区布局")
        local info = d.repo and query(d, "lead", "status") or nil
        if info then d.repo = info.repo end
        local target = info and info.target
        local compatible = target and (mode ~= "lead3" or info.layout == "lead3")
        local reason
        if compatible and not manage and not info.inflight then
            local ok, tab = pcall(open, d, ctx, mode, info)
            if ok then return tab end
            reason = text(tab)
            info = query(d, "lead", "status")
            target = info.target
            compatible = target and (mode ~= "lead3" or info.layout == "lead3")
        end

        local choices = {}
        local function add(id, title, sub)
            choices[#choices+1] = {id=id, title=title, subtitle=sub}
        end
        if not info then add("project", "打开已有项目", "按项目目录查找已绑定的 Lead") end
        if info and info.inflight then
            add("resolve", "核对上次投递", text(table.concat(info.inflight.tasks, " ")))
        else
            if compatible then add("resume", "重连并打开看板", reason or target.block_id) end
            if mode ~= "lead3" then
                if ctx.session_id and ctx.block_id and d.selectable ~= false then
                    add("current", "使用当前对话", "从对话目录识别 Git 项目")
                end
                add("existing", "选择已有对话", "可跨分组选择专用 Agent")
            end
            add("new", mode == "lead3" and "新建总控工作区" or "新建 Lead 对话", "选择项目、Agent 和分组")
            if mode ~= "lead3" and (not info or info.shared) then add("global", "使用全局 Lead", "仅授权选定的项目") end
            if target then add("unbind", "解除本项目绑定", "不关闭对话") end
        end
        add("view", "仅查看看板", "不绑定、不唤醒、不提供录入")
        if info and info.shared then add("forget", "移除全局候选", "已绑定项目不变") end
        local caption = info and (text(info.repo, 80) .. " · Lead " .. (labels[info.status] or "未知")) or "选择 Lead"
        local op = pick(d, caption, choices, 4)
        if not op then return end
        if op == "project" then
            local path = input(d, "打开已有项目", "本机 Git 仓库绝对路径")
            if not path then return end
            assert(path:sub(1,1)=="/", "请输入项目绝对路径")
            d.repo = path
            return enter(d, ctx, mode, manage)
        end
        if op == "resume" then return open(d, ctx, mode, info) end
        if op == "view" then return view(d, ctx, info) end
        if op == "resolve" then
            local answer = pick(d, "请先核对对话和草稿", {
                {id="cancel", title="取消，保持暂停"}, {id="received", title="确认已收到，不再重发"},
                {id="retry", title="确认未收到且已清空草稿，允许重试"}}, 5)
            if answer ~= "received" and answer ~= "retry" then return end
            info = query(d, "lead", "resolve", "--expect", info.generation,
                         "--confirm", info.inflight.id, "--outcome", answer)
            return open(d, ctx, "board3", info)
        end
        if op == "unbind" or op == "forget" then
            local answer = pick(d, caption, {{id="cancel",title="取消"},
                {id="yes",title=op=="unbind" and "确认解除本项目绑定" or "确认移除全局候选"}}, 4)
            if answer ~= "yes" then return end
            if op == "unbind" then return query(d, "lead", "unbind", "--expect", info.generation) end
            return query(d, "lead", "forget-global", "--confirm", info.shared.fingerprint)
        end

        local selected, args, description
        if op == "current" or op == "existing" then
            selected = conversation(d, ctx, op=="current")
            if not selected then return end
            args = {"bind", "--session-id", selected.session_id, "--lead-block", selected.block_id,
                    "--confirm", selected.fingerprint}
            if selected.repo then
                d.repo = selected.repo
                info = query(d, "lead", "status")
            else
                info = select_project(d, info)
                if not info then return end
                args[#args+1] = "--choose-repo"
            end
            d.repo = info.repo
        else
            info = select_project(d, info)
            if not info then return end
            d.repo = info.repo
            if op == "global" then
                selected = assert(info.shared, "请先绑定专用对话并将其设为全局候选")
                args = {"use-global", "--confirm", selected.fingerprint}
            elseif op == "new" then
                local agent = pick(d, "新建专用 Lead", {{id="codex",title="Codex"},
                    {id="claude",title="Claude Code"}, {id="agy",title="Antigravity CLI"}}, 5)
                if not agent then return end
                local sid, name = group(d, true)
                if not sid and not name then return end
                description = agent .. " · " .. text(sid or name)
                args = {"new", "--agent", agent, sid and "--session-id" or "--group", sid or name}
            else return end
        end
        assert(not info.inflight, "请先核对本项目上次投递")
        local branch = info.branch
        if not info.registered then
            branch = input(d, "首次初始化 · 确认目标分支", "本地分支", branch ~= "" and branch or "main")
            if not branch then return end
            args[#args+1] = "--register"
        end
        if selected then
            description = selected.agent .. " · " .. selected.block_id
            if selected.cwd then description = description .. " · " .. text(selected.cwd) end
        end
        local confirms = {
            {id="cancel", title="取消", subtitle="请确认对话专用、没有未发送的草稿"},
            {id="yes", title=(info.registered and "" or "初始化并") ..
                (info.target and "交接给 " or "绑定 ") .. description,
                subtitle="允许发送当前待处理 " .. tostring(info.pending) .. " 项及后续任务提醒"},
        }
        if op ~= "global" then
            confirms[#confirms+1] = {id="share", title="绑定并设为全局候选",
                subtitle="替换全局候选，其他项目仍需单独授权"}
        end
        local answer = pick(d, text(info.repo, 180) .. " → " .. text(branch), confirms, 6)
        if answer ~= "yes" and answer ~= "share" then return end
        if answer == "share" then args[#args+1] = "--share" end
        info = query(d, "lead", "--expect", info.generation, "--target-ref", branch, "--mode", mode, unpack(args))
        return open(d, ctx, mode, info)
    end
    return enter
end
