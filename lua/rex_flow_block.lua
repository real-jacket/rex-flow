-- Rex Server 1.1 preview. Only the host module chooses the executable and project.
local M = {}
local text, style = rex.text, rex.tui.style
local accent = style{fg="#38BDF8", bold=true}
local muted = style{fg="#94A3B8"}
local line = style{fg="#52647A"}
local amber = style{fg="#E7B65A"}
local red = style{fg="#FF8080", bold=true}
local green = style{fg="#56C990"}
local selected = style{fg="#F1F5F9", bg="#1E364D"}
local tabs = {"全部", "需处理", "待确认", "已合入"}

local function status(task)
    local state = task.state
    if state == "merged" then return green("✓ " .. task.label) end
    if state == "blocked" or state == "failed" then return red("▲ " .. task.label) end
    if task.attention then return amber("! " .. task.label) end
    if state == "cancelled" then return muted("○ " .. task.label) end
    return "· " .. task.label
end

local function select_row(c, index)
    c.index = math.max(1, math.min(index, #c.rows))
    local row = c.rows[c.index]
    c.selected = row and row.id
    c.offset = 0
end

local function filter(c, delta)
    if not c.data or c.detail then return end
    c.tab = ((c.tab or 1) - 1 + delta) % #tabs + 1
    c.rows = c.groups[c.tab]
    for i, task in ipairs(c.rows) do
        if task.id == c.selected then return select_row(c, i) end
    end
    select_row(c, 1)
end

local function fit(s, width)
    if text.width(s) <= width then return s end
    return text.truncate(s, width - 1) .. "…"
end

local function box(f, x, y, width, height, label, focus)
    local edge = focus and accent or line
    local bar = string.rep("─", width - 2)
    f:print(x, y, edge("╭" .. bar .. "╮"))
    f:print(x + 2, y, (focus and accent or muted)(" " .. label .. " "))
    for i = 1, height - 2 do
        f:print(x, y + i, edge("│"))
        f:print(x + width - 1, y + i, edge("│"))
    end
    f:print(x, y + height - 1, edge("╰" .. bar .. "╯"))
end

local function details(c, f, x, y, width, height)
    local task = c.by_id[c.selected]
    local outside = task and c.detail and not c.index
    box(f, x, y, width, height, outside and "详情 · 已移出当前筛选" or "详情", c.detail)
    x, y, width = x + 2, y + 1, width - 4
    if not task then
        f:print(x, y, muted(c.detail and "任务已移出快照，请返回列表" or "暂无选中任务"))
        return
    end
    f:print(x, y, accent(task.id .. "  "), status(task))
    f:print(x, y + 1, muted(task.time))
    local lines = {}
    for _, value in ipairs({task.title, task.reason, task.brief}) do
        if value ~= "" then
            if #lines > 0 then table.insert(lines, "") end
            for _, s in ipairs(text.wrap(value, width)) do table.insert(lines, s) end
        end
    end
    local size = height - 5
    c.offset = math.min(c.offset, math.max(0, #lines - size))
    for i = 1, math.min(size, #lines) do f:print(x, y + 2 + i, lines[c.offset + i]) end
    if #lines > size then
        local hint = c.detail and " ↑↓ 滚动 " or " Enter 展开 "
        f:print(x + width - text.width(hint), y + height - 2, muted(hint))
    end
end

local function rows(c, f, width, height)
    local compact = width < 64
    local step = compact and 2 or 1
    box(f, 1, 4, width, height, "任务", not c.detail)
    if #c.rows == 0 then return f:print(3, 5, muted("当前筛选没有任务")) end
    local size = math.floor((height - 2) / step)
    local first = math.max(1, math.min((c.index or 1) - math.floor(size / 2), #c.rows - size + 1))
    for i = first, math.min(#c.rows, first + size - 1) do
        local t, y = c.rows[i], 5 + (i - first) * step
        local active = i == c.index
        local id = (active and "› " or "  ") .. t.id
        f:print(2, y, (active and accent or muted)(id))
        local column = 5 + math.max(5, #t.id)
        f:print(column, y, status(t))
        f:print(width - 6, y, muted(t.time:sub(12, 16)))
        local x = compact and 4 or column + 12
        local limit = width - x - (compact and 1 or 7)
        local title = fit(t.title, limit)
        f:print(x, compact and y + 1 or y, active and selected(text.pad(title, limit)) or title)
    end
    if #c.rows > size then
        local pos = " " .. (c.index or "–") .. "/" .. #c.rows .. " "
        f:print(width - text.width(pos) - 1, height + 3, muted(pos))
    end
end

local function draw(self, f)
    local c, w, h = self.cache, f.width, f.height
    if w < 40 or h < 12 then return f:print(1, 1, amber("请放大至 40×12")) end
    if not c.data then return f:print(2, 1, amber(c.error or "正在读取任务…")) end
    local d = c.data
    local note = d.total > #d.tasks and ("最近 " .. #d.tasks .. "/" .. d.total) or ("#" .. d.seq)
    note = "只读 · " .. note
    f:print(2, 1, accent(fit(d.project .. " / " .. d.branch, w - text.width(note) - 4)))
    f:print(w - text.width(note), 1, muted(note))
    local x = 2
    for i, name in ipairs(tabs) do
        if w < 52 and i == 2 then name = "关注" end
        local label = (i == c.tab and "› " or "") .. name .. " " .. #c.groups[i]
        f:print(x, 3, (i == c.tab and accent or muted)(label))
        x = x + text.width(label) + (w < 52 and 1 or 3)
    end
    local split = w >= 108
    local left = split and math.max(64, math.floor(w * 0.56)) or w
    if split or not c.detail then rows(c, f, left, h - 4) end
    if split then details(c, f, left + 2, 4, w - left - 1, h - 4)
    elseif c.detail then details(c, f, 1, 4, w, h - 4) end
    local help = c.detail and "↑↓ 滚动   Esc 返回列表   r 刷新" or "↑↓ 选择  ←→ 筛选  Enter 详情  r 刷新"
    f:print(2, h, muted(help))
end

function M.setup(opts)
    local bin, repo = opts.bin, opts.repo
    assert(bin:sub(1,1) == "/" and repo:sub(1,1) == "/", "请指定 CLI 和项目的绝对路径")
    local function query(command, flag)
        local r = rex.exec({bin, "--repo", repo, command, flag}, {cwd="/", timeout=4})
        if r and r.ok and not r.timed_out then return rex.json.decode(r.stdout) end
    end
    local id = assert(query("status", "--board-identity"), "请检查项目注册与读取权限")
    assert(#id.key == 16 and id.key:match("^%x+$"), "无效的看板项目身份")
    local function refresh(self)
        local c = self.cache
        if c.busy then return end
        c.busy = true
        local ok, d = pcall(query, "board", "--json")
        c.busy = false
        -- The render callback does no I/O. Never persist task content in self.state.
        if not ok or type(d) ~= "table" or type(d.tasks) ~= "table" or d.key ~= id.key then
            c.data, c.rows, c.by_id, c.groups = nil, nil, nil, nil
            c.error = "读取失败，请检查项目与权限 · r 重试"
            return
        end
        c.data, c.groups, c.by_id = d, {d.tasks, {}, {}, {}}, {}
        for _, t in ipairs(d.tasks) do
            local tab = t.state == "merged" and 4 or t.state == "ready_to_merge" and 3 or t.attention and 2
            if tab then table.insert(c.groups[tab], t) end
            c.by_id[t.id] = t
        end
        -- A detail can leave its filter while open. Keep its ID and scroll position.
        if c.detail then
            c.rows = c.groups[c.tab]
            c.index = nil
            for i, t in ipairs(c.rows) do if t.id == c.selected then c.index = i end end
        else filter(c, 0) end
    end
    local function move(delta)
        return function(self)
            local c = self.cache
            if not c.data then return end
            if c.detail then c.offset = math.max(0, c.offset + delta)
            else select_row(c, c.index + delta) end
        end
    end
    rex.block_type{
        name="io.github.real-jacket.rexflow.board_" .. id.key, title="rex-flow · 只读任务", options={},
        create=function(self)
            refresh(self)
            self:every(5, function(block)
                refresh(block)
                block:redraw()
            end)
        end,
        draw=draw,
        methods={
            refresh={title="刷新", keys="r", run=refresh},
            previous={title="上一项", keys={"up", "k"}, run=move(-1)},
            next={title="下一项", keys={"down", "j"}, run=move(1)},
            left={title="上一组", keys="left", run=function(self) filter(self.cache, -1) end},
            right={title="下一组", keys="right", run=function(self) filter(self.cache, 1) end},
            details={title="查看详情", keys="enter", run=function(self)
                local c = self.cache
                if c.rows and c.selected and not c.detail then c.detail, c.offset = true, 0 end
            end},
            back={title="返回列表", keys="esc", run=function(self)
                self.cache.detail = false
                filter(self.cache, 0)
            end},
        },
    }
end

return M
