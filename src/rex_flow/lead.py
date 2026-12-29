"""Human-confirmed, project-scoped Lead bindings and their single background listener."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from . import config, git_ops, lead_target, watcher
from .db import Database
from .models import ROLE_PERMISSIONS, authorize, digest
from .rex_bridge import PromptNotSent, RexBridge, RexError, _FLOW, _complete

LABELS = {"unbound": "未绑定", "offline": "离线", "busy": "忙碌", "online": "在线",
          "waiting": "待就绪", "uncertain": "待核对"}
_EVENTS = set(watcher.DEFAULT_EVENTS.split(","))
_TTL = 15


def _read(path):
    config._check_private(path, directory=False)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("无效的 Lead 状态文件")
    return data


def _write(path, data):
    config._check_private(path, directory=False)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def binding(directory):
    return _read(directory / "lead.json")


def check_origin(directory, role, command):
    """Existing conversations keep their environment, including a missing role."""
    block = os.getenv("REX_BLOCK")
    if not block and role != "lead":
        return
    state = binding(directory)
    if not state:
        return
    current = (state.get("target") or {}).get("block_id")
    if block and block in state.get("retired", []):
        raise PermissionError("当前窗格已不是该项目的 Lead，请先核对绑定")
    if role == "lead" and (not current or current != block):
        raise PermissionError("当前窗格未获该项目的 Lead 授权")
    if block and block == current and command not in ROLE_PERMISSIONS["lead"]:
        raise PermissionError("Lead 窗格不能执行人工操作")


def _global():
    root = config.state_root()
    config._check_private(root, directory=True)
    return _read(root / "global-lead.json").get("target")


def _conversation_repo(target):
    try:
        return str(git_ops.main_worktree(target["cwd"]))
    except git_ops.GitError:
        # A dedicated conversation started outside Git has no implicit project.
        # Do not turn an unreadable/broken checkout into a cross-project grant.
        path = Path(target["cwd"])
        if any((base / ".git").exists() for base in (path, *path.parents)):
            raise
        return None


def status(state):
    if not state.get("target"):
        return "unbound"
    if state.get("inflight"):
        return "uncertain"
    if not 0 <= time.time() - state.get("heartbeat", 0) < _TTL:
        return "offline"
    return state.get("status", "offline")


def badge(directory):
    try:
        return LABELS[status(binding(directory))]
    except (ValueError, OSError, TypeError, KeyError):
        return "离线"


def _pending(db):
    return [r[0] for r in db.conn.execute(
        "SELECT task_id FROM tasks WHERE state IN ('queued','ready_to_merge','blocked','stalled') ORDER BY rowid")]


def project(repo):
    if not Path(repo).is_absolute():
        raise ValueError("请输入项目绝对路径")
    main = git_ops.main_worktree(repo)
    directory = config.project_dir(main)
    if not str(main).isprintable():
        raise ValueError("项目路径含不可显示字符")
    registered = (directory / "config.json").exists()
    if registered:
        with Database(main, readonly=True) as db:
            branch = db.config["target_ref"].removeprefix("refs/heads/")
            count = len(_pending(db))
    else:
        try:
            branch = git_ops.git(main, "symbolic-ref", "--short", "HEAD")
        except git_ops.GitError:
            branch = ""
        count = 0
    state = binding(directory)
    target, shared = state.get("target"), _global()
    health = status(state)
    running = bool(target) and _running(directory)
    if health in ("online", "waiting", "busy") and not running:
        health = "offline"
    return dict(repo=str(main), branch=branch, registered=registered, pending=count,
                generation=state.get("generation", "none"), status=health,
                target=lead_target.public(target) if target else None, scope=state.get("scope"),
                shared=lead_target.public(shared) if shared else None, layout=state.get("layout"),
                listener_running=running, last_listener_error=state.get("last_listener_error"),
                inflight=state.get("inflight"), last_delivery_error=state.get("last_delivery_error"))


def _save(db, state):
    _write(db.directory / "lead.json", state)


def _match(db, state):
    if (state["repo"] != str(db.repo) or state["branch"] != db.config["target_ref"]
            or state["root"] != str(db.directory.parent)):
        raise RexError("项目身份已变更，请重新绑定 Lead")


def _accept(db, old, target, scope, layout):
    if old.get("inflight"):
        raise RexError("上次发送结果未知，请先核对对话")
    if (old.get("target") and lead_target.same_conversation(old["target"], target)
            and old.get("branch") == db.config["target_ref"]):
        # Changing sharing preferences must not wake the same Lead a second time.
        _match(db, old)
        state = dict(old, scope=scope, target=target)
    else:
        # Snapshot and watermark come from the same SQLite transaction. A task
        # committed after this point is a new event, including during startup.
        with db.transaction():
            last = db.conn.execute("SELECT coalesce(max(seq),0) FROM events WHERE project_id=?",
                                   (db.project_id,)).fetchone()[0]
            pending = _pending(db)
        state = dict(target=target, scope=scope, layout=layout, repo=str(db.repo),
                     root=str(db.directory.parent), branch=db.config["target_ref"],
                     last_seq=last, pending=pending)
    previous = set(old.get("retired", []))
    if old.get("target"):
        previous.add(old["target"]["block_id"])
    previous.discard(target["block_id"])
    state.update(generation=uuid4().hex, heartbeat=0, status="offline", retired=sorted(previous))
    _save(db, state)
    return state


def _delivery_key(target):
    # A late first resume report must not invalidate the last idle receipt or
    # bypass a pre-upgrade inflight marker shared by multiple projects.
    return digest({k: v for k, v in target.items() if k not in ("instance_id", "conversation")})


def _deliver(db, state, bridge, last, items, stop):
    target = state["target"]
    key = _delivery_key(target)
    # Different projects may explicitly share this conversation. A second paste
    # must wait for a new idle report, even across a listener restart.
    root = db.directory.parent
    marker = root / f"lead-{key}.json"
    with watcher.exclusive(root / f"lead-{key}.lock", wait=True):
        health, stamp = lead_target.check(bridge, target)
        previous = _read(marker)
        if health != "online" or previous.get("stamp") == stamp or previous.get("inflight"):
            return "waiting" if health == "waiting" else "busy"

        sid, bid = target["session_id"], target["block_id"]
        if (config.load_config(db.repo)["target_ref"] != state["branch"]
                or not all(str(p).isprintable() for p in (_FLOW, root, db.repo))
                or len(str(root)) + len(str(db.repo)) > 1024):
            raise RexError("项目路径或目标已变化，请核对绑定")
        prompt = watcher._prompt(db.repo, items).splitlines()
        prompt[1] = ("使用 REX_FLOW_ROLE=lead REX_FLOW_STATE_DIR=" + shlex.quote(str(root))
                     + " " + shlex.quote(str(_FLOW)) + " --repo " + shlex.quote(str(db.repo)) + "，派发分组 "
                     + watcher._clean(sid, 96) + "。不得自行批准设计、验收或合入。")
        flight = dict(id=uuid4().hex, last_seq=last, tasks=[t["task_id"] for t, _ in items],
                      stage="preflight", started_at=time.time())

        def guard():
            if stop.is_set() or lead_target.check(bridge, target) != ("online", stamp):
                raise RexError("发送前 Lead 不再空闲、状态已变化或监听正在停止")
            if "format" in methods and bridge.has_draft(sid, bid):
                raise RexError("Lead 输入区有未提交草稿，等待清空")
            if stop.is_set():
                raise RexError("监听正在停止")
            # Arm both records only after all read-only checks, just before writing.
            flight["stage"] = "input" if atomic else "paste"
            state["inflight"] = flight
            _save(db, state)
            _write(marker, dict(inflight=flight["id"], stamp=stamp))

        def enter_guard():
            # Legacy Rex: the paste itself may have changed updated_at or
            # switched the agent to working. Still pin the exact process.
            flight["stage"] = "before_enter"
            _save(db, state)
            lead_target.check(bridge, target, after_paste=True)
            if stop.is_set():
                raise RexError("粘贴后监听正在停止，未按 Enter")
            flight["stage"] = "enter"

        try:
            methods = bridge.prompt_methods(sid, bid)
            atomic = "input" in methods
            reply = bridge.send_prompt(sid, bid, " ".join(prompt), submit=True, guard=guard,
                                       enter_guard=enter_guard, atomic=atomic)
            if not reply or reply.get("submitted") is not True:
                flight["stage"] = "receipt"
                raise RexError("Rex 未确认提交")
            _write(marker, dict(stamp=stamp))
        except (ValueError, OSError) as exc:
            flight.update(reason=watcher._clean(exc, 200), failed_at=time.time())
            state["last_delivery_error"] = flight
            if isinstance(exc, PromptNotSent) or flight["stage"] == "preflight":
                # No input reached Rex. Keep the cursor and the previous idle
                # receipt so the next tick can retry without a manual resolve.
                if state.pop("inflight", None):
                    _write(marker, previous)
                return "waiting"
            state["inflight"] = flight
            return "uncertain"
        state.pop("inflight", None)
        state.pop("last_delivery_error", None)
        state.update(last_seq=last, pending=[])
        return "busy"


def _tick(db, bridge, stop, *, debounce=3):
    before = binding(db.directory)
    if not before.get("target") or before.get("inflight"):
        return False
    _match(db, before)
    cursor = before["last_seq"]
    last, _, matches = watcher._batch(db, cursor, _EVENTS, debounce, 0, stop)
    with watcher.exclusive(db.directory / "lead.lock", wait=True):
        state = binding(db.directory)
        if stop.is_set() or state.get("generation") != before["generation"]:
            return True
        for tid in state["pending"]:
            current = db.task(tid)["state"]
            if current == "queued" or current in _EVENTS:
                trigger = "created" if current == "queued" else current
                matches[tid, trigger] = None
        batch = watcher._current_items(db, matches)
        try:
            actual, health, _ = lead_target.reconnect(bridge, state["target"])
            if _delivery_key(actual) != _delivery_key(state["target"]):
                marker = db.directory.parent / ("lead-" + _delivery_key(state["target"]) + ".json")
                with watcher.exclusive(marker.with_suffix(".lock"), wait=True):
                    if _read(marker).get("inflight"):
                        raise RexError("共享对话上次投递待核对")
            state["target"] = actual
            if batch:
                health = _deliver(db, state, bridge, last, batch, stop)
            else:
                state.update(last_seq=last, pending=[])
        except (ValueError, OSError) as exc:
            # Never erase a durable inflight record after an ambiguous request.
            state = binding(db.directory)
            state["last_listener_error"] = dict(reason=watcher._clean(exc, 200), failed_at=time.time())
            health = "offline"
        state.update(status=health, heartbeat=time.time())
        _save(db, state)
        return health != "offline" and not state.get("inflight")


def listen(db, bridge):
    with watcher.exclusive(db.directory / "listener.lock"), watcher._stop_signals() as stop:
        while not stop.is_set():
            if not _tick(db, bridge, stop):
                state = binding(db.directory)
                if not state.get("target"):
                    return {"stopped": True, "reason": "unbound"}
                if state.get("inflight"):
                    return {"stopped": True, "reason": "uncertain"}
                # Offline is not a receipt. Keep the lock and cursor, then
                # revalidate the complete binding before attempting any input.
            stop.wait(2)
    return {"stopped": True, "reason": "signal"}


def _running(directory):
    if not (directory / "listener.lock").exists():
        return False
    try:
        with watcher.exclusive(directory / "listener.lock"):
            return False
    except BlockingIOError:
        return True


def _ensure(db, state, bridge, *, external=False):
    _match(db, state)
    lead_target.reconnect(bridge, state["target"])
    deadline = time.monotonic() + 6
    child = None
    while time.monotonic() < deadline:
        current = binding(db.directory)
        if current.get("generation") != state["generation"]:
            raise RexError("Lead 已交接，请查看管理 Lead")
        if _running(db.directory):
            if status(current) in ("online", "busy", "waiting"):
                return
        elif current.get("inflight"):
            raise RexError("投递待核对，请查看管理 Lead")
        elif external:
            pass
        elif child is None:
            child = subprocess.Popen(
                [sys.executable, "-I", "-B", str(_FLOW), "--repo", str(db.repo), "lead", "listen",
                 "--expect", state["generation"]],
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, cwd=str(_FLOW.parent), close_fds=True)
        elif child.poll() is not None:
            break
        time.sleep(0.08)
    raise RexError("未确认监听就绪，请通过管理 Lead 检查对话后重连")


def recover_listener(repo, directory, bridge=None):
    """Only a managed workspace's own architecture pane may repair a listener."""
    authorize("lead")
    bid = os.environ.get("REX_BLOCK", "")
    if not bid.startswith("block:") or not os.environ.get("REX_SERVER"):
        return False
    state = binding(directory)
    target = state.get("target")
    if not target or state.get("inflight") or _running(directory):
        return False
    bridge = bridge or RexBridge(timeout=2)
    sid = target["session_id"]
    win, block, process, cwd, _, _ = lead_target.locate(bridge, sid, bid)
    if (block.get("label") != "流程架构" or process.get("pid") != os.getpid()
            or cwd != Path(repo) or block["host_id"] != target["host_id"]):
        return False
    board = _complete(win, "board3")
    lead = (state.get("layout") == "lead3" and win["window_id"] == target["window_id"]
            and _complete(win, "lead3", target["block_id"]))
    if not (board or lead):
        return False
    # Multiple workspaces can be restored together. Serialize startup, then
    # let the existing lifetime lock arbitrate against explicit opens.
    with watcher.exclusive(directory / "reconnect.lock"), Database(repo, readonly=True) as db:
        if db.directory != directory or _running(directory):
            return False
        _ensure(db, state, bridge)
        return True


def _create(db, args, bridge):
    mode = "lead3" if args.mode == "lead3" else "lead"
    key = "rex-flow/lead/" + digest([str(db.directory), args.expect, args.agent,
                                     args.session_id, args.group, mode])
    tab = bridge.create_tab(args.session_id, args.group, db.repo, mode, key, args.agent)
    deadline = time.monotonic() + 3
    while True:
        try:
            target, _, _ = lead_target.inspect(bridge, tab["session_id"], tab["block_ids"][0])
            if (target["agent"] == args.agent and target["cwd"] == str(db.repo)
                    and target["window_id"] == tab["window_id"]):
                return target
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise RexError("已创建对话但启动未确认，请完成登录或信任提示后选「已有对话」，勿重复新建")
        time.sleep(0.15)


def _change(db, args, bridge):
    with watcher.exclusive(db.directory / "lead.lock"):
        old = binding(db.directory)
        if args.expect != old.get("generation", "none"):
            raise RexError("绑定已变化，请重新核对")
        if args.operation == "resolve":
            flight = old.get("inflight")
            if not flight or args.confirm != flight["id"] or not args.outcome:
                raise RexError("请核对本次投递及任务 ID")
            marker = db.directory.parent / ("lead-" + _delivery_key(old["target"]) + ".json")
            with watcher.exclusive(marker.with_suffix(".lock")):
                receipt = _read(marker)
                if receipt.get("inflight") == flight["id"]:
                    _write(marker, {"stamp": receipt.get("stamp")} if args.outcome == "received" else {})
                if args.outcome == "received":
                    old.update(last_seq=flight["last_seq"], pending=[])
                del old["inflight"]
                _save(db, dict(old, generation=uuid4().hex, heartbeat=0))
            return
        if old.get("inflight"):
            raise RexError("上次投递结果未知，请先核对")
        if args.operation == "unbind":
            if not old.get("target"):
                raise RexError("该项目尚未绑定 Lead")
            retired = set(old.get("retired", [])) | {old["target"]["block_id"]}
            _save(db, {"generation": uuid4().hex, "retired": sorted(retired)})
            return
        # A manual listener may not be silently displaced by a first binding.
        with (nullcontext() if old.get("target") else watcher.exclusive(db.directory / "listener.lock")):
            if args.operation == "new":
                target = _create(db, args, bridge)
            else:
                if args.operation == "use-global":
                    target = _global()
                    if not target:
                        raise RexError("尚未指定全局 Lead")
                    current, _, _ = lead_target.reconnect(bridge, target)
                else:
                    target, _, _ = lead_target.inspect(bridge, args.session_id, args.lead_block)
                    origin = _conversation_repo(target)
                    if origin is None and not args.choose_repo:
                        raise RexError("对话没有项目目录，请明确选择目标项目")
                    if origin and origin != str(db.repo):
                        raise RexError("对话目录与项目不符，请使用已授权的全局 Lead")
                if digest(target) != args.confirm:
                    raise RexError("对话身份已变化，请重新确认")
                if args.operation == "use-global":
                    target = current
            scope = "global" if args.operation == "use-global" else "project"
            _accept(db, old, target, scope, args.mode)
            if args.share:
                with watcher.exclusive(db.directory.parent / "global-lead.lock", wait=True):
                    _write(db.directory.parent / "global-lead.json", dict(target=target))


def command(repo, args, bridge=None):
    authorize("lead")
    bridge = bridge or RexBridge(timeout=2)
    op = args.operation
    if op == "context":
        _, _, process, repo, _, _ = lead_target.locate(bridge, args.session_id, args.lead_block)
        return {"repo": str(git_ops.main_worktree(repo)), "selectable": lead_target.selectable(process)}
    if op == "inspect":
        target, health, _ = lead_target.inspect(bridge, args.session_id, args.lead_block)
        return dict(lead_target.public(target), status=health, repo=_conversation_repo(target))
    if op == "status":
        return project(repo)
    if op == "forget-global":
        root = config.state_root()
        with watcher.exclusive(root / "global-lead.lock"):
            shared = _global()
            if not shared or digest(shared) != args.confirm:
                raise RexError("全局对话已变化，请重新核对")
            _write(root / "global-lead.json", {})
        return {"forgotten": True}
    if op in ("bind", "use-global", "new"):
        if not Path(repo).is_absolute() or not str(repo).isprintable():
            raise ValueError("请输入项目绝对路径")
        if op == "new" and (not args.agent or bool(args.group) == bool(args.session_id)):
            raise ValueError("新建对话需指定 Agent 并选择分组")
        if not args.target_ref or not args.expect:
            raise ValueError("须确认目标分支与项目绑定版本")
        if op != "new" and args.mode == "lead3":
            raise ValueError("只有新建对话才能创建总控布局")
        if args.register:
            config.init_project(repo, args.target_ref)
    with Database(repo, readonly=op == "view") as db:
        if op == "listen":
            if args.expect and binding(db.directory).get("generation") != args.expect:
                raise RexError("Lead 已交接，忽略旧的重连请求")
            return listen(db, bridge)
        if op == "view":
            from .board import identity
            key = identity(db.config, db.directory)["key"]
            if args.group:
                return bridge.create_tab(None, args.group, db.repo, "view",
                                         "rex-flow/view/" + digest([key, args.group]), board_key=key)
            return bridge.open_workspace(args.session_id, db.repo, "view", board_key=key)
        if op in ("bind", "use-global", "new", "unbind", "resolve"):
            if op not in ("unbind", "resolve") and db.config["target_ref"] != "refs/heads/" + args.target_ref:
                raise RexError("目标分支已变化，请重新核对")
            _change(db, args, bridge)
            return project(db.repo)
        state = binding(db.directory)
        if not state.get("target") or state.get("inflight"):
            raise RexError("请先在管理 Lead 中绑定或核对对话")
        if args.expect and args.expect != state["generation"]:
            raise RexError("Lead 已交接，请重新打开")
        _ensure(db, state, bridge, external=args.external_listener)
        target = state["target"]
        sid = target["session_id"]
        if args.mode == "lead3":
            if state["layout"] != "lead3":
                raise RexError("已有独立 Lead，请打开任务看板或通过管理 Lead 切换布局")
            return bridge.focus_lead(target)
        return bridge.open_workspace(sid, db.repo)
