"""Resolve an explicit Rex conversation. Labels and the current focus are never identities."""

import os
from pathlib import Path
import re
import shutil

from .config import state_root
from .models import digest
from .rex_bridge import RexError, _cwd, _entries
from .wrapper import trusted_path

AGENTS = ("agy", "codex", "claude")
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")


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
    server = bridge.whoami()
    host = server.get("host_id")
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
    return win, block, process, cwd, focused, server.get("instance_id")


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


def _conversation(bridge, target, process):
    """Pin only an explicit thread UUID. Resume argv and env can contain secrets."""
    try:
        result = bridge.block_resume(target["session_id"], target["block_id"])
    except (OSError, RexError):
        return None  # A host without this API can still verify the original process.
    records = [r for r in _entries(result, "records") if r.get("chosen") is True]
    if len(records) != 1:
        return None
    record, agent = records[0], target["agent"]
    owner, argv = record.get("owner"), record.get("command")
    if (record.get("trusted") is not True or not isinstance(owner, dict)
            or owner.get("pid") != target["pid"] or owner.get("name") != process.get("name")
            or record.get("cwd") != target["cwd"]
            or not isinstance(argv, list) or len(argv) < 2 or not all(isinstance(a, str) for a in argv)
            or argv[0] not in (agent, target["path"])):
        return None
    flag = {"codex": "resume", "claude": "--resume", "agy": "--conversation"}[agent]
    if argv[1] == flag and len(argv) >= 3:
        thread, rest = argv[2], argv[3:]
    elif flag.startswith("--") and argv[1].startswith(flag + "="):
        thread, rest = argv[1].split("=", 1)[1], argv[2:]
    else:
        return None
    if (not _UUID.fullmatch(thread) or any(arg.split("=", 1)[0] in
            {"--resume", "--conversation", "--continue", "--last", "--fork-session",
             "--session-id", "-r", "-c", "resume"} for arg in rest)):
        return None
    return digest([agent, thread.lower()])


def _rotated_agy(process, bound, instance):
    """An agy update renames the live executable. Only follow a pinned process."""
    if (not bound or bound["agent"] != "agy" or not instance
            or instance != bound.get("instance_id") or process["pid"] != bound["pid"]):
        return False
    original = Path(bound["path"])
    live = Path(process.get("path") or "")
    if (original.name != "agy" or live.parent != original.parent
            or not re.fullmatch(r"agy\.[0-9]+\.old", live.name)
            or live.name != process.get("name") or live.is_symlink() or not live.is_file()):
        return False
    info = live.stat()
    return (info.st_uid in (0, os.getuid()) and not info.st_mode & 0o022 and os.access(live, os.X_OK)
            and _agent({"path": str(original)}) == "agy")


def inspect(bridge, sid, bid, *, after_paste=False, bound=None):
    win, block, process, cwd, focused, instance = locate(bridge, sid, bid)
    pid = process.get("pid")
    if (type(pid) is not int or pid <= 0 or cwd.is_relative_to(state_root())
            or str(win.get("label", "")).startswith("↪ ") or str(block.get("label", "")).startswith("↪ ")):
        raise RexError("不能绑定任务执行窗格")
    rotated = _rotated_agy(process, bound, instance)
    agent = "agy" if rotated else _agent(process)
    target = dict(session_id=sid, block_id=bid, window_id=_id(win.get("window_id"), "window"),
                  host_id=block["host_id"], pid=pid, path=bound["path"] if rotated else process["path"],
                  agent=agent, cwd=str(cwd))
    if isinstance(instance, str) and instance:
        target["instance_id"] = instance
        if thread := _conversation(bridge, target, process):
            target["conversation"] = thread
    records = _entries(bridge.block_status(sid, bid), "records")
    apps = {"agy", "antigravity"} if agent == "agy" else {agent}
    owned = [r for r in records if (r.get("owner") or {}).get("pid") == pid
             and (r.get("owner") or {}).get("name") == process.get("name")
             and (r.get("effective_app") or r.get("app")) in apps]
    record = owned[0] if len(owned) == 1 else {}
    stamp = record.get("updated_at")
    state = "waiting"
    if after_paste and (focused or record.get("state") == "blocked"):
        raise RexError("粘贴后 Lead 获得焦点或正在等待确认，未按 Enter")
    if record.get("state") in ("working", "blocked") or focused:
        state = "busy"
    elif record.get("state") in ("idle", "done") and stamp:
        state = "online"
    return target, state, stamp


def same_conversation(target, actual):
    # The same pane and executable can host a completely different chat.
    stable = {k: v for k, v in target.items() if k not in {"pid", "instance_id", "conversation"}}
    if stable != {k: v for k, v in actual.items() if k not in {"pid", "instance_id", "conversation"}}:
        return False
    if target.get("conversation"):
        return target["conversation"] == actual.get("conversation")
    # A late first report may only be learned from the already verified process.
    return (target["pid"] == actual["pid"] and
            ("instance_id" not in target or target["instance_id"] == actual.get("instance_id")))


def reconnect(bridge, target):
    actual, state, stamp = inspect(bridge, target["session_id"], target["block_id"], bound=target)
    if not same_conversation(target, actual):
        raise RexError("Lead 的进程、目录或窗格已变化，请重新确认")
    return actual, state, stamp


def check(bridge, target, *, after_paste=False):
    actual, state, stamp = inspect(bridge, target["session_id"], target["block_id"],
                                   after_paste=after_paste, bound=target)
    if actual != target:
        raise RexError("Lead 正在切换进程，请等候身份核对")
    return state, stamp


def public(target):
    return {k: target[k] for k in ("agent", "session_id", "window_id", "block_id", "cwd")} | {
        "fingerprint": digest(target)}
