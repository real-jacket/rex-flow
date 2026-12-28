"""Resolve an explicit Rex conversation. Labels and the current focus are never identities."""

import os
from pathlib import Path
import shutil

from .config import state_root
from .models import digest
from .rex_bridge import RexError, _cwd, _entries
from .wrapper import trusted_path

AGENTS = ("agy", "codex", "claude")


def _id(value, prefix):
    if (not isinstance(value, str) or not value.startswith(prefix + ":")
            or len(value) <= len(prefix) + 1 or not value.isprintable() or " " in value):
        raise RexError(f"请指定完整 {prefix} ID")
    return value


def locate(bridge, sid, bid):
    _id(sid, "session")
    _id(bid, "block")
    view = bridge._api(sid, "session.view")
    matches = [(w, b) for w in _entries(view, "windows") for layer in _entries(w, "layers")
               for b in _entries(layer, "blocks") if b.get("block_id") == bid]
    if view.get("session_id") != sid or len(matches) != 1:
        raise RexError("目标窗格不在指定分组")
    win, block = matches[0]
    host = bridge.whoami().get("host_id")
    if not host or block.get("host_id") != host:
        raise RexError("仅能绑定本机对话")
    process = bridge.block_process(sid, bid).get("foreground") or {}
    if process.get("user_id") != os.getuid():
        raise RexError("无法确认前台进程归属")
    cwd = _cwd(process.get("cwd")).resolve()
    if not str(cwd).isprintable():
        raise RexError("目录含不可显示字符")
    focused = (not view.get("active_window_id") or not win.get("focused_block_id")
               or (view["active_window_id"] == win.get("window_id")
                   and win["focused_block_id"] == bid))
    return win, block, process, cwd, focused


def _agent(process):
    path = Path(process.get("path") or "")
    if not path.is_absolute() or not path.is_file():
        raise RexError("无法确认对话程序路径")
    actual = path.resolve()
    for agent in AGENTS:
        exe = shutil.which(agent, path=trusted_path())
        if exe and Path(exe).resolve() == actual:
            return agent
    # The Volta/npm launcher execs the platform binary instead of staying in front.
    if (actual.name == "codex" and "@openai" in actual.parts and "vendor" in actual.parts
            and any(actual.is_relative_to(base) for base in (
                Path.home() / ".volta", Path.home() / ".npm", Path("/opt/homebrew"), Path("/usr/local")))):
        return "codex"
    raise RexError("请选择专用的 agy、codex 或 claude 对话，不能绑定 Shell 或看板")


def selectable(process):
    try:
        _agent(process)
        return True
    except RexError:
        return False


def inspect(bridge, sid, bid):
    win, block, process, cwd, focused = locate(bridge, sid, bid)
    pid = process.get("pid")
    if (type(pid) is not int or pid <= 0 or cwd.is_relative_to(state_root())
            or str(win.get("label", "")).startswith("↪ ") or str(block.get("label", "")).startswith("↪ ")):
        raise RexError("不能绑定任务执行窗格")
    agent = _agent(process)
    target = dict(session_id=sid, block_id=bid, window_id=_id(win.get("window_id"), "window"),
                  host_id=block["host_id"], pid=pid, path=process["path"], agent=agent, cwd=str(cwd))
    records = _entries(bridge.block_status(sid, bid), "records")
    owned = [r for r in records if (r.get("owner") or {}).get("pid") == pid
             and (r.get("effective_app") or r.get("app")) == agent]
    record = owned[0] if len(owned) == 1 else {}
    stamp = record.get("updated_at")
    state = "waiting"
    if record.get("state") in ("working", "blocked") or focused:
        state = "busy"
    elif record.get("state") in ("idle", "done") and stamp:
        state = "online"
    return target, state, stamp


def check(bridge, target):
    actual, state, stamp = inspect(bridge, target["session_id"], target["block_id"])
    if actual != target:
        raise RexError("Lead 的进程、目录或窗格已变化，请重新确认")
    return state, stamp


def public(target):
    return {k: target[k] for k in ("agent", "session_id", "window_id", "block_id", "cwd")} | {
        "fingerprint": digest(target)}
