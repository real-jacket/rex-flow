"""Non-autostarting Rex bridge. Never retry a creation request."""

import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys

from .config import state_root
from .models import digest


_FLOW = Path(__file__).resolve().parents[2] / "bin" / "rex-flow"
_PLUGIN = "io.github.real-jacket.rexflow"
_APP = "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
_SERVER = ("~/Library/Application Support/com.superlogical.rex/"
           "RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex")


class RexError(ValueError):
    """A request failed or Rex did not return a usable result."""


class PromptNotSent(RexError):
    """The input operation did not run, or Rex explicitly queued zero bytes."""


def find_rex_bin() -> str:
    for candidate in (os.getenv("REX_BIN"), "rex", _APP, _SERVER):
        if candidate and (found := shutil.which(os.path.expanduser(candidate))):
            return os.path.abspath(found)
    raise FileNotFoundError("找不到 Rex 可执行文件，请设置 REX_BIN")


def _target(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.startswith("-") or "\0" in value:
        raise RexError("需显式指定有效的 Rex 目标")
    return value


def _creation(reply: dict, resource: str) -> dict:
    # Both calls request a single block. Do not let an incomplete reply trigger a retry.
    blocks = reply.get("block_ids")
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise RexError("Rex 创建结果缺少唯一窗格 ID，请先核对现场")
    _target(blocks[0])
    _target(reply.get(resource))
    return reply


def _cwd(cwd) -> Path:
    # Rex silently falls back to the user's home directory on an invalid cwd.
    if not isinstance(cwd, (str, os.PathLike)):
        raise RexError("缺少有效的启动目录")
    path = Path(cwd)
    if not path.is_absolute() or not path.is_dir() or not os.access(path, os.X_OK):
        raise RexError("启动目录必须是可进入的绝对路径")
    return path


def _command(cwd, argv) -> tuple[str, list[str]]:
    path = _cwd(cwd)
    if (not isinstance(argv, (list, tuple)) or not argv or not argv[0]
            or not all(isinstance(arg, str) and "\0" not in arg for arg in argv)):
        raise RexError("需提供非空的 argv 命令列表")
    return str(path), list(argv)


def _workspace_layout(path, mode, state_dir, agent="agy", *, flavor=None):
    def pane(label, argv, **env):
        if state_dir is not None:
            env["REX_FLOW_STATE_DIR"] = state_dir
        # On macOS Rex 1.0.1 reports root's /usr/bin/login as the foreground
        # process with shell=none. The default launch exposes the actual argv
        # owner and cwd required for Lead verification and board actions.
        options = {"cwd": path, "command": argv, "env": env}
        if sys.platform != "darwin":
            options["shell"] = "none"
        return {"block": {"flavor": "com.superlogical.terminal.shell",
                          "label": label, "options": options}}

    def panel(label, name):
        # Rex does not restore REX_* variables. Keep the root in the exact
        # workspace command matched by the plugin, never in a shell string.
        return pane(label, [str(_FLOW), "--repo", path, "board", "--panel", name,
                            "--workspace-root", state_dir or str(state_root())])

    def split(direction, before, after, ratio=0.5):
        # Rex gives the ratio to 'before' (left for horizontal, top for vertical).
        return {"split": {"direction": direction, "ratio": ratio, "before": before, "after": after}}

    arch = panel("流程架构", "arch")
    tasks = panel("任务看板", "tasks")
    if mode == "view":
        if flavor:
            return {"block": {"label": "任务看板", "flavor": flavor, "options": {}}}
        return tasks
    if mode == "board3":
        top = split("horizontal", panel("任务录入", "composer"), arch, ratio=0.40)
        return split("vertical", top, tasks, ratio=0.43)

    from .wrapper import trusted_path

    if agent not in ("agy", "claude", "codex"):
        raise RexError("请选择 agy、claude 或 codex")
    executable = shutil.which(agent, path=trusted_path())
    if not executable:
        raise RexError(f"找不到可执行的 {agent}，无法启动 Lead 工作区")
    lead = pane("Lead 总控", [executable], REX_FLOW_ROLE="lead")
    if mode == "lead":
        return lead
    return split("horizontal", lead, split("vertical", arch, tasks))


def _revision(result):
    value = result.get("revision")
    if type(value) is not int or value < 0:
        raise RexError("Rex 未返回有效的会话版本，请先核对现场")
    return value


def _bounds(value) -> list:
    if isinstance(value, dict) and value.keys() == {"x", "y", "w", "h"}:
        value = [value[k] for k in ("x", "y", "w", "h")]
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or not all(type(n) in (int, float) and 0 <= n <= 1 for n in value)):
        raise RexError("浮层位置必须为 [x, y, w, h] 比例")
    x, y, w, h = value
    if not w or not h or x + w > 1 or y + h > 1:
        raise RexError("浮层须在窗口内且宽高大于零")
    return list(value)


def _entries(parent, key):
    items = parent.get(key)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _workspace_label(path, mode, flavor=None):
    state_dir = str(state_root()) if "REX_FLOW_STATE_DIR" in os.environ else None
    name = "".join(c for c in Path(path).name if c.isprintable())[:48]
    if flavor:
        return f"rex-flow · {name} · 只读 · {flavor.rsplit('_', 1)[1]}"
    return f"rex-flow {mode} · {name} · {digest([path, state_dir])[:12]}"


def _complete(window, mode, lead_block=None, *, flavor=None):
    blocks = [b for layer in _entries(window, "layers") for b in _entries(layer, "blocks")]
    expected = {"任务看板"} if mode == "view" else {
        "流程架构", "任务看板", "任务录入" if mode == "board3" else "Lead 总控"}
    return (len(blocks) == len(expected) and {b.get("label") for b in blocks} == expected
            and (not flavor or blocks[0].get("flavor") == flavor)
            and len({b.get("block_id") for b in blocks if b.get("block_id")}) == len(expected)
            and (not lead_block or any(b.get("block_id") == lead_block and b.get("label") == "Lead 总控"
                                       for b in blocks)))


def _other_visible(view: dict, window_id: str, layer_id: str) -> bool:
    """Only count panes in a different, visible layer of this same window."""
    for window in _entries(view, "windows"):
        if window.get("window_id") == window_id:
            layers = _entries(window, "layers")
            if not any(layer.get("layer_id") == layer_id for layer in layers):
                return False
            return any(layer.get("layer_id") and layer["layer_id"] != layer_id
                       and layer.get("state", "normal") == "normal"
                       and any(block.get("block_id") for block in _entries(layer, "blocks"))
                       for layer in layers)
    return False


class RexBridge:
    def __init__(self, runner=None, *, rex_bin=None, timeout=15):
        self.runner = runner
        self.rex_bin = os.fspath(rex_bin) if rex_bin is not None else None
        self.timeout = timeout

    def _run(self, *args: str, text=None):
        try:
            binary = self.rex_bin or find_rex_bin()
        except FileNotFoundError:
            if self.runner is None:
                raise
            binary = "rex"  # A stub can run on a machine without Rex.
        command = [binary, "--autostart=false", *args]
        try:
            result = (self.runner or subprocess.run)(
                command, capture_output=True, text=True, timeout=self.timeout, check=False,
                **({"stdin": subprocess.DEVNULL} if text is None else {"input": text}),
            )
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise RexError(f"Rex {args[0]} 请求未完成，请先核对现场") from exc
        if result.returncode:
            raise RexError(f"Rex {args[0]} 失败，退出码 {result.returncode}")
        return result.stdout

    def _json(self, *args: str) -> dict:
        output = self._run(*args)
        try:
            reply = json.loads(output)
        except (ValueError, TypeError) as exc:
            raise RexError("Rex 返回的 JSON 无效") from exc
        if not isinstance(reply, dict):
            raise RexError("Rex 未返回 JSON 对象")
        return reply

    def _api(self, session_id, method, **payload) -> dict:
        # 'api call -s' attaches to that session and supplies session_id.
        return self._json("api", "call", "-s", _target(session_id), method,
                          json.dumps(payload, ensure_ascii=False, allow_nan=False))

    def version(self) -> str:
        version = self._json("version", "--json").get("rex_version")
        if not isinstance(version, str) or not version.strip():
            raise RexError("Rex 未返回版本号")
        return version

    def whoami(self) -> dict:
        return self._json("whoami", "--json")

    def board_keyboard(self, visible: bool):
        """Best effort only. A missing client or denied action leaves manual input intact."""
        block = os.environ.get("REX_BLOCK", "")
        if not block.startswith("block:") or not os.environ.get("REX_SERVER"):
            return
        script = _FLOW.parents[1] / "lua" / "board_keyboard.lua"
        try:
            self._run("do", "-s", block, "-b", block, str(script), "mode=show" if visible else "mode=hide")
        except (RexError, OSError):
            pass

    def session_inspect(self, session_id) -> dict:
        return self._json("session", "inspect", _target(session_id), "--json")

    def block_exists(self, session_id, block_id) -> bool:
        sid, bid = _target(session_id), _target(block_id)
        view = self._api(sid, "session.view")
        actual = view.get("session_id")
        if not actual or (sid.startswith("session:") and actual != sid):
            return False
        return any(block.get("block_id") == bid
                   for window in _entries(view, "windows")
                   for layer in _entries(window, "layers")
                   for block in _entries(layer, "blocks"))

    def prompt_methods(self, session_id, block_id):
        sid, bid = _target(session_id), _target(block_id)
        info = self._json("block", "inspect", "-s", sid, bid, "--json")
        if info.get("session_id") != sid or (info.get("block") or {}).get("block_id") != bid:
            raise RexError("无法确认 Lead 窗格身份")
        return set((info.get("api") or {}).get("methods") or {})

    def has_draft(self, session_id, block_id):
        # Limit inspection to the live screen. Never log or persist terminal content.
        area = {"from": {"tag": "active", "x": 0, "y": 0}}
        result = self._json("block", "call", "-s", _target(session_id), "-b", _target(block_id),
                            "format", json.dumps(dict(format="text", area=area, trim=True, unwrap=True)))
        content = result.get("content")
        if not isinstance(content, str) or "id" in result:
            raise RexError("无法完整读取 Lead 输入区")
        lines = content.rstrip().splitlines()[-12:]
        for index in reversed(range(len(lines))):
            match = re.match(r"^\s*([>›❯])\s*(.*)$", lines[index])
            if not match:
                continue
            prompt, value = match.groups()
            if value.strip():
                return not (prompt == "›" and value.strip() == "Ask Codex to do anything")
            # A multiline draft can have an empty first line. Stop at the
            # composer's bottom border or the blank line above the status bar.
            for line in lines[index + 1:]:
                if not line.strip() or line.lstrip().startswith(("──", "━━", "? for shortcuts")):
                    break
                return True
            return False
        return False

    def send_prompt(self, session_id, block_id, text, *, submit=True, guard=None,
                    enter_guard=None, atomic=False) -> dict:
        try:
            sid, bid = _target(session_id), _target(block_id)
            if not isinstance(text, str) or not text.strip() or "\0" in text:
                raise RexError("唤醒文本不能为空或包含 NUL")
            if not self.block_exists(sid, bid):
                raise RexError("目标窗格不存在于指定会话")
            if guard:
                guard()
        except (ValueError, OSError) as exc:
            raise PromptNotSent(str(exc)) from exc

        if atomic and submit:
            # One write eliminates the paste/Enter race. Never fall back after
            # attempting input: a lost response can still mean it was queued.
            payload = {"parts": [{"paste": text}, {"key": "enter"}]}
            output = self._run("block", "call", "-s", sid, "-b", bid, "input", "-",
                               text=json.dumps(payload, ensure_ascii=False))
            try:
                reply = json.loads(output)
            except ValueError as exc:
                raise RexError("Rex input 回执无效") from exc
            count = reply.get("bytes_written") if isinstance(reply, dict) else None
            if type(count) is int and count == 0:
                raise PromptNotSent("Rex input 未写入任何字节")
            if type(count) is not int or count < len(text.encode()) + 1:
                raise RexError("Rex input 未确认完整写入")
        else:
            self._run("send", "-s", sid, "-b", bid, text=text)
            if submit:
                check = enter_guard or guard
                if check:
                    check()
                self._run("send-key", "-s", sid, "-b", bid, "enter")
        return {"session_id": sid, "block_id": bid, "submitted": bool(submit), "chars": len(text)}

    def new_window(self, session_id, label, cwd, argv, focus=False) -> dict:
        path, command = _command(cwd, argv)
        # 'window new' names the tab. 'run --label' only labels the pane.
        created = self._json("window", "new", "-s", _target(session_id), "-c", path,
                             "--shell=none", f"--focus={str(focus).lower()}", "--json",
                             _target(label), "--", *command)
        return _creation(created, "window_id")

    def _view_flavor(self, board_key):
        """Check the live server's exact project registration before creating a tab."""
        if not board_key:
            return None
        flavor = f"{_PLUGIN}.board_{board_key}"
        try:
            types = self._json("block", "types", "--json")
        except RexError:
            return None
        for creator in _entries(types, "creators"):
            if creator.get("plugin") == _PLUGIN and creator.get("name") == _PLUGIN:
                if any(item.get("flavor") == flavor and isinstance(item.get("ui"), list)
                       and "terminal" in item["ui"]
                       for item in _entries(creator, "flavors")):
                    return flavor
        return None

    def create_tab(self, session_id, group, repo, mode, key, agent=None, *, board_key=None):
        """Create exactly one Lead or read-only tab, optionally as a group's first window."""
        if mode not in ("lead", "lead3", "view") or bool(session_id) == bool(group):
            raise RexError("请选择现有分组或新分组")
        path = str(_cwd(repo).resolve())
        flavor = self._view_flavor(board_key) if mode == "view" else None
        layout = _workspace_layout(path, mode, str(state_root()), agent, flavor=flavor)
        label = _workspace_label(path, "view", flavor) if mode == "view" else "Lead · " + Path(path).name[:64]
        window = dict(window_label=label, layout=layout)
        if session_id:
            sid = _target(session_id)
            if not sid.startswith("session:") or not sid[8:] or not sid.isprintable() or " " in sid:
                raise RexError("请选择完整分组 ID")
            result = self._api(sid, "session.new_window", **window, focus=False,
                               idempotency_key=key)
        else:
            if not group.strip() or not group.isprintable() or len(group) > 128:
                raise RexError("分组名无效")
            payload = dict(label=group, initial_windows=[window], idempotency_key=key)
            reply = self._json("api", "call", "session.create", json.dumps(payload, ensure_ascii=False))
            sid = _target(reply.get("session_id"))
            windows = _entries(reply, "initial_windows")
            if len(windows) != 1:
                raise RexError("分组创建结果不明，请先核对现场")
            result = windows[0]
        blocks = result.get("block_ids")
        count = 3 if mode == "lead3" else 1
        if (not isinstance(blocks, list) or len(blocks) != count
                or len({_target(b) for b in blocks}) != count):
            raise RexError("窗格创建结果不明，请先核对现场")
        return dict(session_id=sid, window_id=_target(result.get("window_id")), block_ids=blocks)

    def focus_lead(self, target):
        sid, wid = target["session_id"], target["window_id"]
        view = self._api(sid, "session.view")
        if view.get("session_id") != sid or not any(
                w.get("window_id") == wid and _complete(w, "lead3", target["block_id"])
                for w in _entries(view, "windows")):
            raise RexError("总控窗格不完整，请打开任务看板或重新配置总控工作区")
        self._api(sid, "session.focus_window", window_id=wid)
        return dict(session_id=sid, window_id=wid, mode="lead3")

    def open_workspace(self, session_id, repo, mode="board3", *, board_key=None) -> dict:
        """Focus the matching tab, or create its entire three-pane layout once."""
        if mode not in ("board3", "lead3", "view"):
            raise RexError("工作区模式必须为 board3 或 lead3")
        if not _target(session_id).isprintable():
            raise RexError("需显式指定有效的 Rex 会话")
        path = str(_cwd(repo).resolve())
        state_dir = str(state_root()) if "REX_FLOW_STATE_DIR" in os.environ else None
        flavor = self._view_flavor(board_key) if mode == "view" else None
        label = _workspace_label(path, mode, flavor)

        view = self._api(session_id, "session.view")
        revision = _revision(view)
        # Pin an explicit selector (including a label) to its resolved session.
        sid = _target(view.get("session_id"))
        if session_id.startswith("session:") and sid != session_id:
            raise RexError("Rex 返回的会话与目标不符")
        windows = view.get("windows")
        if windows is None:
            windows = []
        if not isinstance(windows, list) or any(not isinstance(w, dict) for w in windows):
            raise RexError("Rex 返回的窗口列表无效")
        result = {"session_id": sid, "mode": mode, "window_label": label}
        count = 1 if mode == "view" else 3
        for window in windows:
            if window.get("label") == label and _complete(window, mode, flavor=flavor):
                wid = _target(window.get("window_id"))
                focused = self._api(sid, "session.focus_window", window_id=wid)
                return dict(result, window_id=wid, revision=_revision(focused), created=False)

        # Concurrent clients observing the same view share one creation. A later
        # deliberate close advances the revision and permits a fresh workspace.
        key = "rex-flow/workspace/" + digest([sid, label, revision])
        created = self._api(sid, "session.new_window", window_label=label, focus=True,
                            idempotency_key=key, layout=_workspace_layout(path, mode, state_dir, flavor=flavor))
        blocks = created.get("block_ids")
        if not isinstance(blocks, list) or len(blocks) != count or len({_target(b) for b in blocks}) != count:
            raise RexError("Rex 创建结果缺少独立窗格 ID，请先核对现场")
        return dict(result, window_id=_target(created.get("window_id")), block_ids=blocks,
                    revision=_revision(created), created=True)

    def new_layer(self, session_id, window_id, bounds, label, cwd, argv, minimize=False) -> dict:
        path, command = _command(cwd, argv)
        block = {"flavor": "com.superlogical.terminal.shell", "label": label,
                 "options": {"shell": "none", "cwd": path, "command": command}}
        created = self._api(session_id, "session.new_layer", window_id=_target(window_id),
                            bounds=_bounds(bounds), layout={"block": block}, focus=False)
        _creation(created, "layer_id")
        if minimize:
            try:
                layer_id = created["layer_id"]
                if _other_visible(self._api(session_id, "session.view"), window_id, layer_id):
                    self._api(session_id, "session.set_layer_state", layer_id=layer_id,
                              state="minimized")
            except (RexError, OSError):
                # A pane may have closed since the snapshot. Keep the creation IDs.
                pass
        return created

    def set_block_label(self, session_id, block_id, label) -> dict:
        return self._api(session_id, "session.set_block_label", block_id=_target(block_id), label=label)

    def block_process(self, session_id, block_id) -> dict:
        return self._json("block", "call", "-s", _target(session_id), "-b", _target(block_id), "process")

    def block_status(self, session_id, block_id) -> dict:
        return self._json("block", "call", "-s", _target(session_id), "-b", _target(block_id),
                          "program_status")

    def block_resume(self, session_id, block_id) -> dict:
        return self._json("block", "call", "-s", _target(session_id), "-b", _target(block_id),
                          "program_resume_records")

    def close_block(self, session_id, block_id) -> dict:
        return self._api(session_id, "block.close", block_id=_target(block_id))

    def close_window(self, session_id, window_id) -> dict:
        return self._api(session_id, "session.close_window", window_id=_target(window_id))


# The default bridge discovers Rex only on invocation, never at import time.
_default = RexBridge()
version = _default.version
whoami = _default.whoami
session_inspect = _default.session_inspect
new_window = _default.new_window
open_workspace = _default.open_workspace
new_layer = _default.new_layer
set_block_label = _default.set_block_label
block_exists = _default.block_exists
send_prompt = _default.send_prompt
block_process = _default.block_process
block_status = _default.block_status
close_block = _default.close_block
close_window = _default.close_window
