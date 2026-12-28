"""Live task board with a read-only curses and plain snapshot fallback."""

import base64
from contextlib import closing, contextmanager
import curses
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import unicodedata

from .config import load_config, project_dir
from .models import TERMINAL_STATES, digest

POLL_SECONDS = 1.0
OSC_LIMIT = 8
OSC_INTERVAL = 1.0
_ATTENTION = {"blocked", "stalled", "awaiting_acceptance", "ready_to_merge"}


STATION_NAMES = {"lead": "总控", "queued": "待派发", "coder": "编写", "prepare": "变基",
                 "reviewer": "审查", "verifier": "验证", "ui": "验收", "merge": "合入"}
STATES = {
    "queued": "待派发", "coding": "编写中", "checking": "待准备", "fixing": "修复中",
    "preparing": "变基中", "reviewing": "审查中", "verify_queued": "验证排队",
    "verifying": "验证中", "awaiting_acceptance": "待验收", "ready_to_merge": "待确认", "merge_queued": "已入队",
    "merging": "合入中", "merged": "已合入", "blocked": "受阻", "stalled": "已停滞",
    "cancelling": "取消中", "cancelled": "已取消", "failed": "已失败",
}
# A stopped task still belongs to the station where the interruption occurred.
STATIONS = {
    "lead": ("Lead 总控", set()),
    "queued": ("Queued 待派发", {"queued"}),
    "coder": ("Coder 并行槽", {"coding", "fixing", "checking"}),
    "prepare": ("Prepare 变基", {"preparing"}),
    "reviewer": ("Reviewer 跨模型", {"reviewing"}),
    "verifier": ("Verifier 串行槽", {"verify_queued", "verifying"}),
    "ui": ("UI 验收门禁", {"awaiting_acceptance"}),
    "merge": ("人工合入", {"ready_to_merge", "merging", "merged"}),
}


def _station(task):
    if task["active"]:
        return task["active"]  # Cancellation keeps the slot until the process exits.
    origin = task["blocked_from_state"] if task["state"] in {"blocked", "stalled"} else None
    return next((key for key, (_, states) in STATIONS.items()
                 if (origin or task["state"]) in states), "lead")


def _display_state(task):
    if task["state"] == "ready_to_merge" and task.get("queued_op"):
        return "merge_queued"
    return task["state"]


def state_label(task):
    state = _display_state(task)
    label = STATES[state]
    if state == "blocked" and task["blocked_from_state"] == "preparing":
        reason = task["blocked_reason"] or ""
        label = "变基冲突" if "rebase_conflict" in reason or "冲突" in reason else "准备受阻"
    return label


def _needs_attention(task):
    return task["state"] in _ATTENTION and not task.get("queued_op")


def _text(value):
    # Treat every task field as terminal input, including paths and Git errors.
    return " ".join("".join(c for c in line if c.isprintable())
                    for line in str(value).splitlines())


def _encoded(text, limit):
    raw = _text(text).encode("utf-8")[:limit].decode("utf-8", "ignore")
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


def osc_record(project_id, task_id, state, title="", msg="") -> str:
    """Rex OSC 7501. There is deliberately no encoding for a terminal-wide clear."""
    short = project_id[:12]
    if not all(re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", s) for s in (short, task_id)):
        raise ValueError("无效的看板项目或任务标识")
    if state not in {"working", "blocked", "idle", "clear"}:
        raise ValueError("无效的看板状态")
    body = f"state={state}:id=flow/{short}/{task_id}"
    if state != "clear":
        body += f":app=rex-flow-board:title={_encoded(title, 192)}:msg={_encoded(msg, 2048)}"
    return f"\033]7501;{body}\033\\"


class OscPublisher:
    """Only changed records are sent. Removal and exit clear the exact IDs we sent."""

    def __init__(self, project_id, stream):
        self.project_id = project_id
        self.stream = stream
        self.sent = {}
        self.next_update = 0

    def update(self, tasks, *, now=None):
        now = time.monotonic() if now is None else now
        active = [t for t in tasks if t["state"] not in TERMINAL_STATES]
        active.sort(key=lambda t: not _needs_attention(t))
        visible = {t["task_id"]: t for t in active[:OSC_LIMIT]}
        changed = False
        for tid in self.sent.keys() - visible.keys():
            self.stream.write(osc_record(self.project_id, tid, "clear"))
            del self.sent[tid]
            changed = True
        if now >= self.next_update:
            for tid, task in visible.items():
                status = "blocked" if _needs_attention(task) else "working"
                msg = task.get("blocked_reason") or task.get("reason") or task["state"]
                record = osc_record(self.project_id, tid, status, task["title"], msg)
                if self.sent.get(tid) != record:
                    self.stream.write(record)
                    self.sent[tid] = record
                    changed = True
            if changed:
                self.next_update = now + OSC_INTERVAL
        if changed:
            self.stream.flush()

    def close(self):
        self.update([])


@contextmanager
def _publisher(directory, enabled):
    if not enabled:
        yield None
        return
    # Lock a stable directory that isn't the project's Git/policy lock. This
    # coordinates publishers without a lock file or a SQLite write transaction.
    fd = os.open(directory / "artifacts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此项目已有看板发布状态，请关闭 --osc-status") from None
        publisher = OscPublisher(directory.name, sys.stdout)
        try:
            yield publisher
        finally:
            publisher.close()
    finally:
        os.close(fd)


def _guidance(task, states):
    tid, state = task["task_id"], task["state"]
    reason = task["blocked_reason"]
    command = f"show {tid}"
    if state in {"queued", "fixing"}:
        dependencies = [dep for dep in json.loads(task["depends_on"]) if states.get(dep) != "merged"]
        scopes = set(json.loads(task["required_scopes"]))
        if dependencies:
            reason = "等待上游 " + ", ".join(dependencies)
            command = f"show {dependencies[0]}"
        elif scopes & {"v8", "design_spec"} and not task["design_approval_id"]:
            reason = "等待设计提案授权"
            command = f"approve-design {tid} --proposal-version <版本>"
        else:
            reason = "等待派发" if state == "queued" else "等待修复"
            command = f"dispatch {tid} --session-id <会话>"
    elif state == "checking":
        reason, command = "等待准备候选", f"prepare {tid}"
    elif state == "reviewing" and not task["active"]:
        reason, command = "等待审查", f"review {tid}"
    elif state == "verify_queued":
        reason, command = "等待串行验证", "verify-next"
    elif state == "awaiting_acceptance":
        reason, command = "等待人工验收", f"accept-ui {tid} --manifest <清单>"
    elif state == "ready_to_merge":
        if task["queued_op"]:
            reason, command = "已确认，等待合入", f"status --op-id {task['queued_op']}"
        else:
            reason, command = "等待人工确认", f"request-merge {tid}"
    fallback = {"coding": "编写中", "preparing": "准备候选中", "reviewing": "审查中",
                "verifying": "验证中", "merging": "合入中", "cancelling": "等待进程退出",
                "stalled": "等待核对进程", "blocked": "等待处理"}
    return reason or fallback.get(state, "等待进展"), f"rex-flow {command}"


def _snapshot(conn, directory):
    seq, tasks, _ = _read_snapshot(conn, directory, gui=False)
    return seq, tasks


def gui_snapshot(conn, directory, *, panel="all"):
    """Read only the data needed by this pane, using the same project WAL."""
    if panel == "composer":
        # An update on an old task must never move it above a newer submission.
        with conn:
            conn.execute("BEGIN")
            seq = conn.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            rows = conn.execute("""
                SELECT t.task_id, t.title, t.state, t.blocked_from_state, t.blocked_reason,
                       m.op_id AS queued_op, e.created_at
                FROM events e JOIN tasks t USING(task_id)
                LEFT JOIN merge_ops m ON m.task_id=t.task_id AND m.candidate_key=t.candidate_key
                                     AND m.status='queued' AND t.state='ready_to_merge'
                WHERE e.kind='created' ORDER BY e.seq DESC LIMIT 20
            """).fetchall()
        return seq, [dict(row, time=time.strftime("%m-%d %H:%M", time.localtime(row["created_at"])))
                     for row in rows], []
    return _read_snapshot(conn, directory, gui=True, panel=panel)


def worker_snapshot(db, role, token):
    """One authorized task and its own events, without project reports or merge ops."""
    tid = db.validate_token(role, token)
    task = dict(db.conn.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone())
    events = db.conn.execute(
        "SELECT * FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 2", (tid,)
    ).fetchall()
    seq = events[0]["seq"] if events else 0
    task.update(active=role, evidence=None, queued_op=None, latest={},
                updated=events[0]["created_at"] if events else None)
    _describe(task, {tid: task["state"]}, _gui_guidance)
    return seq, [task], [dict(e, payload=json.loads(e["payload"])) for e in events]


def _describe(task, states, guidance):
    task["reason"], task["next"] = guidance(task, states)
    updated = task["updated"]
    task["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated)) if updated else "—"
    task["sha"] = "→".join((task[key] or "—")[:7] for key in ("base_sha", "head_sha"))


def _gui_guidance(task, states):
    state, origin = task["state"], task["blocked_from_state"]
    reason, command = _guidance(task, states)
    if not task["active"]:
        if state == "blocked" and origin == "preparing":
            command = f"rex-flow prepare {task['task_id']}"
        elif state == "stalled" and origin == "reviewing":
            command = f"rex-flow review {task['task_id']}"
    if state in TERMINAL_STATES and not task["blocked_reason"]:
        reason = {"merged": "已合入", "failed": "任务失败", "cancelled": "已取消"}[state]
    return reason, command


_RECENT = "ORDER BY e.updated DESC, e.last_seq DESC, t.rowid DESC"


def _task_rows(conn, task_order):
    return conn.execute(f"""
            SELECT t.*, e.updated, a.role AS active, ac.root AS evidence, m.op_id AS queued_op
            FROM tasks t
            LEFT JOIN (SELECT task_id, max(created_at) AS updated, max(seq) AS last_seq
                       FROM events GROUP BY task_id) e
              ON e.task_id=t.task_id
            LEFT JOIN attempts a ON a.task_id=t.task_id AND a.status='active'
            LEFT JOIN acceptances ac ON ac.candidate_key=t.candidate_key
            LEFT JOIN merge_ops m ON m.task_id=t.task_id AND m.candidate_key=t.candidate_key
                                 AND m.status='queued' AND t.state='ready_to_merge'
            {task_order}
        """).fetchall()


def _read_snapshot(conn, directory, *, gui, panel="all"):
    """Keep the read transaction short and release it before input or rendering."""
    active_only = "t.state NOT IN ('merged','failed','cancelled')"
    task_order = (_RECENT if gui
                  else f"WHERE {active_only} ORDER BY t.rowid")
    with conn:
        conn.execute("BEGIN")
        seq = conn.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        events = conn.execute("SELECT * FROM events ORDER BY seq DESC LIMIT ?",
                              (20 if panel == "arch" else 5,)).fetchall() if gui else []
        rows = _task_rows(conn, task_order)
        if panel == "arch":
            reports = []
        elif gui:
            # A task may already be in a new round. Show the last actual report
            # for each role, retaining its original candidate binding in payload.
            reports = conn.execute("""
                SELECT a.task_id, a.role, a.attempt_id, r.payload
                FROM attempts a JOIN reports r USING(attempt_id)
                WHERE r.rowid IN (SELECT max(r.rowid) FROM reports r JOIN attempts a USING(attempt_id)
                                  GROUP BY a.task_id, a.role)
                ORDER BY r.rowid
            """).fetchall()
        else:
            states = dict(conn.execute("SELECT task_id,state FROM tasks"))
            reports = conn.execute(f"""
                SELECT a.task_id, a.role, a.attempt_id, r.payload
                FROM attempts a JOIN reports r USING(attempt_id) JOIN tasks t USING(task_id)
                WHERE a.round=t.round AND {active_only}
                  AND (a.role='coder' OR a.candidate_key=t.candidate_key)
                ORDER BY r.rowid
            """).fetchall()
    if gui:
        states = {row["task_id"]: row["state"] for row in rows}
    guidance = _gui_guidance if gui else _guidance
    tasks = {}
    for row in rows:
        t = dict(row)
        tid = t["task_id"]
        _describe(t, states, guidance)
        t["reports"] = []
        if gui:
            t["latest"] = {}
        tasks[tid] = t
    for tid, role, attempt_id, payload in reports:
        task = tasks[tid]
        data = json.loads(payload)
        if gui:
            task["latest"][role] = data
        if role == "reviewer":
            path = directory / "artifacts" / attempt_id / "review.json"
            task["review"] = str(path)
            summary = f"{data['decision']}  风险 {data.get('risk', '—')}  {path}"
        elif role == "verifier":
            task["log"] = data.get("log_path")
            result = "通过" if data["passed"] else "未通过"
            summary = f"{result}  测试 {data.get('test_count', '—')}  {task['log'] or ''}"
        else:
            summary = f"{data['status']}  {data.get('head_sha', '')}"
        task["reports"].append(f"{role}  {summary}")
    for tid, task in tasks.items():
        task["entry"] = (task["evidence"] or task.get("log") or task.get("review")
                         or f"rex-flow show {tid}")
    return seq, list(tasks.values()), [dict(e, payload=json.loads(e["payload"])) for e in events]


def _header(config, seq):
    return _text(f"rex-flow  {config['project_id']}  基准 {config['target_ref']}  seq={seq}")


def _lines(task):
    return [
        _text(f"{task['task_id']}  {task['state']}  {task['sha']}  {task['time']}  {task['title']}"),
        _text(f"{task['reason']}  ·  下一步 {task['next']}"),
        _text(f"证据/报告 {task['entry']}"),
    ]


def _wrap(text, width, *, clip=False):
    """Wrap by terminal columns, keeping combining marks with their base."""
    lines, line, size = [], [], 0
    for char in text:
        cells = 0 if unicodedata.combining(char) else 1 + (unicodedata.east_asian_width(char) in "WF")
        if size + cells > width and line:
            if clip:
                return ["".join(line)]
            lines.append("".join(line))
            line, size = [], 0
        if cells <= width:
            line.append(char)
            size += cells
    return [*lines, "".join(line)]


def _draw(screen, config, seq, tasks, index, detail, offset):
    screen.erase()
    height, columns = screen.getmaxyx()
    width = max(1, columns - 1)  # Avoid writing the lower-right cell.

    def put(y, text, style=0):
        if 0 <= y < height:
            try:
                screen.addstr(y, 0, _wrap(text, width, clip=True)[0], style)
            except curses.error:
                pass  # A concurrent resize will trigger a new frame.

    header = _wrap(_header(config, seq), width)[:max(1, min(3, height // 4))]
    for y, line in enumerate(header):
        put(y, line, curses.A_BOLD)
    top = len(header)
    space = max(1, height - top - 1)
    if not tasks:
        put(top, "当前没有待处理任务")
    elif detail:
        task = tasks[index]
        lines = [*_lines(task), _text("简报  " + (task["brief"] or "—")),
                 *map(_text, task["reports"] or ["暂无报告"])]
        content = [line for item in lines for line in _wrap(item, width)]
        offset = max(0, min(offset, len(content) - space))
        for y, line in enumerate(content[offset:offset + space], top):
            put(y, line)
    else:
        narrow = width < 72
        per_task = min(5 if narrow else 3, space)
        count = max(1, space // per_task)
        start = max(0, index - count + 1)
        for i in range(start, min(len(tasks), start + count)):
            task = tasks[i]
            lines = _lines(task)
            if narrow:
                lines = [_text(f"{task['task_id']}  {task['state']}  {task['title']}"),
                         _text(f"{task['sha']}  {task['time']}"),
                         _text(task["reason"]), _text(task["next"]), lines[-1]]
            for n, line in enumerate(lines[:per_task]):
                put(top + (i - start) * per_task + n, line, curses.A_REVERSE if i == index else 0)
    controls = "滚动  Enter 返回" if detail else "选择  Enter 详情"
    put(height - 1, f"q 退出  r 刷新  j/k {controls}  ·  只读 1s 轮询", curses.A_DIM)
    screen.refresh()
    return offset


def _interactive(screen, conn, config, directory, publisher):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    index = offset = 0
    detail = False
    version = None
    tasks = []
    deadline = 0
    redraw = force = True
    while True:
        now = time.monotonic()
        if force or now >= deadline:
            current = conn.execute("PRAGMA data_version").fetchone()[0]
            if force or version != current:
                selected = tasks[index]["task_id"] if tasks else None
                seq, tasks = _snapshot(conn, directory)
                positions = {t["task_id"]: i for i, t in enumerate(tasks)}
                if selected not in positions:
                    detail, offset = False, 0
                index = positions.get(selected, max(0, min(index, len(tasks) - 1)))
                version, redraw, force = current, True, False
            if publisher:
                publisher.update(tasks, now=now)
            deadline = now + POLL_SECONDS
        if redraw:
            offset = _draw(screen, config, seq, tasks, index, detail, offset)
            redraw = False
        screen.timeout(max(1, int((deadline - time.monotonic()) * 1000)))
        key = screen.getch()
        if key == ord("q"):
            return
        if key == ord("r"):
            force = True
        elif key == curses.KEY_RESIZE:
            redraw = True
        elif tasks and key in (10, 13, curses.KEY_ENTER):
            detail, offset, redraw = not detail, 0, True
        elif tasks and key in (ord("j"), ord("k"), curses.KEY_DOWN, curses.KEY_UP):
            step = 1 if key in (ord("j"), curses.KEY_DOWN) else -1
            if detail:
                offset += step
            else:
                index = max(0, min(index + step, len(tasks) - 1))
            redraw = True


def _gui_entrypoint():
    # Textual reads stdin and renders to stderr. Wrapped streams may advertise
    # isatty() without having a usable terminal file descriptor.
    try:
        if all(os.isatty(stream.fileno()) for stream in (sys.stdin, sys.stdout, sys.stderr)):
            from .board_gui import run_gui
            return run_gui
    except (ImportError, OSError):
        pass
    return None


def run_worker_gui(repo, *, panel="all"):
    """A token must never reach the project board, even when Textual is missing."""
    run_gui = _gui_entrypoint() if os.getenv("TERM", "dumb") not in {"", "dumb"} else None
    if run_gui is None:
        raise PermissionError("当前角色只可在交互界面查看自己的任务")
    return run_gui(repo, None, None, None, None, panel=panel)


def open_reader(config, directory):
    """Open a checked read-only connection without pinning a WAL snapshot."""
    uri = (directory / "state.db").as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        project = conn.execute("SELECT project_id,main_repo FROM projects").fetchone()
        if not project or tuple(project) != (config["project_id"], config["main_repo"]):
            raise ValueError("看板状态库与项目不匹配")
        return conn
    except BaseException:
        conn.close()
        raise


def identity(config, directory):
    """Keep the same board key across the action picker and native block."""
    main, root, target = config["main_repo"], str(directory.parent), config["target_ref"]
    return {"key": digest([main, root, target])[:16], "repo": main, "state_root": root,
            "project": Path(main).name, "branch": target.removeprefix("refs/heads/")}


def conflict_file(detail):
    """A conflict list may be followed by the private path to a retained worktree."""
    try:
        paths, _ = json.JSONDecoder().raw_decode(detail.lstrip())
    except (ValueError, RecursionError):
        return "", 0
    if isinstance(paths, list) and paths and isinstance(paths[0], str):
        return _text(Path(paths[0]).name), len(paths)
    return "", 0


def _block_reason(task):
    reason = _text(task["reason"]).strip()
    if reason == state_label(task):
        return ""
    kind, _, detail = reason.partition(" ")
    if kind == "rebase_conflict":
        filename, count = conflict_file(detail)
        return filename + (f" ×{count}" if count > 1 else "")
    if kind == "scope_violation":
        path = detail.strip().removeprefix("路径未预约").strip().strip("'\"")
        return "路径越界 · " + (Path(path).name or "未预约路径")
    return reason


def block_snapshot(repo):
    """Limit the plugin response to recent display fields, never raw database rows."""
    config = load_config(repo)
    directory = project_dir(repo)
    with closing(open_reader(config, directory)) as conn, conn:
        conn.execute("BEGIN")
        seq = conn.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        # Upstream dependencies can fall outside the recent window. Only load
        # their state, never all historical briefs, reports or event payloads.
        states = dict(conn.execute("SELECT task_id, state FROM tasks"))
        rows = [dict(row) for row in _task_rows(conn, _RECENT + " LIMIT 100")]
    for task in rows:
        _describe(task, states, _gui_guidance)
    project = identity(config, directory)

    def excerpt(value, limit):
        text = _text(value)
        return text if len(text) <= limit else text[:limit - 1] + "…"

    return {
        "key": project["key"], "project": _text(project["project"]), "branch": _text(project["branch"]),
        "seq": seq, "total": len(states),
        "tasks": [
            dict(id=_text(t["task_id"]), state=_display_state(t), label=state_label(t),
                 attention=_needs_attention(t) or t["state"] == "failed", time=t["time"],
                 title=excerpt(t["title"], 200), reason=excerpt(_block_reason(t), 160),
                 brief=excerpt(t["brief"], 320))
            for t in rows
        ],
    }


def run(repo, *, once=False, plain=False, osc_status=False, panel="all", workspace=False):
    """Use Textual on an interactive terminal, falling back to curses or a snapshot."""
    config = load_config(repo)
    directory = project_dir(repo)
    with closing(open_reader(config, directory)) as conn:
        with _publisher(directory, osc_status) as publisher:
            if (not once and not plain and sys.stdout.isatty() and sys.stdin.isatty()
                    and os.getenv("TERM", "dumb") not in {"", "dumb"}):
                run_gui = _gui_entrypoint()
                if run_gui is not None:
                    return run_gui(repo, conn, config, directory, publisher, panel=panel, workspace=workspace)
                if panel == "all":
                    try:
                        return curses.wrapper(_interactive, conn, config, directory, publisher)
                    except curses.error:
                        pass  # The pseudo-terminal may not have a local terminfo entry.
            if panel == "all":
                seq, tasks = _snapshot(conn, directory)
            else:
                seq, tasks, events = gui_snapshot(conn, directory, panel=panel)
            print(_header(config, seq))
            if panel == "arch":
                from collections import Counter
                print("流程状态", "  ".join(f"{k} {v}" for k, v in Counter(t["state"] for t in tasks).items()))
                for event in events:
                    print(_text(f"#{event['seq']}  {event['task_id'] or '项目'}  {event['kind']}"))
            elif panel == "composer":
                print("最近加入" if tasks else "暂无任务")
                for task in tasks:
                    print(_text(f"{task['time']}  {task['task_id']}  {task['state']}  {task['title']}"))
            else:
                if not tasks:
                    print("当前没有待处理任务")
                for task in tasks:
                    print("  |  ".join(_lines(task)))
            if publisher:
                publisher.update(tasks)
