"""Optional Textual dashboard. Only the composer may write to the project."""

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import time
from urllib.parse import unquote, urlsplit

from rich.cells import cell_len, split_text
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.reactive import Reactive
from textual.screen import Screen
from textual.widgets import Button, Input, Static, TextArea
from textual.widgets.text_area import Edit

from . import attachments, board, gates, lead, models
from .board import STATES, STATIONS, STATION_NAMES, _display_state, _needs_attention, _station, _text
from .config import load_config, project_dir
from .db import Database
from .git_ops import GitError, git
from .rex_bridge import RexBridge


PANEL_NAMES = {"all": "任务看板", "composer": "任务录入", "arch": "流程架构", "tasks": "任务列表"}
CYAN, GREEN, AMBER, RED, MUTED = "#38bdf8", "#56c990", "#e7b65a", "#ff8080", "#94a3b8"
INK = "#f1f5f9"
SCOPES = {"none": "无界面变更", "ios": "iOS", "web": "Web", "v8": "v8 设计稿",
          "design_spec": "设计规范"}
FILTERS = {
    "all": ("全部", lambda t: True),
    "active": ("进行中", lambda t: t["state"] not in models.TERMINAL_STATES and not _needs_attention(t)),
    "attention": ("需处理", lambda t: t["state"] in {"blocked", "stalled", "awaiting_acceptance", "failed"}),
    "ready": ("待确认", lambda t: _display_state(t) == "ready_to_merge"),
    "merged": ("已合入", lambda t: t["state"] == "merged"),
}
EVENTS = {
    "created": "新建任务", "state": "状态变更", "state_changed": "状态变更",
    "merged": "已合入", "design_approved": "设计已授权",
    "attempt_started": "开始执行", "reported": "提交报告", "report_rejected": "报告被拒",
    "rebase_cleanup_pending": "待清理变基现场", "ui_accepted": "已验收",
    "merge_queued": "合入排队", "merge_requested": "申请合入", "merge_rejected": "合入被拒",
    "merge_started": "开始合入", "merge_result": "合入结果",
}


# Highest priority first when several tasks share a station.
TONES = {
    "error": ("▲", RED, {"blocked", "failed"}),
    "confirm": ("!", AMBER, {"ready_to_merge"}),
    "attention": ("▲", AMBER, {"queued", "stalled", "awaiting_acceptance", "verify_queued",
                               "checking", "fixing", "cancelling"}),
    "active": ("●", "#62b5f5", {"coding", "preparing", "reviewing", "verifying", "merging", "merge_queued"}),
    "merged": ("✓", GREEN, {"merged"}),
    "idle": ("○", MUTED, {"cancelled"}),
}


def _tone(states):
    return next((name for name, (_, _, group) in TONES.items() if group & states), "idle")


def _set_tone(widget, tone):
    if not widget.has_class("st-" + tone):
        for name in TONES:
            widget.set_class(name == tone, "st-" + name)


def _badge(task):
    state = _display_state(task)
    label = board.state_label(task)
    symbol, color, _ = TONES[_tone({state})]
    prefix = symbol + " " if state in {"merged", "ready_to_merge"} else ""
    return Text(prefix + label, "bold " + color)


def _fit(value, width, style="", *, pad=False):
    line = Text(value, style)
    line.truncate(max(0, width), overflow="ellipsis", pad=pad)
    return line


def _paint(widget, content):
    """Fixed-size readouts need neither a reflow nor a repaint of identical text."""
    if widget.content != content:
        widget.update(content, layout=False)


def _ids(items, width):
    for n in range(min(len(items), 4), 0, -1):
        more = len(items) - n
        result = " ".join(t["task_id"] for t in items[:n]) + (f" +{more}" if more else "")
        if Text(result).cell_len <= width:
            return result
    return f"共 {len(items)} 项" if items else ""


def _station_preview(key, items, width, tone, mark, counts, active, attention, last, coder, verify):
    """Use three desktop lines. The preview must match the station's priority color."""
    symbol, color, states = TONES[tone]
    line = Text()
    if key == "lead":
        line.append(f"{mark}全部 {sum(counts.values())}    进行中 {active}", "bold " + INK)
        line.append(f"\n 需处理 {attention}", AMBER if attention else MUTED)
        line.append(f"    阻塞 {counts['blocked']}", RED if counts["blocked"] else MUTED)
        line.append(f"\n 最近更新  {last}", MUTED)
        return line

    task = next((t for t in items if _display_state(t) in states), None)
    label = symbol + " " + board.state_label(task) if task else "空闲"
    line.append(mark + label, "bold " + color if task else MUTED)
    metric = f"共 {len(items)}" if len(items) > 1 else str(len(items))
    line.append(" " * max(1, width - line.cell_len - cell_len(metric) - 1) + metric, MUTED)
    if task:
        line.append("\n " + task["task_id"] + "  ", MUTED)
        line.append_text(_fit(_text(task["title"]), width - cell_len(task["task_id"]) - 4, INK))
    extra = ""
    if key == "coder":
        extra = f"编写槽位  {coder}"
    elif key == "verifier":
        extra = f"验证槽位  {verify}   排队 {counts['verify_queued']}"
    elif key == "merge" and items:
        merged = Counter(_display_state(t) for t in items)
        labels = (("待确认", "ready_to_merge"), ("入队", "merge_queued"),
                  ("合入中", "merging"), ("已合入", "merged"))
        extra = "   ".join(f"{name} {merged[state]}" for name, state in labels if merged[state])
        if cell_len(extra) > width - 2:
            extra = (f"待{merged['ready_to_merge']} 队{merged['merge_queued']} "
                     f"中{merged['merging']} 已{merged['merged']}")
    elif task:
        prefix = "变基冲突: " if (task.get("blocked_reason") or "").startswith("rebase_conflict ") else ""
        extra = _human_reason(task, width - 2 + cell_len(prefix), compact=True).removeprefix(prefix)
        if extra == board.state_label(task):
            extra = ""
        extra = extra or f"更新  {task['time'][-8:]}"
    if extra:
        line.append(("\n " if task else "\n\n ") + extra, INK if tone == "error" else MUTED)
        if key == "merge":
            line.highlight_regex(r"已(?:合入 )?[1-9]\d*$", style=GREEN)
    return line


def _human_reason(task, width=40, *, compact=False):
    """Summarize a card or event without altering the diagnostic in details."""
    reason = _text(task.get("blocked_reason") or task.get("reason") or "").strip()
    kind, _, detail = reason.partition(" ")
    suffix = ""
    if kind == "rebase_conflict":
        filename, count = board.conflict_file(detail)
        reason = "变基冲突"
        if filename:
            if count > 1:
                suffix = f" ×{count}" if compact else f" 等 {count} 个文件"
            prefix = reason + (": " if compact else "：")
            room = width - Text(prefix + suffix).cell_len
            if room < 5:
                prefix, suffix = "", f" ×{count}"
                room = width - Text(suffix).cell_len
            if Text(filename).cell_len > room:
                filename = "…" + split_text(filename, Text(filename).cell_len - room + 1)[1].lstrip()
            return prefix + filename + suffix
    elif kind == "scope_violation":
        path = detail.strip().removeprefix("路径未预约").strip().strip("'\"")
        if path.startswith("/") or Text(path).cell_len > 30:
            path = Path(path).name
        reason = "路径越界：" + (path or "未预约路径")
    elif Text(reason).cell_len > 40:
        reason = re.sub(r"""(?<![\w:/])/(?:[^/\s'"<>:]+/)+""", "…/", reason)
    line = Text(reason)
    line.truncate(max(0, width - Text(suffix).cell_len), overflow="ellipsis")
    return line.plain.rstrip() + suffix


def _event_line(event, width, *, seq_width=0):
    data, kind = event["payload"], event["kind"]
    stamp = time.strftime("%H:%M:%S", time.localtime(event["created_at"]))
    tid = _text(event["task_id"] or "项目")
    prefix = f"{stamp} #{event['seq']:<{seq_width}} " if width >= 64 else f"{stamp[:5]} "
    if cell_len(prefix + tid) > width:
        prefix = ""
    line = Text()
    line.append(prefix, MUTED)
    line.append(tid, CYAN)
    label = EVENTS.get(kind, kind)
    if kind in {"state", "state_changed"}:
        states = [STATES[data[k]] for k in ("previous", "state") if data.get(k) in STATES]
        if states:
            label = " → ".join(states)
        if data.get("reason") and (width < 64 or not states):
            label = ""
    label = _text(label).strip()
    room = width - line.cell_len - 1 - (cell_len(label) + 1 if label else 0)
    note = (_human_reason(data, room, compact=True) if data.get("reason") and room > 0 else
            data.get("title") or data.get("role") or data.get("outcome", ""))
    message = " ".join(filter(None, (label, _text(note).strip())))
    line.append_text(_fit(" " + message, width - line.cell_len, INK))
    return line


def _progress(task):
    state = _display_state(task)
    symbol, color, _ = TONES[_tone({state})]
    if state in {"cancelled", "failed"}:
        return Text("已终止", color)
    stage = list(STATIONS).index(_station(task)) + 1
    bar = Text("━" * (stage - 1), color)
    bar.append(symbol, color)
    bar.append("─" * (8 - stage), "#64748b")
    bar.append(f" {stage}/8", color)
    return bar


def _stamp(task, receipt=False):
    stamp = task["time"]
    if receipt and "created_at" in task:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(task["created_at"]))
    if stamp != "—":
        stamp = stamp[11:16] if stamp[:10] == time.strftime("%Y-%m-%d") else stamp[5:16]
    return stamp


def _task_row(task, width, id_width, *, compact, focused):
    """One scan line beside the detail pane, two lines for a touch target."""
    state = _display_state(task)
    stamp = _stamp(task)
    if width < 60 and len(stamp) > 5:
        stamp = stamp[:5]
    prefix = Text("› " if focused else "  ", CYAN)
    prefix.append(task["task_id"].ljust(id_width) + "  ", "bold " + CYAN if focused else MUTED)
    badge = _badge(task)
    badge.pad_right(max(0, 8 - badge.cell_len))
    stage = "" if state in {"cancelled", "failed"} else f"{list(STATIONS).index(_station(task)) + 1}/8"
    title = _text(task["title"])

    def summary(room):
        if not task.get("blocked_reason"):
            return ""
        # The status column already names the conflict. Reserve the rest for the filename.
        label = "变基冲突: " if board.state_label(task) == "变基冲突" else ""
        return _human_reason(task, room + cell_len(label), compact=True).removeprefix(label)

    if compact:
        prefix.append_text(badge)
        prefix.append("  ")
        tail = f"  {stage:>3}  {stamp} "
        room = width - prefix.cell_len - cell_len(tail)
        reason = summary(min(28, room // 2)) if room >= 26 else ""
        extra = min(cell_len(reason), 28, room // 2) + 2 if reason else 0
        prefix.append_text(_fit(title, room - extra, INK, pad=True))
        if reason:
            prefix.append("  ")
            prefix.append_text(_fit(reason, extra - 2, INK, pad=True))
        prefix.append(tail, MUTED)
    else:
        room = width - prefix.cell_len - cell_len(stamp) - 2
        if room < 8:
            stamp = ""
            room = width - prefix.cell_len - 1
        prefix.append_text(_fit(title, room, INK, pad=True))
        if stamp:
            prefix.append(" " + stamp, MUTED)
        indent = " " * (id_width + 4 if width >= 34 else 2)
        prefix.append("\n" + indent)
        prefix.append_text(badge)
        prefix.append("  " + stage, MUTED)
        room = width - len(indent) - badge.cell_len - len(stage) - 5
        if room >= 5 and (reason := summary(room)):
            prefix.append("  ")
            prefix.append_text(_fit(reason, room, INK))
    return prefix


def _headline(task, width, id_width, *, focused=False, receipt=False):
    stamp = _stamp(task, receipt)
    line = Text()
    if not receipt:
        line.append("›" if focused else " ", CYAN)
    line.append(task["task_id"].ljust(id_width) + " ", ("bold " if focused else "") + CYAN)
    badge = _badge(task)
    badge.pad_right(8 - badge.cell_len)
    line.append_text(badge)
    room = width - line.cell_len - Text(stamp).cell_len - 2
    if room < 2:
        return line
    line.append(" ")
    line.append_text(_fit(_text(task["title"]), room, INK, pad=True))
    line.append(" " + stamp, MUTED)
    return line


def _sha_label(task):
    base, _, head = task["sha"].partition("→")
    if base in ("", "—"):
        return "" if head in ("", "—") else "提交 " + head
    return "基线 " + base if head in ("", "—") else task["sha"]


def _card(task, width=80, id_width=5, *, focused=False):
    text = _headline(task, width, id_width, focused=focused)
    progress = _progress(task)
    sha = _sha_label(task)
    room = width - 3
    reason = _human_reason(task, room)
    if width < id_width + 25:
        reason = reason if task.get("blocked_reason") else _text(task["title"])
    elif not reason or reason == STATES[_display_state(task)]:
        reason = task.get("task_ref") or ("未派发" if task["state"] == "queued" else "")
    line = Text(" ")
    line.append_text(progress)
    if sha and line.cell_len + 2 + cell_len(sha) <= width:
        line.append("  " + sha, MUTED)
    line.append("\n")
    if reason:
        line.append(" ↳ ", MUTED)
        line.append_text(_fit(_text(reason), room, INK if task.get("blocked_reason") else "#cbd5e1"))
    text.append("\n")
    text.append_text(line)
    return text


def _framed_card(task, width, focused):
    state = _display_state(task)
    symbol, color, _ = TONES[_tone({state})]
    header = Text(("›" if focused else " ") + task["task_id"], "bold " + CYAN if focused else INK)
    header.append("  ")
    if state not in {"merged", "ready_to_merge"}:
        header.append(symbol + " ", color)
    header.append_text(_badge(task))
    stamp = _stamp(task)
    gap = width - header.cell_len - cell_len(stamp) - 6
    if gap >= 1:
        header.append(" " + "─" * gap + " ", CYAN if focused else "#647895")
        header.append(stamp, MUTED)
    title = _text(task["title"])
    sha = _sha_label(task)
    body = Text("  ")
    show_sha = sha and width >= 54 and cell_len(title + sha) + 6 <= width
    body.append_text(_fit(title, width - 3, ("bold " if focused else "") + INK))
    if show_sha:
        body.append(" " * (width - body.cell_len - cell_len(sha) - 1) + sha, MUTED)
    progress = _progress(task)
    body.append("\n  ")
    body.append_text(progress)
    room = width - progress.cell_len - 5
    reason = _human_reason(task, room, compact=True)
    if (task.get("blocked_reason") or "").startswith("rebase_conflict "):
        # The border already names the conflict. Give that space to the filename.
        reason = _human_reason(task, room + cell_len("变基冲突: "), compact=True).removeprefix("变基冲突: ")
    elif reason == STATES[state] or not reason:
        reason = "已合入目标分支" if state == "merged" else task.get("task_ref") or ""
    body.append("  ")
    body.append_text(_fit(reason, room, INK if task.get("blocked_reason") else "#cbd5e1"))
    return header, body


def _details(task, *, spacious=False):
    # Treat all task and report data as literal text, never terminal or Rich markup.
    text = Text()
    text.append_text(_badge(task))
    text.append(f"  v{task['version']}  ·  第 {task['round']} 轮\n", MUTED)
    title = _text(task["title"])
    # Keep actionable guidance above very long pasted titles on short screens.
    long_title = Text(title).cell_len > 120
    if not long_title:
        text.append(title + "\n", "bold " + INK)

    def field(name, value, color="#f1f5f9"):
        text.append("\n" + name + " " * max(0, 8 - cell_len(name)) + "  ", MUTED)
        text.append(_text(value or "—"), color)

    def section(label):
        text.append(("\n" if text.plain.endswith("\n") else "\n\n") + label, "bold " + CYAN)
        text.append("  " + "─" * max(0, 26 - cell_len(label)), "#647895")

    if spacious:
        section("建议命令")
        text.append("\n$ ", CYAN)
        text.append(_text(task["next"]), INK)
    else:
        field("建议命令", task["next"], CYAN)
    if long_title:
        field("标题", title)
    raw = _text(task["blocked_reason"] or "")
    summary = _human_reason(task, 80, compact=True) if raw else ""
    paths = []
    if spacious and raw.startswith("rebase_conflict "):
        try:
            files, _ = json.JSONDecoder().raw_decode(raw.partition(" ")[2].lstrip())
            if isinstance(files, list):
                paths = [name for name in files if isinstance(name, str)]
        except (ValueError, RecursionError):
            pass
    if paths:
        section(f"冲突文件 · {len(paths)}")
        for name in paths:
            text.append("\n× ", RED)
            text.append(_text(name), INK)
    elif raw:
        field("阻塞原因", summary, INK)
    if spacious:
        section("执行信息")
    files = task.get("attachments", [])
    if isinstance(files, str):
        files = json.loads(files)
    for index, file in enumerate(files):
        field("附件" if not index else "", f"{file['name']}  ·  {file['size']:,} B")
    field("分支", task["task_ref"] or "尚未派发")
    candidate = "  ·  ".join(filter(None, (_sha_label(task), (task["candidate_key"] or "")[:12])))
    if candidate:
        field("候选", candidate)
    field("预约路径", "、".join(json.loads(task["owned_paths"])))
    field("界面范围", "、".join(json.loads(task["required_scopes"])) or "无")
    if spacious:
        section("任务简报")
        text.append("\n")
    else:
        text.append("\n\n任务简报\n", "bold " + CYAN)
    text.append("\n".join(map(_text, task["brief"].splitlines())) or "暂无简报", "#cbd5e1")
    reports = task["latest"]
    roles = ("coder", "reviewer", "verifier")
    if any(reports.get(role) for role in roles):
        text.append("\n\n最近报告", "bold " + CYAN)
    else:
        text.append("\n")
        field("报告", "当前快照无报告", MUTED)
        roles = ()
    for role in roles:
        name = role.capitalize()
        report = reports.get(role)
        if not report:
            field(name, "暂无", MUTED)
            continue
        key = report.get("candidate_key")
        history = f"（历史候选 {key[:7]}）" if key and key != task["candidate_key"] else ""
        if role == "coder":
            status = "已完成" if report["status"] == "done" else report["status"]
            field(name, f"{status}  {report.get('head_sha', '')[:7]}{history}")
        elif role == "reviewer":
            decision = "通过" if report["decision"] == "approve" else "需修改"
            field(name, f"{decision}  ·  风险 {report.get('risk', '—')}{history}")
            findings = report.get("findings") or []
            field("  发现", f"{len(findings)} 项")
            for finding in findings:
                field("  •", finding, AMBER)
            field("  报告", task["review"])
        else:
            result = "通过" if report["passed"] else "未通过"
            field(name, f"{result}  ·  测试 {report.get('test_count', '—')} 项{history}")
            field("  日志", report.get("log_path"))
    if task["evidence"]:
        field("验收证据", task["evidence"])
    field("最近更新", task["time"])
    if raw and summary != raw:
        text.append("\n\n原始诊断\n", "bold " + CYAN)
        text.append(raw, "#cbd5e1")
    return text


def _file_path(value):
    if value.startswith("file://"):
        uri = urlsplit(value)
        if uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
            raise ValueError("请使用 Rex 主机上的本地文件")
        value = unquote(uri.path, errors="strict")
    if not value.startswith(("/", "~/")) or not attachments.printable_path(value) or ".." in Path(value).parts:
        raise ValueError("请每行填写一个主机绝对路径")
    return value


# Terminal uploads are shell-quoted paths, sometimes accompanied by iOS composer text.
# Keep the original spelling of the rest of that text (quotes, newlines, etc.).
_PATH_TOKEN = re.compile(
    r"""(?<!\S)(?:'(?:/|~/|file://)[^']+'|"(?:/|~/|file://)(?:\\.|[^"\\])+"|"""
    r"""(?:/|~/|file://)(?:\\.|[^\s'"\\])+)(?!\S)"""
)

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".heif", ".avif",
                   ".tif", ".tiff", ".bmp"}


def _dropped_images(text):
    """Accept standalone image lines and quoted images before or after a caption."""
    paths = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            words = [_file_path(word) for word in shlex.split(line)]
        except ValueError:
            if line.strip().startswith(("/", "~/", "file://")):
                # Finder can also send one unquoted path containing spaces.
                words = [_file_path(line.strip())]
            else:
                matches = list(_PATH_TOKEN.finditer(line))
                if not matches:
                    continue
                prefix = line[:matches[0].start()].strip()
                suffix = line[matches[-1].end():].strip()
                if ((prefix and suffix)
                        or any(line[a.end():b.start()].strip() for a, b in zip(matches, matches[1:]))
                        or any(not m.group().startswith(("'", '"', "file://")) for m in matches)):
                    return []
                words = [_file_path(shlex.split(m.group())[0]) for m in matches]
        for word in words:
            if Path(word).suffix.lower() not in _IMAGE_SUFFIXES:
                return []
            paths.append(word)
    return list(dict.fromkeys(paths))


def _pasted_files(text):
    paths, prose = [], []
    for line in text.splitlines(keepends=True):
        try:
            words = shlex.split(line)
            batch = [_file_path(word) for word in words]
        except ValueError:
            batch = []
        if batch:
            paths.extend(batch)
            continue
        rest, offset = "", 0
        for match in _PATH_TOKEN.finditer(line):
            token = match.group()
            path = _file_path(shlex.split(token)[0])
            if not Path(path).suffix:
                continue
            paths.append(path)
            rest += line[offset:match.start()]
            offset = match.end()
        rest += line[offset:]
        if rest == line and line.strip().startswith(("/", "~/", "file://")):
            # File managers may paste a single absolute path with unescaped spaces.
            paths.append(_file_path(line.strip()))
        elif rest == line:
            prose.append(line)
        elif rest.strip():
            prose.append(rest.strip() + ("\n" if line.endswith("\n") else ""))
    return list(dict.fromkeys(paths)), "".join(prose).rstrip("\r\n")


_COMMAND_LINE = re.compile(r"/(?:paths|scope|files)(?: [^\r\n]*)?")


class BoardButton(Button):
    """A context click must never activate a control, especially Enqueue."""

    def on_click(self, event):
        if event.button != 1:
            event.prevent_default()
            event.stop()


class CommandInput(Input):
    rejected_paste = False

    def on_paste(self, event):
        # Never apply just the first line of a pasted list of reservations.
        if len(event.text.splitlines()) > 1:
            event.stop()
            event.prevent_default()
            self.rejected_paste = True
            self.app.query_one("#command-help", Static).update(Text("请一次输入一条命令，路径用逗号分隔", RED))
        elif _COMMAND_LINE.fullmatch(event.text):
            event.stop()
            event.prevent_default()
            self.app._edit_command(event.text)


class FileEditor(TextArea):
    def on_paste(self, event):
        event.stop()
        try:
            paths, prose = _pasted_files(event.text)
        except ValueError:
            return
        if not paths and self.app.pending_paste and event.text.strip():
            # The native composer can deliver the caption separately from the
            # file batch. It belongs to the draft, never to the path list.
            event.prevent_default()
            self.app.pending_paste += "\n" + event.text
            self.app.pending_prose += event.text
            self.app.file_hint()
        elif paths:
            event.prevent_default()
            # Rex may send a caption and files together, even after the user
            # has explicitly opened the attachment editor.
            app = self.app
            app.pending_paste = "\n".join(filter(None, (app.pending_paste, event.text)))
            app.pending_prose = "\n".join(filter(None, (app.pending_prose, prose)))
            if prose:
                app.query_one("#literal-files").display = True
            self.app.append_files(paths)


@dataclass(frozen=True)
class FileMark:
    start: int
    label: str
    path: str

    @property
    def end(self):
        return self.start + len(self.label)


class PromptEdit(Edit):
    """Keep actual attachment references with their undoable text edit.

    A label typed, copied or recalled as plain text never authorizes a file.
    """

    def __init__(self, edit, inserted=()):
        super().__init__(edit.text, edit.top, edit.bottom, edit.maintain_selection_offset)
        self.inserted = inserted

    def do(self, prompt, record_selection=True):
        self.before = prompt.marks
        index = prompt.document.get_index_from_location
        start, end = index(self.top), index(self.bottom)
        result = super().do(prompt, record_selection)
        delta = index(result.end_location) - end
        prompt.marks = (
            tuple(m for m in self.before if m.end <= start)
            + tuple(replace(m, start=m.start + start) for m in self.inserted)
            + tuple(replace(m, start=m.start + delta) for m in self.before if m.start >= end)
        )
        return result

    def undo(self, prompt):
        result = super().undo(prompt)
        prompt.marks = self.before
        return result


class TaskPrompt(TextArea):
    """A single terminal prompt. Only explicit Enter submits, never a paste."""

    def __init__(self, **kwargs):
        self.marks = ()
        super().__init__(**kwargs)
        self.rows = 1
        self.sent = []
        self.recall_index = 0
        self.draft = None

    def on_paste(self, event):
        event.stop()
        # More events may already be queued here when the first paste opens
        # the attachment checklist or command editor.
        if self.app.file_origin is not None or self.app.command_open:
            event.prevent_default()
            self.app.draft_editor().post_message(events.Paste(event.text))
        elif self.app.offer_paste(event.text, self):
            event.prevent_default()

    @property
    def plain(self):
        value = self.text
        for mark in reversed(self.marks):
            value = value[:mark.start] + value[mark.end:]
        return value

    def load_text(self, text, *, marks=()):
        self.marks = marks
        super().load_text(text)

    def get_line(self, line_index):
        line = super().get_line(line_index)
        if self.marks:
            offset = self.document.get_index_from_location((line_index, 0))
            for m in self.marks:
                if offset <= m.start < offset + len(line):
                    line.stylize("bold #7dd3fc on #213953", m.start - offset, m.end - offset)
        return line

    def _boundary(self, location, right):
        if self.marks:
            index = self.document.get_index_from_location(location)
            for m in self.marks:
                if m.start < index < m.end:
                    return self.document.get_location_from_index(m.end if right else m.start)
        return location

    def get_target_document_location(self, event):
        location = super().get_target_document_location(event)
        if self.marks:
            index = self.document.get_index_from_location(location)
            for mark in self.marks:
                if mark.start < index < mark.end:
                    edge = mark.start if index - mark.start < mark.end - index else mark.end
                    return self.document.get_location_from_index(edge)
        return location

    def clamp_visitable(self, location):
        location = super().clamp_visitable(location)
        return self._boundary(location, bool(self.marks) and location > self.cursor_location)

    def edit(self, edit):
        if self.marks:
            # Word deletes and selections can cross one or both edges of a tag.
            start = self._boundary(edit.top, False)
            end = self._boundary(edit.bottom, True)
            edit = PromptEdit(Edit(edit.text, start, end, edit.maintain_selection_offset))
        return super().edit(edit)

    def attach(self, paths, caption="", *, replace_all=False):
        # Use the cursor, preserving any selected prose when dropping only files.
        caption = caption.replace("\r\n", "\n").replace("\r", "\n").replace("\n", self.document.newline)
        start = end = self.cursor_location
        if replace_all:
            start, end = (0, 0), self.document.end
            caption = self.plain + caption
        elif caption:
            start, end = sorted(self.selection)
        used = set() if replace_all else {m.label for m in self.marks}
        existing = set() if replace_all else {m.path for m in self.marks}
        marks = []
        text = caption
        for path in paths:
            if path in existing:
                continue
            kind = "图片" if Path(path).suffix.lower() in _IMAGE_SUFFIXES else "文件"
            number = 1
            while f"[{kind} #{number}]" in used:
                number += 1
            label = f"[{kind} #{number}]"
            used.add(label)
            marks.append(FileMark(len(text), label, path))
            text += label
        if text or replace_all:
            self.history.checkpoint()
            super().edit(PromptEdit(Edit(text, start, end, False), marks))
            self.history.checkpoint()

    def on_resize(self):
        # TextArea rewraps during Resize; measure visual lines after that pass.
        self.call_after_refresh(self.fit_rows)

    def fit_rows(self):
        if not self.is_mounted or not self.size.width:
            return
        height = self.app.viewport[1]
        minimum = 1
        if self.app.panel == "composer" and not self.read_only:
            # Reserve header, footer, tools, feedback, the receipt heading with
            # its gap and three receipts. Tiny and slim panes omit the frame.
            frame = 0 if self.app.slim or self.app.screen.has_class("tiny") else 2
            limit = max(1, height - 9 - frame)
            minimum = height // 2
        else:
            limit = 6 if height >= 52 else 4 if height >= 36 else 2 if height >= 24 else 1
        rows = min(limit, max(minimum, self.wrapped_document.height))
        if rows != self.rows:
            self.rows = rows
            self.styles.height = rows
            self.app._update_budget()
            self.call_after_refresh(self.scroll_cursor_visible)

    async def on_key(self, event):
        if self.app.command_open or self.app.file_origin is not None:
            # Preserve event order across a same-batch change of editor.
            event.stop()
            event.prevent_default()
            self.app.draft_editor().post_message(events.Key(event.key, event.character))
            return
        if event.character == "/" and not self.text and not self.read_only:
            event.stop()
            event.prevent_default()
            self.app.action_commands()
            return
        if event.key not in {"enter", "ctrl+j", "shift+enter", "alt+enter"}:
            return
        event.prevent_default()
        event.stop()
        if self.read_only or self.is_disabled:
            return
        start, end = sorted(self.selection)
        row, col = start
        if event.key == "enter":
            # Fallback for terminals which encode Shift+Enter as ordinary Enter.
            if start == end and col and self.document[row][col - 1] == "\\" and col == len(self.document[row]):
                start = row, col - 1
            else:
                # Consume Enter before subsequent keystrokes can change this draft.
                await self.app._submit()
                return
        self.replace("\n", start, end, maintain_selection_offset=False)

    def remember(self):
        # Per-instance history only. Never recall attachments, paths or UI permissions.
        value = self.plain
        if not self.sent or self.sent[-1] != value:
            self.sent.append(value)
            del self.sent[:-50]
        self.recall_index = 0
        self.draft = None
        self.load_text("")

    def action_cursor_up(self, select=False):
        if (select or not self.selection.is_empty or not self.sent
                or self.wrapped_document.location_to_offset(self.cursor_location).y > 0):
            return super().action_cursor_up(select)
        if not self.recall_index:
            self.draft = self.text, self.cursor_location, self.marks
        if self.recall_index < len(self.sent):
            self.recall_index += 1
            self.load_text(self.sent[-self.recall_index])
            self.move_cursor(self.document.end)

    def action_cursor_down(self, select=False):
        if (select or not self.selection.is_empty or not self.recall_index
                or self.wrapped_document.location_to_offset(self.cursor_location).y < self.wrapped_document.height - 1):
            return super().action_cursor_down(select)
        self.recall_index -= 1
        if self.recall_index:
            self.load_text(self.sent[-self.recall_index])
            self.move_cursor(self.document.end)
        else:
            text, cursor, marks = self.draft
            self.draft = None
            self.load_text(text, marks=marks)
            self.move_cursor(cursor)


class FlowGrid(Grid):
    def on_resize(self):
        self.app.call_after_refresh(self.app._draw_pipeline)


class Station(Static, can_focus=True):
    # Clicking a station or card is navigation. Starting a text selection here
    # would repaint the entire terminal. Detail and activity text stay selectable.
    ALLOW_SELECT = False
    heading = None
    BINDINGS = [("enter,space", "choose", "筛选工位"),
                *((key, f"move_station({dx},{dy})", "移动工位")
                  for key, dx, dy in (("left", -1, 0), ("right", 1, 0), ("up", 0, -1), ("down", 0, 1)))]

    def action_move_station(self, dx, dy):
        # Follow screen positions in both the summary and the snake diagram.
        nodes = list(self.parent.query(Station))
        columns = self.app.flow_layout[1]
        row, col = divmod(nodes.index(self), columns)
        if 0 <= col + dx < columns and 0 <= row + dy < len(nodes) // columns:
            nodes[(row + dy) * columns + col + dx].focus()

    def action_choose(self):
        self.app.choose_filter(self.id.removeprefix("node-"))

    def focus_on_click(self):
        # Overview clicks send focus straight to the filtered list.
        return self.app.panel == "arch"

    def on_click(self, event):
        if event.button == 1:
            self.action_choose()

    def draw(self, heading, content, subtitle):
        # Textual invalidates the entire widget on every border title assignment.
        if self.heading != heading:
            self.heading = self.border_title = heading
        if (self.border_subtitle or "") != subtitle:
            self.border_subtitle = subtitle or None
        if self.content != content:
            self.update(content, layout=self.app.screen.has_class("summary"))


class TaskCard(Static):
    ALLOW_SELECT = False
    heading = None

    def redraw(self):
        tid = self.id.removeprefix("card-")
        task = self.app.records.get(tid)
        if task and self.content_size.width:
            # Card size comes entirely from the list's density, never its text.
            focused = self.has_class("chosen") and self.parent.has_focus
            self.set_class(focused, "cursor")
            if self.app.list_view:
                heading = None
                card = _task_row(task, self.content_size.width, self.app.id_width,
                                 compact=self.content_size.height == 1, focused=focused)
            elif self.content_size.height == 2 and self.content_size.width >= 32:
                heading, card = _framed_card(task, self.content_size.width, focused)
            else:
                heading = None
                card = _card(task, self.content_size.width, self.app.id_width, focused=focused)
            if self.heading != heading:
                self.heading = self.border_title = heading
            _paint(self, card)

    def on_resize(self):
        self.redraw()

    def on_click(self, event):
        if event.button != 1 or self.app.refocus_editor():
            return
        if self.app.split:
            self.app.detail_open = False
            if not self.parent.has_focus:
                self.parent.focus(scroll_visible=False)
        self.app.select_task(self.id.removeprefix("card-"), open_detail=not self.app.split)


class FilterButton(BoardButton):
    """Fit the counter even when a split or a third digit crowds the label."""

    BINDINGS = [("left", "change_status(-1)", "上一状态"), ("right", "change_status(1)", "下一状态")]

    def action_change_status(self, direction):
        self.app.change_status(direction, self.name_key)

    def __init__(self, name):
        self.name_key = name
        self.count = 0
        super().__init__(FILTERS[name][0], id="filter-" + name, compact=True)

    def show_count(self, count):
        self.count = count
        label = f"{FILTERS[self.name_key][0]} {count}"
        if cell_len(label) > self.size.width:
            short = {"all": "全部", "active": "进行", "attention": "处理", "ready": "确认", "merged": "合入"}
            label = f"{short[self.name_key]} {count}"
            if cell_len(label) > self.size.width:
                label = label.replace(" ", "")
            if cell_len(label) > self.size.width:
                label = short[self.name_key][0] + str(count)
        self.label = label

    def on_resize(self):
        self.show_count(self.count)


class TaskList(VerticalScroll):
    BINDINGS = [("down", "step(1)", "下一项"), ("up", "step(-1)", "上一项"),
                ("left", "change_status(-1)", "上一状态"), ("right", "change_status(1)", "下一状态"),
                ("enter", "open_task", "查看详情")]

    def action_change_status(self, direction):
        self.app.change_status(direction)

    def on_resize(self, event):
        self.call_after_refresh(self.app._list_range)
        # Reserve three complete cards even after the form or event area grows.
        dense = not self.app.list_view and (event.size.height < 12 or event.size.width < 36)
        self.set_class(dense, "dense")
        if self.has_focus and self.app.selected:
            self.call_after_refresh(self.app._reveal, self.app.selected)

    def watch_scroll_y(self, old_value, new_value):
        super().watch_scroll_y(old_value, new_value)
        if self.is_mounted:
            self.call_after_refresh(self.app._list_range)

    def action_step(self, delta):
        self.app.action_step(delta)

    def action_open_task(self):
        if self.app.selected:
            self.app.select_task(self.app.selected, open_detail=True)


class BoardScreen(Screen):
    # Focus styles, cursor and shortcut hints repaint themselves. Keep the
    # standard focus events and bindings without invalidating the whole screen.
    focused = Reactive(None, repaint=False)

    def on_mouse_up(self, event):
        # Buttons consume Click. MouseUp still bubbles from all browsing controls,
        # even when Rex opened its keyboard before delivering the tap.
        if event.button != 1 or not os.environ.get("REX_BLOCK"):
            return
        if self.app.has_composer:
            form = self.query_one("#composer")
            if form.display and form.region.contains(*event.screen_offset):
                return
        self.app.request_keyboard(False)


class TaskEntry(Vertical):
    def on_click(self, event):
        if event.button != 1 or self.app.readonly or self.app.saving:
            return
        editor = self.app.draft_editor()
        # Focus alone also happens on mount, paste, resize and after submission.
        # Only a tap in a text field (including the prompt marker) asks for IME.
        marker = editor.id == "title" and event.widget and event.widget.id in {"entry", "prompt-mark"}
        if event.widget is editor or marker:
            editor.focus()
            if not isinstance(editor, TextArea) or editor.selection.is_empty:
                self.app.request_keyboard(True)
        else:
            self.app.request_keyboard(False)


class BoardApp(App):
    """Stable inputs and cards survive polling, filtering and terminal resizes."""

    CSS_PATH = "board_gui.tcss"
    AUTO_FOCUS = None
    BINDINGS = [
        Binding("i", "compose_task", "输入任务", priority=True),
        Binding("slash", "commands", "命令", priority=True),
        ("j", "step(1)", "下一项"), ("k", "step(-1)", "上一项"),
        ("r", "refresh", "刷新"), ("0", "all", "全部"),
        ("escape", "back", "返回"), ("q", "quit", "退出"),
        *((str(n), f"station('{key}')", label)
          for n, (key, (label, _)) in enumerate(STATIONS.items(), 1)),
    ]

    def __init__(self, repo, conn=None, config=None, directory=None, publisher=None, *, panel="all",
                 workspace=False):
        super().__init__()
        if panel not in PANEL_NAMES:
            raise ValueError("未知的看板面板")
        self.panel = panel
        self.workspace = workspace
        self.has_composer = panel in {"all", "composer"}
        self.has_pipeline = panel in {"all", "arch"}
        self.has_tasks = panel in {"all", "tasks"}
        self.repo = repo
        self.config = config or load_config(repo)
        self.directory = directory or project_dir(repo)
        self.project = _text(Path(self.config["main_repo"]).name)
        self.branch = _text(self.config["target_ref"].removeprefix("refs/heads/"))
        self.conn = conn
        self.own_connection = conn is None
        self.publisher = publisher
        self.signature = None
        self.lead_badge = ""
        self.card_day = time.localtime().tm_yday
        self.seq = 0
        self.head = "—"
        self.records = {}
        self.recent = []
        self.cards = {}
        self.filtered = []
        self.selected = None
        self.detail_id = None
        self.id_width = 5
        self.refresh_error = ""
        self.access_error = ""
        self.short = False
        self.viewport = (0, 0)
        self.filter_key = "all"
        self.page = "overview"
        self.detail_open = False
        self.narrow = None
        self.flow_layout = None
        self.focused_station = None
        self.slim = False
        self.split = False
        self.readonly = not self._can_add()
        self.can_attach = self.has_composer and not self.readonly and models.role_from_env() == "human"
        self.file_origin = None
        self.pending_paste = ""
        self.pending_prose = ""
        self.saving = False
        self.owned_paths = []
        self.ui_scope = "none"
        self.command_open = False
        self._keyboard_pending = None
        self._keyboard_busy = False
        self._keyboard_requested = False

    def request_keyboard(self, visible):
        if (self.readonly or (visible and not self.has_composer)
                or not os.environ.get("REX_BLOCK") or not os.environ.get("REX_SERVER")):
            return
        if self._keyboard_busy and visible == self._keyboard_requested:
            return
        self._keyboard_requested = visible
        self._keyboard_pending = visible
        if not self._keyboard_busy:
            self._keyboard_busy = True
            self.run_worker(self._sync_keyboard())

    def dismiss_keyboard(self):
        if self._keyboard_requested:
            self.request_keyboard(False)

    async def _sync_keyboard(self):
        # Serialize requests without blocking input. A quick tap then Esc must
        # finish hidden even if Rex is still handling the first request.
        try:
            while self._keyboard_pending is not None:
                visible, self._keyboard_pending = self._keyboard_pending, None
                await asyncio.to_thread(RexBridge(timeout=1).board_keyboard, visible)
        finally:
            self._keyboard_busy = False

    def on_app_focus(self):
        # A pane switch can carry an already open keyboard into a browsing pane.
        if not self.has_composer or self.page != "overview" or self.detail_open:
            self.request_keyboard(False)

    def draft_editor(self):
        if self.file_origin is not None:
            return self.query_one("#file-paths", FileEditor)
        if self.command_open:
            return self.query_one("#command", CommandInput)
        return self.query_one("#title", TaskPrompt)

    async def on_event(self, event):
        # Rex Composer sends paths, message and Return, sometimes in a single
        # terminal read. Route the paste BEFORE Textual dispatches the next key.
        if (isinstance(event, (events.Paste, events.Key)) and not event.is_forwarded
                and self.has_composer and not self.readonly and not self.saving
                and isinstance(self.screen, BoardScreen)):
            if isinstance(event, events.Paste) and event.text:
                self._show_composer()
                editor = self.draft_editor()
                if self.focused is not editor:
                    self.screen.set_focus(editor)
            elif (isinstance(event, events.Key) and event.is_printable
                  and not event.character.isascii() and self.page == "overview"
                  and not self.detail_open and not self.command_open and self.file_origin is None
                  and self.focused is not None and self.focused.id in ("tasks", "recent-scroll")):
                # Some IMEs commit individual characters instead of a paste.
                # Keep ASCII list shortcuts and explicit detail navigation intact.
                self.action_compose_task()
        await super().on_event(event)

    def action_focus_next(self):
        self.screen.focus_next(self._tab_targets())

    def action_focus_previous(self):
        self.screen.focus_previous(self._tab_targets())

    def _tab_targets(self):
        if self.file_origin is not None:
            return "#file-box *"
        return "#command-box *" if self.command_open else "*"

    def get_default_screen(self):
        return BoardScreen()

    @staticmethod
    def _can_add():
        try:
            models.authorize("add")
            return "REX_FLOW_ATTEMPT_TOKEN" not in os.environ
        except PermissionError:
            return False

    def compose(self) -> ComposeResult:
        yield Static(id="header")
        if self.panel == "all":
            with Horizontal(id="tabs"):
                for key, label in (("overview", "总览"), ("architecture", "架构"), ("tasks", "任务")):
                    yield BoardButton(label, id=f"tab-{key}", compact=True)
        if self.has_composer:
            yield from self._compose_form()
        if self.panel == "composer":
            yield Static(" 最近加入", id="recent-heading")
            with VerticalScroll(id="recent-scroll"):
                yield Static(id="recent", markup=False)
        if self.has_pipeline:
            yield from self._compose_pipeline()
        if self.has_tasks:
            yield from self._compose_tasks()
        yield Static(id="shortcuts")

    def _compose_form(self):
        with TaskEntry(id="composer"):
            with Horizontal(id="entry"):
                yield Static("❯", id="prompt-mark")
                hint = "描述任务或拖入图片" if self.can_attach else "描述任务"
                yield TaskPrompt(placeholder=hint, compact=True, tab_behavior="focus",
                                 highlight_cursor_line=False, id="title", read_only=self.readonly,
                                 disabled=self.readonly)
            with Horizontal(id="tools"):
                yield Static(id="form-hint", markup=False)
                yield BoardButton("Enter 入队", compact=True, id="add", disabled=self.readonly)
                yield BoardButton("Shift+Enter 换行", compact=True, id="newline-hint", disabled=self.readonly)
                yield BoardButton("/ 更多命令", compact=True, id="commands", disabled=self.readonly)
            with Vertical(id="command-box", disabled=self.readonly):
                with Horizontal():
                    yield CommandInput(compact=True, id="command", select_on_focus=False)
                    yield BoardButton("确认", compact=True, id="apply-command")
                    yield BoardButton("取消", compact=True, id="cancel-command")
                with Horizontal():
                    yield BoardButton("/paths 路径", compact=True, id="cmd-paths")
                    yield BoardButton("/scope 界面", compact=True, id="cmd-scope")
                    if self.can_attach:
                        yield BoardButton("/files 附件", compact=True, id="cmd-files")
                yield Static(id="command-help", markup=False)
            if self.can_attach:
                with Vertical(id="file-box"):
                    yield Static("Rex 发送文件或粘贴路径 · 每行一个", id="file-help")
                    yield FileEditor(placeholder="主机绝对路径", compact=True, tab_behavior="focus",
                                      highlight_cursor_line=False, id="file-paths")
                    with Horizontal():
                        yield BoardButton("确认附件", id="accept-files", compact=True)
                        yield BoardButton("清空", id="clear-files", compact=True)
                        yield BoardButton("作为文本", id="literal-files", compact=True)
                        yield BoardButton("取消", id="cancel-files", compact=True)
                    yield Static("", id="file-error", markup=False)
            yield Static(id="status", markup=False)

    def _compose_pipeline(self):
        with Vertical(id="pipeline"):
            with FlowGrid(id="flow"):
                for key in STATIONS:
                    yield Station(id=f"node-{key}")
                for n in range(7):
                    yield Static(id=f"link-{n}", classes="link")
            with Vertical(id="activity"):
                yield Static(id="telemetry")
                yield Static(id="events")

    def _compose_tasks(self):
        with Horizontal(id="workspace"):
            with Vertical(id="kanban"):
                yield Static(" 任务列表  ──────────────────────────────────────", id="list-heading")
                with Horizontal(id="filters"):
                    for key in FILTERS:
                        yield FilterButton(key)
                with TaskList(id="tasks"):
                    yield Static("暂无任务", id="empty")
                yield Static(id="list-range")
                if self.panel == "all":
                    history = Static(id="history", markup=False)
                    history.border_title = Text("最近动态 · 全局", "bold " + INK)
                    yield history
            with Vertical(id="detail"):
                with Horizontal(id="detail-heading"):
                    yield BoardButton("‹ 返回", compact=True, id="back")
                    yield Static("任务详情", id="detail-title")
                with VerticalScroll(id="detail-scroll"):
                    yield Static(id="detail-body", markup=False)

    def on_mount(self):
        if self.own_connection:
            self.conn = board.open_reader(self.config, self.directory)
        for button in self.query("#filters Button, #composer Button, #back"):
            # One-cell gutters separate controls even when a label fills its button.
            button.styles.line_pad = 0
        self.screen.add_class("panel-" + self.panel)
        if self.has_composer:
            self.query_one("#composer").border_title = Text("新建任务", "bold " + CYAN)
        if self.has_composer:
            self._form_hint()
        self._arrange(self.size.width, self.size.height)
        self.refresh_board()
        if self.panel == "composer" and not self.readonly:
            self.query_one("#title").focus()
        else:
            self.action_back()
        self.set_interval(board.POLL_SECONDS, self.refresh_board)
        if self.has_pipeline:
            self.set_interval(board.POLL_SECONDS, self._poll_head)
            self.call_after_refresh(self._poll_head)
        if self.workspace and self.panel == "arch" and not self.readonly:
            self._check_listener()
            self.set_interval(15, self._check_listener)

    def _check_listener(self):
        if self.lead_badge != "离线":
            return
        def recover():
            try:
                lead.recover_listener(self.config["main_repo"], self.directory)
            except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
                # Rex can restore the Agent after the board. Keep the offline
                # badge visible and retry later, without blocking user input.
                pass
        self.run_worker(recover, thread=True, group="listener", exclusive=True)

    def on_unmount(self):
        if self.own_connection and self.conn is not None:
            self.conn.close()

    async def _poll_head(self):
        # The target may move without a rex-flow event. Keep Git off the input loop.
        try:
            head = (await asyncio.to_thread(git, self.config["main_repo"],
                                            "rev-parse", "--verify", self.config["target_ref"]))[:7]
        except GitError:
            head = "—"
        if self.is_running and head != self.head:
            self.head = head
            self._draw_header()
            self._draw_pipeline()

    def refresh_board(self):
        try:
            if not self.readonly:
                badge = lead.badge(self.directory)
                if badge != self.lead_badge:
                    self.lead_badge = badge
                    self._draw_header()
            version = self.conn.execute("PRAGMA data_version").fetchone()[0]
            seq = self.conn.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            if (version, seq) != self.signature:
                if self.readonly:
                    self.seq, tasks, self.recent = self._worker_snapshot()
                else:
                    self.seq, tasks, self.recent = board.gui_snapshot(
                        self.conn, self.directory, panel=self.panel)
                if self.has_tasks:
                    self._reconcile_cards(tasks)
                    self._draw_tasks()
                else:
                    self.records = {t["task_id"]: t for t in tasks}
                self._draw_header()
                if self.has_pipeline:
                    self._draw_pipeline()
                if self.panel == "composer":
                    self._draw_recent()
                self.signature = (version, seq)
            # A quiet WAL must not leave yesterday's tasks looking like today's.
            today = time.localtime().tm_yday
            if self.panel == "composer" and today != self.card_day:
                self.card_day = today
                self._draw_recent()
            if self.has_tasks and today != self.card_day:
                self.card_day = today
                for tid, card in self.cards.items():
                    card.redraw()
            if self.publisher and not self.readonly:
                self.publisher.update(list(self.records.values()))
            if self.refresh_error:
                self.refresh_error = ""
                self._draw_header()
            return True
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.refresh_error = "刷新失败 · " + _text(exc)
            self._draw_header()
            return False

    def _worker_snapshot(self):
        try:
            role = models.authorize("show")
            token = os.environ.get("REX_FLOW_ATTEMPT_TOKEN")
            if token and role in {"coder", "reviewer", "verifier"}:
                with Database(self.repo, readonly=True) as db:
                    snapshot = board.worker_snapshot(db, role, token)
                    self.access_error = ""
                    return snapshot
        except PermissionError:
            pass
        self.access_error = "当前角色只读 · 任务令牌已失效"
        return 0, [], []

    def on_resize(self, event):
        if self.narrow is not None:
            self._arrange(event.size.width, event.size.height)

    def _arrange(self, width, height):
        focused = self.focused
        self.viewport = width, height
        self.narrow = width < (70 if self.panel == "arch" else 96)
        self.split = width >= 100
        if not self.narrow:
            self.page = "overview"
        if self.has_tasks and self.detail_open and not self.split:
            focused = self.query_one("#detail-scroll")
        self.slim = width < 42 and self.panel != "all"
        self.screen.set_class(width < 42, "wrap-filters")
        self.screen.set_class(self.narrow, "narrow")
        self.screen.set_class(self.split, "split")
        self.screen.set_class(self.slim, "slim")
        self.screen.set_class(width < 64, "compact-tools")
        self.screen.set_class(height >= 36, "tall")
        self.screen.set_class(height >= (18 if self.panel == "composer" else 24), "roomy")
        self.screen.set_class(height < 16, "tiny")
        self._show_page()
        if self.has_composer:
            self.query_one("#title", TaskPrompt).fit_rows()
            self._form_hint()
        if self.has_tasks:
            self._draw_detail(self.detail_id)
            self.call_after_refresh(self._list_range)
        if self.panel == "composer":
            self._draw_recent()
        if focused:
            if self.detail_open and focused.id in {"back", "detail-scroll"}:
                self.query_one("#detail-scroll").focus(scroll_visible=False)
            elif not self.narrow and (focused.id or "").startswith("tab-"):
                self.action_back()
            elif focused.id == "tasks" and self.selected:
                self.call_after_refresh(self._reveal, self.selected)

    def _budget(self):
        # Reserve three rows per card, plus filters, header, footer and optional tabs.
        width, height = self.viewport
        form = 0
        if self.has_composer and self.query_one("#composer").display:
            if self.file_origin is not None:
                form = 7
            elif self.command_open:
                form = 3
            else:
                form = 1 + self.query_one("#title", TaskPrompt).rows + int(self.query_one("#status").display)
            if self.screen.has_class("tall") and (self.split or self.narrow):
                form += 2
        available = height - form - int(bool(self.narrow)) - 3 - 9
        overview = self.panel == "all" and self.page == "overview"
        self.short = height < 28 or (overview and available < 12)
        self.screen.set_class(self.short, "short")
        self.screen.set_class(overview and self.query_one("#status").display, "has-status")
        self.screen.set_class(overview and width >= 116 and height >= 36, "wide")
        self.screen.set_class(overview and width >= 116 and height >= 52, "spacious")
        self.screen.set_class(self.panel == "arch" and width >= 70 and height >= 17, "quad")
        self.screen.set_class(overview and self.narrow and width >= 38 and available >= 18, "phone-flow")
        self.screen.set_class(overview and available < (6 if self.narrow else 4), "omit-events")
        # Never pay for horizontal borders with task rows or the last visible event.
        if self.has_pipeline:
            if self.narrow:
                framed = self.screen.has_class("phone-flow") or (not self.slim and not overview and not self.short)
            elif overview:
                # Leave four rows for telemetry/events and two for margins.
                framed = not self.short and available >= (17 if height >= 36 else 15)
            else:
                framed = height >= 14  # 9 flow + header/footer + telemetry + two events
            self.screen.set_class(framed, "framed")
            self.screen.set_class(not framed, "compact-stations")

    def _layout_flow(self):
        # Overview reads left to right. The expanded diagram snakes along the arrows.
        summary = ((self.narrow or self.short) and self.panel == "all" and self.page == "overview"
                   and not self.screen.has_class("phone-flow"))
        self.screen.set_class(summary, "summary")
        columns = 1 if self.slim else 2 if self.narrow else 4
        width, _ = self.viewport
        layout = (summary, columns, width)
        if self.flow_layout == layout:
            return
        self.flow_layout = layout
        grid = self.query_one("#flow")
        keys = list(STATIONS)
        order = []
        for i in range(8):
            row, col = divmod(i, columns)
            index = row * columns + (columns - 1 - col if row % 2 and not summary else col)
            order.append(self.query_one("#node-" + keys[index]))
            if i == 7:
                break
            link = self.query_one(f"#link-{i}", Static)
            link.display = columns != 1 and not summary
            down = col == columns - 1
            link.styles.column_span = columns * 2 - 1 if down else 1
            if down:
                # Center the turn over the outer track, allowing for the 3-cell links.
                track = 0 if row % 2 else columns - 1
                left = (width + 3) * track // columns
                right = (width + 3) * (track + 1) // columns - 3
                center = (left + right) // 2
                link.update(" " * center + "▼")
            else:
                link.update("◀──" if row % 2 else "──▶")
            order.append(link)
        for i, widget in enumerate(order):
            grid.move_child(widget, before=i)

    @property
    def list_view(self):
        return self.panel == "tasks" or self.page == "tasks"

    def _show_page(self):
        detail = self.detail_open and not self.split
        architecture = self.page == "architecture"
        if self.panel == "all":
            self.screen.set_class(architecture, "architecture")
            self.query_one("#tabs").display = self.narrow and not detail
            for tab in self.query("#tabs Button"):
                tab.set_class(tab.id == "tab-" + self.page, "chosen")
            self.query_one("#composer").display = self.page == "overview" and not detail
            self.query_one("#pipeline").display = self.page != "tasks" and not detail
            self.query_one("#workspace").display = not architecture or detail
        if self.has_tasks:
            self.screen.set_class(self.list_view, "list-view")
            self.screen.set_class(self.list_view and self.viewport[0] >= 72, "one-line")
            self.query_one("#kanban").display = not detail
            self.query_one("#detail").display = self.split or detail
            self.query_one("#back").display = detail
        self._budget()
        self._shortcuts()
        self._draw_header()
        if self.has_pipeline:
            self._layout_flow()
            self._draw_pipeline()

    def on_descendant_focus(self, event):
        # A queued focus change can arrive while Textual unmounts the panes.
        if not self.is_running or self.narrow is None:
            return
        focus = event.widget
        if not isinstance(focus, (Input, TextArea, BoardButton)):
            self.dismiss_keyboard()
        if self.has_tasks:
            if focus.id == "detail-scroll" and not self.detail_open and self.selected:
                self.detail_open = True
                self.detail_id = self.selected
            elif focus.id == "tasks" and self.split and self.detail_open:
                self.detail_open = False
                self._draw_detail(self.selected)
            if self.selected in self.cards:
                self.cards[self.selected].redraw()
            self._detail_heading()
        station = focus if isinstance(focus, Station) else None
        if self.has_pipeline and self.focused_station != station:
            self.focused_station = station
            self._draw_pipeline()
        self._shortcuts()

    def _shortcuts(self):
        focus = self.focused
        key = focus.id if focus else None
        quit_hint = " · q 退出"
        if self.file_origin is not None:
            quit_hint = ""
            hints = "Tab 切换 · Enter 换行 · Esc 取消" if key == "file-paths" else "Enter 确认 · Esc 取消"
        elif self.command_open:
            quit_hint = ""
            hints = "Enter 确认 · Esc 取消 · Tab 切换"
        elif key == "title":
            quit_hint = ""
            hints = "Ctrl+J 换行 · Esc 返回 · ↑↓ 历史 · Tab 切换"
        elif self.panel == "composer":
            hints = "只读" if self.readonly else "i 输入 · Tab 切换"
        elif self.panel == "arch" or self.page == "architecture":
            hints = ("1–8 本窗事件" if self.panel == "arch" else "点工位看任务 · 1–8 筛选") + " · 0 全部"
        elif self.detail_open and (not self.split or key == "detail-scroll"):
            hints = "Esc 返回 · ↑↓ 滚动"
            if self.detail_id in self.filtered:
                hints += " · j/k 切换任务"
        elif isinstance(focus, FilterButton):
            hints = "←→ 状态 · Enter 筛选 · 0 全部"
        elif self.list_view:
            hints = "←→ 状态 · j/k 选任务 · Enter 详情 · 0 全部"
        else:
            hints = "j/k 选任务 · Enter 详情"
            if isinstance(focus, Station):
                hints = "Enter 筛工位 · 1–8 工位"
            elif isinstance(focus, BoardButton):
                hints = "Enter " + str(focus.label) + " · Tab 切换"
            if self.has_composer and not self.readonly:
                hints += " · i 输入"
            if self.viewport[0] >= 90:
                hints += " · 1–8 工位 · r 刷新"
            hints += " · 0 全部"
        label = "› "
        for item in hints.split(" · "):
            part = (" · " if label != "› " else "") + item
            if cell_len(label + part + quit_hint) <= self.viewport[0]:
                label += part
        shortcuts = Text(label + quit_hint, MUTED)
        shortcuts.highlight_regex(r"(?<=› |· )\S+", style="bold " + CYAN + " on #213953")
        _paint(self.query_one("#shortcuts", Static), shortcuts)

    def _draw_recent(self):
        items = list(self.records.values())[:3]
        width = self.viewport[0] - (0 if self.slim else 2)
        id_width = max([5] + [len(task["task_id"]) for task in items])
        lines = [_headline(task, width, id_width, receipt=True) for task in items]
        self.query_one("#recent", Static).update(Text("\n").join(lines) if lines else "暂无任务")

    def on_click(self, event: events.Click):
        if self.lead_badge and event.widget and event.widget.id == "header":
            self.notify("在 Rex 快捷操作中选择「管理 Lead」可重连或交接", title="Lead " + self.lead_badge)

    def _draw_header(self):
        header = Text()
        title = PANEL_NAMES[self.panel]
        if self.filter_key != "all":
            key = self.filter_key
            scope = STATION_NAMES[key] if key in STATIONS else FILTERS[key][0]
            title = ("本窗事件" if self.panel == "arch" else "任务") + f" · {scope} · 0 清除"
        if self.refresh_error or self.access_error:
            header.append(self.refresh_error or self.access_error, RED)
        elif self.panel in {"arch", "composer"}:
            header.append(" " + title, INK)
            if self.panel == "arch" and self.filter_key == "all":
                header.append(" · 全局最近 20 条", MUTED)
        else:
            if not self.narrow:
                header.append(" rex-flow ", "bold #0b1220 on " + CYAN if self.panel == "all" else CYAN)
            header.append(" " + title + " ", INK)
            stamp = f" #{self.seq}" if self.narrow else f" · seq {self.seq}"
            badge = "  Lead " + self.lead_badge if self.lead_badge else ""
            room = self.viewport[0] - header.cell_len - Text(stamp + badge).cell_len
            if room < 8:
                room += cell_len(stamp)
                stamp = ""
            if room > 0:
                project = self.project + " / " + self.branch
                if self.has_pipeline and self.head != "—":
                    project += "  " + self.head
                header.append_text(_fit(project, room, INK))
                header.append(" " * max(0, room - cell_len(project)) + stamp, MUTED)
        if self.lead_badge and not (self.refresh_error or self.access_error):
            label = "  Lead " + self.lead_badge
            if header.cell_len + cell_len(label) <= self.viewport[0]:
                color = {"在线": GREEN, "离线": RED, "未绑定": MUTED}.get(self.lead_badge, AMBER)
                header.append(label, color)
        _paint(self.query_one("#header", Static), header)

    def _draw_pipeline(self):
        counts = Counter(t["state"] for t in self.records.values())
        groups = {key: [] for key in STATIONS}
        for task in self.records.values():
            groups[_station(task)].append(task)
        attention = sum(FILTERS["attention"][1](t) for t in self.records.values())
        coders = sum(t["active"] == "coder" for t in self.records.values())
        coder = f"{coders}/{self.config['max_parallel_coders']}"
        busy = any(t["active"] == "verifier" for t in self.records.values())
        verify = f"{int(busy)}/1"
        base = f"{self.branch} @ {self.head}"
        last = time.strftime("%H:%M:%S", time.localtime(self.recent[0]["created_at"])) if self.recent else "—"
        active = sum(FILTERS["active"][1](task) for task in self.records.values())
        totals = f"总 {len(self.records)} · 活 {active} · 阻 {counts['blocked']}"
        framed = self.screen.has_class("framed")
        spacious = self.screen.has_class("spacious")
        for n, key in enumerate(STATIONS, 1):
            node = self.query_one("#node-" + key, Station)
            items = groups[key]
            tone = _tone({_display_state(t) for t in items})
            _set_tone(node, tone)
            chosen = self.filter_key == key
            node.set_class(chosen, "chosen")
            width, rows = node.content_size
            if not width:
                continue  # FlowGrid.on_resize will draw once the tracks are known.
            if self.narrow and self.screen.has_class("summary") and not self.short:
                # Auto-sized grid rows collapse when neither station has a second line.
                rows = 2
            total = len(items)
            mark = "›" if node.has_focus else " "
            if spacious:
                heading = Text(f"{n:02}  {STATION_NAMES[key]}", "bold " + INK)
                line = _station_preview(key, items, width, tone, mark, counts, active,
                                        attention, last, coder, verify)
                node.draw(heading, line, "筛选中" if chosen else "")
                continue
            metric = str(total)
            info = _ids(items, width - 1)
            extra = ""
            if key == "lead":
                metric = str(len(self.records))
                info = totals
                if cell_len(info) > width - 1:
                    info = f"总{len(self.records)} 活{active} 阻{counts['blocked']}"
                extra = f"最近 {last}"
            elif key == "merge" and total:
                queue = sum(bool(t.get("queued_op")) for t in items)
                pending = counts["ready_to_merge"] - queue
                metric = f"待{pending} 已{counts['merged']}"
                info = f"队{queue} 中{counts['merging']} 共{total}"
                extra = _ids(items, width - 1)
            elif key == "coder" and total:
                extra = f"占用 {coder}"
            elif key == "verifier" and total:
                extra = f"占用 {verify} 排队 {counts['verify_queued']}"
            symbol, color, _ = TONES[tone]
            if tone == "idle" and (key == "lead" or node.has_focus):
                color = INK
            name = STATION_NAMES[key]
            if key == "prepare" and any(_badge(t).plain == "变基冲突" for t in items):
                name = "变基冲突"
            if key == "coder" and items and all(t["state"] == "coding" for t in items):
                name = "编写中"
            if framed and rows > 1:
                en = ("LEAD", "QUEUE", "CODER", "PREPARE", "REVIEW", "VERIFY", "ACCEPT", "MERGE")[n-1]
                heading = Text.assemble((f"{n:02} {en}", color))
            else:
                heading = None
            prefix = mark if framed and rows > 1 else f"{mark}{n} "
            if total and key != "lead" and not self.screen.has_class("phone-flow"):
                prefix += symbol + " "
            if cell_len(prefix + name + " " + metric) > width:
                name = STATION_NAMES[key]
            if key == "merge" and total and rows == 1 and (queue or counts["merging"]):
                metric = f"待{pending} 队{queue} 中{counts['merging']} 已{counts['merged']}"
                if cell_len(prefix + name + metric) + 1 > width:
                    metric = " ".join(x for x in metric.split() if x[1:] != "0")
            if framed and rows == 1 and key == "merge" and cell_len(prefix + name + " " + metric) > width:
                # Four nonzero merge states need the whole inner line on a phone.
                heading = Text.assemble((prefix + name, "bold " + color))
                prefix, name = "", ""
            if key != "lead" and cell_len(prefix + name + " " + metric) > width:
                metric = str(total)
            line = Text()
            line.append(prefix + name, "bold " + color if node.has_focus or total else color)
            gap = max(1, width - cell_len(prefix + name + metric) - 1) if framed else 1
            line.append(" " * gap)
            line.append(metric, "bold " + color)
            if key == "merge" and total:
                line.highlight_regex(r"已[1-9]\d*", style="bold " + GREEN)
            if rows == 1 and total and key != "lead" and not framed:
                room = width - line.cell_len - 1
                ids = _ids(items, room)
                if cell_len(ids) <= room:
                    line.append(" " + ids, MUTED)
            if framed and rows >= 2 and not info:
                info = "空闲"
            if self.screen.has_class("quad") and key == "lead":
                info, extra = f"进行中 {active}", f"阻塞 {counts['blocked']}"
            if key == "prepare" and tone == "error" and rows >= 2:
                conflict = next((t for t in items if (t["blocked_reason"] or "").startswith("rebase_conflict ")), None)
                if conflict:
                    summary = _human_reason(conflict, 80, compact=True)
                    extra = summary.split(" ×")[-1] + " 个文件" if " ×" in summary else "变基冲突"
                    if rows == 2 and cell_len(info + extra) + 4 < width:
                        info += "   " + extra
            if rows >= 2 and info:
                line.append("\n " + info, INK if tone == "error" else MUTED)
            if rows >= 3 and extra:
                line.append("\n " + extra, MUTED)
            selected = node.has_focus or self.filter_key == key
            show_time = framed and selected and items and key != "lead"
            subtitle = f"更新 {items[0]['time'][-8:]}" if show_time else ""
            node.draw(heading, line, subtitle)
        if spacious:
            history = self.query_one("#history", Static)
            width = history.content_size.width
            lines = [_event_line(e, width, seq_width=len(str(self.seq))) for e in self.recent]
            _paint(history, Text("\n").join(lines) if lines else "暂无事件")
            return
        queued = counts["verify_queued"]
        capacity = self.config["max_parallel_coders"]
        slots = "▓" * min(coders, 8) + "░" * max(0, min(capacity, 8) - coders)
        verifier_slot = "▓" if busy else "░"
        telemetry = Text()
        wide = self.screen.has_class("wide")
        if self.screen.has_class("phone-flow"):
            telemetry.append(f" 编写 {coder}   验证 {verify}", INK)
            summary = f"需处理 {attention}   阻塞 {counts['blocked']} "
            telemetry.append(" " * max(1, self.size.width - telemetry.cell_len - cell_len(summary)) + summary, AMBER)
            telemetry.highlight_regex(r"阻塞 [1-9]\d*", style=RED)
        elif wide:
            telemetry.append(" 运行概况             ", INK)
            telemetry.append(f"编写 {coder} {slots}\n", CYAN)
            telemetry.append(f" 需处理 {attention}  ", AMBER)
            telemetry.append(f"阻塞 {counts['blocked']}    ", RED if counts["blocked"] else MUTED)
            telemetry.append(f"验证 {verify} {verifier_slot}", MUTED)
        elif self.slim:
            telemetry.append_text(_fit(" " + base, self.size.width, CYAN))
            telemetry.append(f"\n 编写 {coder}{slots[:2]} 验证 {verify}{verifier_slot}", MUTED)
            telemetry.append(f"\n 需人工处理 {attention} 项", AMBER if attention else MUTED)
        else:
            compact = self.short and self.panel == "all" and self.page == "overview"
            status = f" · 需处理 {attention} · 阻 {counts['blocked']}"
            usage = f"Coder {coder} {slots} · Verifier {verify} {verifier_slot} 排队 {queued}"
            stacked = self.narrow and not compact
            room = self.size.width - Text(status).cell_len - (0 if stacked else Text(usage).cell_len + 2)
            if room < 8:
                usage = f"编写 {coder} 验证 {verify}"
                room = self.size.width - Text(status + usage).cell_len - 2
            telemetry.append_text(_fit(" " + base, room, CYAN))
            telemetry.append(status, AMBER if attention else MUTED)
            telemetry.append(("\n " if stacked else "  ") + usage, INK)
        _paint(self.query_one("#telemetry", Static), telemetry)
        events = self.recent
        scoped = self.panel == "arch" and self.filter_key in STATIONS
        if scoped:
            visible = {t["task_id"] for t in self.records.values() if self._matches_filter(t)}
            events = [e for e in events if e["task_id"] in visible]
        lines = []
        for e in events:
            prefix = "全局最近 · " if not lines and self.panel == "all" and self.filter_key != "all" else ""
            width = self.viewport[0] - (44 if wide else 2) - Text(prefix).cell_len
            line = Text()
            line.append(prefix, MUTED)
            line.append_text(_event_line(e, width))
            lines.append(line)
        empty = "最近 20 条中无匹配" if scoped else "暂无事件"
        _paint(self.query_one("#events", Static), Text("\n").join(lines) if lines else empty)

    def _reconcile_cards(self, tasks):
        listing = self.query_one("#tasks")
        cursor = self.cards.get(self.selected)
        if listing.has_focus and cursor and listing.region.overlaps(cursor.region):
            offset = cursor.region.y - listing.region.y
            self.call_after_refresh(self._reveal, self.selected, offset)
        previous = self.records
        old_width = self.id_width
        self.id_width = max([5] + [len(task["task_id"]) for task in tasks])
        self.records = {t["task_id"]: t for t in tasks}
        for tid in self.cards.keys() - self.records.keys():
            self.cards.pop(tid).remove()
        # The first child is the empty-state label. Keep existing cards mounted
        # across snapshots, including when a new event changes their sort order.
        for index, (tid, task) in enumerate(self.records.items(), 1):
            card = self.cards.get(tid)
            if card is None:
                card = self.cards[tid] = TaskCard(id="card-" + tid)
                listing.mount(card)
            elif previous.get(tid) != task or self.id_width != old_width:
                card.redraw()
            _set_tone(card, _tone({_display_state(task)}))
            if listing.children[index] is not card:
                listing.move_child(card, before=index)

    def _matches_filter(self, task):
        if self.filter_key == "lead":
            return task["state"] not in models.TERMINAL_STATES
        if self.filter_key in STATIONS:
            return _station(task) == self.filter_key
        return FILTERS[self.filter_key][1](task)

    def _draw_tasks(self):
        key = self.filter_key
        for name, (_, include) in FILTERS.items():
            button = self.query_one("#filter-" + name, FilterButton)
            button.show_count(sum(include(t) for t in self.records.values()))
            button.set_class(key == name, "chosen")
        self.filtered = [tid for tid, task in self.records.items() if self._matches_filter(task)]

        empty = self.query_one("#empty", Static)
        empty.display = not self.filtered
        message = "暂无任务，输入标题即可加入队列" if self.has_composer and not self.readonly else "暂无任务"
        empty.update("此筛选下暂无任务 · 0 全部" if self.records else message)
        visible = set(self.filtered)
        alternate = set(self.filtered[1::2])
        for tid, card in self.cards.items():
            card.display = tid in visible
            card.set_class(tid in alternate, "alternate")
        cursor = self.detail_id if self.detail_open and self.detail_id in visible else self.selected
        selected = cursor if cursor in visible else next(iter(self.filtered), None)
        self.select_task(selected, reveal=False, preserve_detail=self.detail_open)
        self.call_after_refresh(self._list_range)
        self._shortcuts()

    def _list_range(self):
        label = self.query_one("#list-range", Static)
        listing = self.query_one("#tasks")
        if not label.is_on_screen or not self.filtered or not listing.size.height:
            _paint(label, "")
            return
        height = self.cards[self.filtered[0]].outer_size.height
        if not height:
            return
        top = int(listing.scroll_y)
        first = top // height + 1
        end = min(len(self.filtered), (top + listing.size.height + height - 1) // height)
        stamp = f"  第 {first}–{end} 条 / 共 {len(self.filtered)} 条"
        hint = "↓ 继续浏览  " if end < len(self.filtered) else ""
        _paint(label, stamp + " " * max(1, label.size.width - cell_len(stamp + hint)) + hint)

    def _reveal(self, tid, offset=None):
        listing = self.query_one("#tasks")
        if listing.has_focus and self.selected == tid and tid in self.cards:
            card = self.cards[tid]
            if offset is None:
                card.scroll_visible(animate=False)
            else:
                # Keep the old reading line when possible, clamped to the viewport.
                offset = min(max(0, offset), max(0, listing.size.height - card.region.height))
                listing.scroll_to(y=card.virtual_region.y - offset, animate=False)

    def _detail_heading(self):
        label = "任务详情"
        if self.detail_id:
            label += " · " + self.detail_id
        if self.detail_open and self.detail_id and self.detail_id not in self.filtered:
            label = self.detail_id + " · 已移出当前筛选 · 返回列表"
        if self.query_one("#detail-scroll").has_focus:
            label = "› " + label
        title = self.query_one("#detail-title", Static)
        content = Text(label, CYAN)
        if title.content != content:
            title.update(content)

    def _draw_detail(self, tid):
        # A missing authorized record is never replaced while reading the detail.
        tid = tid if tid in self.records else None
        if tid != self.detail_id:
            self.query_one("#detail-scroll").scroll_home(animate=False)
        self.detail_id = tid
        self._detail_heading()
        body = self.query_one("#detail-body", Static)
        spacious = self.split and (self.viewport[1] >= 36 or self.panel == "tasks" and self.viewport[1] >= 24)
        content = _details(self.records[tid], spacious=spacious) if tid else "请选择一条任务"
        if content != body.content:
            body.update(content)

    def select_task(self, tid, *, open_detail=False, reveal=True, preserve_detail=False):
        if open_detail and self.refocus_editor():
            return
        if self.selected != tid:
            if self.selected in self.cards:
                old = self.cards[self.selected]
                old.remove_class("chosen")
                old.redraw()
            self.selected = tid
            if tid:
                self.cards[tid].add_class("chosen")
                self.cards[tid].redraw()
        if open_detail:
            self.detail_open = True
        if not open_detail or self.detail_id != tid:
            self._draw_detail(self.detail_id if preserve_detail else tid)
        if tid and reveal and (self.split or not self.detail_open):
            self.cards[tid].scroll_visible(animate=False)
        if open_detail:
            if not self.split:
                self._show_page()
            self.query_one("#detail-scroll").focus(scroll_visible=False)

    def change_status(self, direction, current=None):
        keys = list(FILTERS)
        key = current or self.filter_key
        index = keys.index(key) if key in keys else 0
        self.choose_filter(keys[(index + direction) % len(keys)])

    def choose_filter(self, key):
        if self.panel == "composer" or self.refocus_editor():
            return
        self.filter_key = "all" if key == self.filter_key and key in STATIONS else key
        if self.page == "architecture":
            self.page = "tasks" if self.narrow else "overview"
            self._show_page()
        else:
            self._draw_header()
            if self.has_pipeline:
                self._draw_pipeline()
        if not self.has_tasks:
            return
        self._draw_tasks()
        if self.detail_open:
            scroll = self.query_one("#detail-scroll")
            if not scroll.has_focus:
                scroll.focus(scroll_visible=False)
        else:
            listing = self.query_one("#tasks")
            if not listing.has_focus:
                listing.focus()
            self.call_after_refresh(self._reveal, self.selected)

    def action_station(self, key):
        self.choose_filter(key)

    def action_all(self):
        self.choose_filter("all")

    def action_step(self, delta):
        if self.refocus_editor() or (self.detail_open and self.detail_id not in self.filtered):
            return
        if self.selected and self.page != "architecture":
            index = self.filtered.index(self.selected)
            tid = self.filtered[max(0, min(index + delta, len(self.filtered) - 1))]
            self.select_task(tid)
            if not self.detail_open:
                listing = self.query_one("#tasks")
                if not listing.has_focus:
                    listing.focus()

    def action_back(self):
        self.dismiss_keyboard()
        if self.command_open:
            self._close_command()
            return
        if self.file_origin is not None:
            self.close_files(False)
            return
        if self.panel == "composer":
            self.query_one("#recent-scroll").focus()
            return
        if self.panel == "arch":
            self.query_one("#node-lead").focus()
            return
        if self.detail_open:
            self.detail_open = False
            if not self.split:
                self._show_page()
            if self.detail_id != self.selected:
                self._draw_detail(self.selected)
        if self.page == "architecture":
            self.query_one("#node-lead").focus()
        else:
            self.query_one("#tasks").focus()
            if self.selected:
                self.call_after_refresh(self._reveal, self.selected)

    def action_refresh(self):
        self.refresh_board()

    def _show_composer(self):
        if self.detail_open or self.page != "overview":
            self.detail_open = False
            self._draw_detail(self.selected)
            self.page = "overview"
            self._show_page()

    def action_compose_task(self):
        if not self.has_composer or self.readonly or self.saving or self.file_origin is not None:
            return
        self._show_composer()
        self.screen.set_focus(self.draft_editor())

    def refocus_editor(self):
        if self.file_origin is None and not self.command_open:
            return False
        self.draft_editor().focus()
        return True

    def check_action(self, action, parameters):
        # Editors consume slashes in order, including rapid typing of URLs.
        if action in {"commands", "compose_task"}:
            return self.has_composer and not self.readonly and not isinstance(self.focused, (Input, TextArea))
        return super().check_action(action, parameters)

    def action_commands(self, value="/"):
        if (not self.has_composer or self.readonly or self.saving or self.command_open
                or self.file_origin is not None or not self._can_add()):
            return
        self._show_composer()
        self.command_open = True
        self.query_one("#composer").add_class("editing-command")
        self._edit_command(value)
        self._update_budget()

    def _edit_command(self, value):
        field = self.query_one("#command", CommandInput)
        field.rejected_paste = False
        field.value = value
        field.cursor_position = len(value)
        self.screen.set_focus(field)
        self._command_help(value)

    def _command_help(self, value):
        name = value.split(" ", 1)[0]
        hint = {
            "/paths": "仓库相对路径，逗号分隔 · 输入 - 清空",
            "/scope": " / ".join(SCOPES),
            "/files": "查看、添加或移除文件",
        }.get(name, "点选或输入命令 · 仅对当前草稿生效")
        self.query_one("#command-help", Static).update(hint)

    def on_input_changed(self, event: Input.Changed):
        if self.command_open:
            event.input.rejected_paste = False
            self._command_help(event.value)

    def on_input_submitted(self, event: Input.Submitted):
        if not event.input.rejected_paste:
            self._run_command(event.value)

    def _close_command(self):
        self.command_open = False
        self.query_one("#composer").remove_class("editing-command")
        self.query_one("#title").focus()
        self._form_hint()

    def _run_command(self, value):
        if not self.command_open or self.saving or self.readonly or not self._can_add():
            return
        name, _, arg = value.strip().partition(" ")
        arg = arg.strip()
        try:
            if name == "/paths":
                if not arg:
                    self._edit_command("/paths " + ", ".join(self.owned_paths))
                    return
                paths = [p.strip() for p in arg.replace("，", ",").split(",") if p.strip()]
                if not paths:
                    raise ValueError("请填写相对路径，或用 /paths - 清空")
                self.owned_paths = gates.normalize_paths(self.repo, [] if arg == "-" else paths)
            elif name == "/scope":
                if not arg:
                    self._edit_command("/scope ")
                    return
                if arg.lower() not in SCOPES:
                    raise ValueError("可选范围为 " + " / ".join(SCOPES))
                self.ui_scope = arg.lower()
            elif name == "/files" and self.can_attach and not arg:
                self._close_command()
                self.open_files(self.query_one("#title"), [])
                return
            else:
                raise ValueError("请选择下方命令，或按 Esc 返回草稿")
        except ValueError as exc:
            self.query_one("#command-help", Static).update(Text(_text(exc), RED))
            self.query_one("#command").focus()
            return
        self._close_command()

    @property
    def files(self):
        if not self.can_attach:
            return []
        return [m.path for m in self.query_one("#title", TaskPrompt).marks]

    def offer_paste(self, text, origin):
        if self.readonly or self.saving or self.command_open or self.file_origin is not None:
            return False
        # A command pasted from the phone is only staged, never executed.
        if _COMMAND_LINE.fullmatch(text):
            self.action_commands(text)
            return True
        if not self.can_attach:
            return False
        try:
            paths, prose = _pasted_files(text)
        except ValueError:
            return False
        if not paths:
            return False
        # Rex sends a paste. Stage only unambiguous images, including a caption
        # accompanied by a separate image line. Leave other paths for review.
        try:
            images = _dropped_images(text)
            if (images == paths and len(set(self.files + images)) <= attachments.MAX_FILES
                    and all(stat.S_ISREG(Path(p).expanduser().lstat().st_mode) for p in images)):
                origin.attach(images, prose)
                origin.focus()
                return True
        except (ValueError, OSError):
            pass
        self.open_files(origin, paths, text, prose)
        return True

    def append_files(self, paths):
        editor = self.query_one("#file-paths", TextArea)
        current = [p for p in editor.text.splitlines() if p.strip()]
        editor.load_text("\n".join(dict.fromkeys(current + paths)))
        editor.move_cursor(editor.document.end)
        self.query_one("#file-error", Static).update("")

    def open_files(self, origin, paths, paste="", prose=""):
        if not self.can_attach or self.saving:
            return
        self.file_origin = origin
        self.pending_paste = paste
        self.pending_prose = prose
        self.query_one("#literal-files").display = bool(paste)
        self.query_one("#composer").border_title = Text("附件 · 确认后随任务保存", "bold " + CYAN)
        self.query_one("#composer").add_class("editing-files")
        editor = self.query_one("#file-paths", TextArea)
        editor.load_text("")
        self.append_files(self.files + paths)
        editor.focus()
        self._update_budget()

    def on_text_area_changed(self, event: TextArea.Changed):
        # An IME update may still be queued when the screen is being removed.
        if not self.is_running or not event.text_area.is_attached:
            return
        if event.text_area.id == "title" and self.narrow is not None and not self.readonly:
            prompt = event.text_area
            prompt.fit_rows()
            status = next(iter(self.query("#status")), None)
            if prompt.text and status and status.display and not self.saving:
                status.display = False
                self._update_budget()
        if event.text_area.id == "file-paths" and self.file_origin is not None:
            self.file_hint()

    def file_hint(self):
        editor = self.query_one("#file-paths", FileEditor)
        count = sum(bool(line.strip()) for line in editor.text.splitlines())
        if self.pending_prose:
            hint = f"{count} 个文件 · 随附文字将填入任务输入框"
        else:
            hint = f"已列出 {count} 个文件 · 每行一个，可编辑" if count else "Rex 发送文件或粘贴路径 · 每行一个"
        self.query_one("#file-help", Static).update(hint)

    def close_files(self, accept, *, literal=False):
        origin = self.file_origin
        if origin is None:
            return
        editor = self.query_one("#file-paths", TextArea)
        if accept:
            try:
                paths = list(dict.fromkeys(_file_path(line.strip()) for line in editor.text.splitlines()
                                           if line.strip()))
                if len(paths) > attachments.MAX_FILES:
                    raise ValueError(f"最多添加 {attachments.MAX_FILES} 个文件")
            except ValueError as exc:
                self.query_one("#file-error", Static).update(_text(exc))
                editor.focus()
                return
            if paths != self.files:
                self.query_one("#title", TaskPrompt).attach(paths, replace_all=True)
        self.query_one("#composer").remove_class("editing-files")
        self.file_origin = None
        editor.load_text("")
        self.query_one("#composer").border_title = Text("新建任务", "bold " + CYAN)
        value = self.pending_paste if literal else self.pending_prose if accept else ""
        if value:
            origin.replace(value, *sorted(origin.selection), maintain_selection_offset=False)
        self.pending_prose = ""
        self.pending_paste = ""
        self._form_hint()
        origin.focus()

    async def on_button_pressed(self, event: Button.Pressed):
        key = event.button.id
        if key == "newline-hint":
            prompt = self.query_one("#title", TaskPrompt)
            prompt.focus()
            prompt.post_message(events.Key("shift+enter", None))
        elif key == "commands":
            self.action_commands()
        elif key == "cancel-command":
            self._close_command()
        elif key == "apply-command":
            field = self.query_one("#command", CommandInput)
            if not field.rejected_paste:
                self._run_command(field.value)
            else:
                field.focus()
        elif key.startswith("cmd-"):
            self._run_command("/" + key.removeprefix("cmd-"))
        elif key == "clear-files":
            self.query_one("#file-paths", TextArea).load_text("")
        elif key in ("accept-files", "cancel-files", "literal-files"):
            self.close_files(key == "accept-files", literal=key == "literal-files")
        elif key.startswith("tab-"):
            if self.refocus_editor():
                return
            self.page = key.removeprefix("tab-")
            self._show_page()
            self.action_back()
        elif key.startswith("filter-"):
            self.choose_filter(key.removeprefix("filter-"))
        elif key == "back":
            self.action_back()
        elif key == "add":
            await self._submit()

    def _form_hint(self):
        if self.readonly:
            self.query_one("#form-hint").display = False
            self._message("当前角色只读", AMBER)
            return
        width = self.viewport[0]
        newline = self.query_one("#newline-hint", BoardButton)
        newline.display = width >= 36
        # Leave 24 cells for the path warning beside the buttons.
        compact = self.screen.has_class("compact-tools")
        newline.label = "Shift+Enter 换行" if width >= 76 else "换行"
        self.query_one("#add", BoardButton).label = "↵ 入队" if compact else "Enter 入队"
        self.query_one("#commands", BoardButton).label = "/ 命令" if compact else "/ 更多命令"
        count = len(self.owned_paths)
        hint = f"已设 {count} 条路径" if count else (
            "派发时独占仓库" if width < 48 else "未填路径，派发时独占仓库")
        if self.ui_scope != "none":
            if width < 86 and not count:
                hint = "独占仓库"
            hint += " · " + SCOPES[self.ui_scope]
        _paint(self.query_one("#form-hint", Static), hint)
        self._update_budget()

    def _update_budget(self):
        before = (self.short, self.screen.has_class("phone-flow"), self.screen.has_class("framed"))
        self._budget()
        after = (self.short, self.screen.has_class("phone-flow"), self.screen.has_class("framed"))
        if self.has_pipeline and self.narrow is not None and before != after:
            self._layout_flow()
            self._draw_pipeline()

    def _message(self, message, color):
        target = self.query_one("#status", Static)
        target.update(Text(_text(message), color))
        target.display = True
        self._update_budget()

    async def _submit(self):
        if not self.has_composer or self.saving or self.command_open or self.file_origin is not None:
            return
        if self.readonly or not self._can_add():
            self._message("当前角色只读", AMBER)
            return
        title = self.query_one("#title", TaskPrompt)
        owned = self.owned_paths.copy()
        first, _, body = title.plain.replace("\r\n", "\n").replace("\r", "\n").lstrip("\n").partition("\n")
        name, scope_key = first.strip(), self.ui_scope
        if not name:
            self._message("请在第一行填写任务标题", AMBER)
            title.focus()
            return
        files = self.files.copy()

        def save():
            with Database(self.repo) as db:
                return db.add(name, brief=body, owned_paths=owned,
                              ui_scope=scope_key, attachment_paths=files)

        try:
            if files:
                self.saving = True
                self.query_one("#composer").disabled = True
                self._message("正在保存附件…", CYAN)
                task = await asyncio.to_thread(save)
            else:
                task = save()
        except (ValueError, OSError, sqlite3.Error) as exc:
            if isinstance(exc, OSError) and exc.filename:
                detail = f"{Path(exc.filename).name} · {exc.strerror}"
            else:
                detail = str(exc)
            self._message(f"添加失败 · {detail}", RED)
            return
        finally:
            if self.saving:
                self.query_one("#composer").disabled = False
                self.saving = False
        title.remember()
        self.dismiss_keyboard()
        self.owned_paths = []
        self.ui_scope = "none"
        self._form_hint()
        self.filter_key = "all"
        tid = task["task_id"]
        self.detail_open = False
        self._message(f"已加入 {tid}" + (f" · 附件 {len(files)} 个" if files else ""), CYAN)
        self.refresh_board()
        if self.has_tasks and tid in self.records:
            self.select_task(tid)
        self.query_one("#tasks" if self.has_tasks else "#recent-scroll").scroll_home(animate=False)
        title.focus()


def run_gui(repo, conn, config, directory, publisher, *, panel="all", workspace=False):
    BoardApp(repo, conn, config, directory, publisher, panel=panel, workspace=workspace).run()

