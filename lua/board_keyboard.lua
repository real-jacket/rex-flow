-- One explicit board gesture. Never change device preferences or choose a
-- client by name, terminal dimensions, or the order of connected devices.
local bid = os.getenv("REX_BLOCK")
local mode = rex.args.mode
if not bid or bid ~= rex.block_id or (mode ~= "show" and mode ~= "hide") then return end

local function focused_owner()
    local v = rex.session.view{}
    if not v or v.session_id ~= rex.session_id or not v.active_window_id then return end
    for _, w in ipairs(v.windows or {}) do
        if w.window_id == v.active_window_id and w.focused_block_id == bid then
            for _, layer in ipairs(w.layers or {}) do
                for _, block in ipairs(layer.blocks or {}) do
                    if block.block_id == bid then return block.owner end
                end
            end
        end
    end
end

local owner = focused_owner()
if not owner then return end
local result = rex.call("client.inspect", {client_id=owner})
local client = result and result.client
if not client or client.client_id ~= owner or client.connection_state ~= "connected" or
   not client.info or client.info.kind ~= "app" or client.info.platform ~= "ios" then return end
local attached = false
for _, sid in ipairs(client.session_ids or {}) do
    if sid == rex.session_id then attached = true; break end
end
if not attached then return end

local action = "client.keyboard." .. mode
for _, item in ipairs(result.actions or {}) do
    if item.name == action and item.kind == "client" then
        -- The user may already have switched panes while we checked the app.
        if focused_owner() ~= owner then return end
        local reply = rex.call("client.perform", {
            client_id=owner, session_id=rex.session_id, block_id=bid,
            action=action, timeout_ms=500,
        })
        return reply and reply.performed_by == owner
    end
end
