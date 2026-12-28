"""Headless Pilot exercises the interactive board against an isolated Git/SQLite project."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
DESKTOP = (140, 42)
PHONE = (48, 44)

if importlib.util.find_spec("textual") is None:
    # Keep optional GUI dependencies out of the standard-library CLI/curses test process.
    def run_in_venv():
        python = VENV / "bin/python"
        if not python.exists() or Path(sys.prefix) == VENV:
            raise AssertionError("看板交互测试需要在 .venv 中安装 Textual")
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".gui-suite-") as tmp:
            result = subprocess.run(
                [str(python), "-I", "-B", str(Path(__file__).resolve()), "-v"],
                cwd=ROOT, env={"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp,
                               "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, timeout=180,
            )
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    def load_tests(loader, tests, pattern):
        return unittest.TestSuite([unittest.FunctionTestCase(run_in_venv)])

else:
    from rich.cells import cell_len
    from textual import events
    from textual.widgets import Static

    sys.path.insert(0, str(ROOT / "src"))
    from rex_flow import board, cli, config, scheduler
    from rex_flow.board_gui import BoardApp, TaskPrompt, _card, _details, _event_line, _human_reason, _progress
    from rex_flow.db import Database
    from rex_flow.git_ops import create_worktree, git


class BoardGuiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".gui-"))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp, "TERM": "xterm-256color",
            "REX_FLOW_STATE_DIR": str(Path(tmp) / "state #?"), "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True))
        self.repo = Path(tmp) / "测试项目"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        git(self.repo, "config", "user.name", "Board test")
        git(self.repo, "config", "user.email", "board@example.invalid")
        git(self.repo, "commit", "--allow-empty", "-qm", "初始提交")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))

    def assert_visible(self, app, *selectors):
        for selector in selectors:
            widget = app.query_one(selector)
            self.assertTrue(widget.is_on_screen and widget.visible, selector)
            self.assertGreater(widget.region.area, 0, selector)
            self.assertTrue(app.screen.size.region.contains_region(widget.region),
                            (selector, widget.region, app.screen.size))

    def assert_hidden(self, app, *selectors):
        for selector in selectors:
            self.assertFalse(any(w.is_on_screen and w.visible for w in app.query(selector)), selector)

    async def command(self, pilot, value):
        await pilot.click("#commands")
        self.assertEqual(pilot.app.focused.id, "command")
        if value == "files":
            await pilot.click("#cmd-files")
        else:
            pilot.app.focused.value = "/" + value
            await pilot.press("enter")

    def assert_pipeline(self, app):
        nodes = [w for w in app.query_one("#pipeline").walk_children() if (w.id or "").startswith("node-")]
        self.assertEqual(len(nodes), 8)
        self.assert_visible(app, "#pipeline", *("#" + node.id for node in nodes))
        for index, node in enumerate(nodes):
            self.assertFalse(any(node.region.overlaps(w.region) for w in nodes[:index]), node.id)
        self.assertEqual(app.screen.max_scroll_x, 0)

    def assert_overview(self, app):
        self.assert_visible(app, "#composer", "#title", "#add", "#tasks", "#card-T-001")
        self.assert_pipeline(app)
        self.assert_hidden(app, "#command-box", "#file-box", "#brief", "#options", "#attach")
        self.assert_hidden(app, "#status")
        self.assertLessEqual(app.query_one("#title").region.bottom, app.query_one("#add").region.y)

    def assert_cards(self, app, *ids):
        cards = [w.id for w in app.query_one("#tasks").walk_children()
                 if (w.id or "").startswith("card-") and w.is_on_screen]
        self.assertCountEqual(cards, ["card-" + tid for tid in ids])

    @staticmethod
    def rendered(app, selector):
        widget = app.query_one(selector)
        return "\n".join(widget.render_line(i).text for i in range(widget.size.height))

    def test_card_summary_progress_and_local_dates(self):
        for raw, expected in (
            ('rebase_conflict ["app/ui/试算.swift"] 副本 /tmp/a', "变基冲突：试算.swift"),
            ('rebase_conflict ["bad JSON', "变基冲突"),
            ("scope_violation 路径未预约 'app/foo.py'", "路径越界：app/foo.py"),
            ("scope_violation /Users/test/repo/src/文件.py", "路径越界：文件.py"),
            ("处理失败 /Users/test/repo/" + "src/" * 12 + "table.py", "处理失败 …/table.py"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(_human_reason({"blocked_reason": raw}), expected)
        task = {"task_id": "T-001", "title": "部署", "active": None, "blocked_reason": None,
                "reason": "验证排队", "sha": "1869232→5a4002e", "state": "verify_queued",
                "time": time.strftime("%Y-%m-%d") + " 00:46:39"}
        card = _card(task).plain
        self.assertIn("━━━━━▲── 6/8", card)
        self.assertIn("1869232→5a4002e", card)
        self.assertIn("00:46", card)
        self.assertNotIn(task["time"][:10], card)
        self.assertNotIn(":39", card)
        task.update(state="merged", time="2001-12-28 00:46:39")
        self.assertIn("12-28 00:46", _card(task).plain)
        self.assertEqual(_progress(task).plain, "━━━━━━━✓ 8/8")
        task.update(state="coding")
        for sha in ("6c00138→—", "6c00138→"):
            task.update(sha=sha)
            self.assertIn("3/8  基线 6c00138", _card(task, 45).plain)
            self.assertNotIn("→", _card(task, 45).plain)
        task.update(task_id="T-1000", state="blocked", blocked_from_state="preparing",
                    blocked_reason='rebase_conflict ["src/很长的中文冲突文件名View.swift","b"]')
        card = _card(task, 45, 6, focused=True)
        self.assertIn("›T-1000 变基冲突", card.plain)
        self.assertIn("View.swift 等 2 个文件", card.plain)
        self.assertEqual(card.split()[0].cell_len, 45)

    def test_compact_events_keep_conflict_filename_and_count(self):
        event = dict(created_at=0, seq=15, task_id="T-002")
        for kind, payload, expected in (
            ("attempt_started", {"role": "  coder "}, "开始执行 coder"),
            ("created", {"title": "  新任务  "}, "新建任务 新任务"),
            ("state_changed", {}, "状态变更"),
            ("state_changed", {"previous": "coding", "state": "preparing"}, "编写中 → 变基中"),
        ):
            line = _event_line(dict(event, kind=kind, payload=payload), 82).plain
            self.assertTrue(line.endswith(" #15 T-002 " + expected), line)
        for kind in ("state", "state_changed"):
            payload = dict(reason='rebase_conflict ["src/很长的中文冲突文件名View.swift","b"]',
                           previous="preparing", state="blocked")
            line = _event_line(dict(event, kind=kind, payload=payload), 46)
            self.assertLessEqual(line.cell_len, 46)
            self.assertIn("T-002 变基冲突: …", line.plain)
            self.assertTrue(line.plain.endswith("View.swift ×2"), line.plain)

    async def test_desktop_overview_and_responsive_breakpoints(self):
        self.db.add("中英混合 " + "very-long-title-" * 20)
        async with BoardApp(self.repo, panel="all").run_test(size=DESKTOP) as pilot:
            app = pilot.app
            await pilot.pause()
            self.assert_overview(app)
            self.assert_visible(app, "#detail")
            self.assertLessEqual(app.query_one("#tasks").region.right, app.query_one("#detail").region.x)
            for width in (95, 96, 100):
                with self.subTest(width=width):
                    await pilot.resize_terminal(width, 44)
                    self.assertEqual(app.query_one("#tab-overview").is_on_screen, width < 96)
                    self.assertEqual(app.query_one("#detail").is_on_screen, width >= 100)
                    self.assert_overview(app)

    async def test_station_frames_keep_status_focus_and_turns_distinct(self):
        for state in ("blocked", "coding", "ready_to_merge", "merged"):
            tid = self.db.add(state)["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=?, blocked_from_state=? WHERE task_id=?",
                                 (state, "preparing" if state == "blocked" else None, tid))
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            await pilot.pause()
            frame = self.frame(app).splitlines()
            prepare = app.query_one("#node-prepare")
            self.assertEqual(frame[prepare.region.bottom].index("▼"),
                             prepare.region.x + prepare.region.width // 2)
            flow = app.query_one("#flow").region
            diagram = "\n".join(frame[flow.y:flow.bottom])
            for symbol in ("╭", "╮", "╰", "╯"):
                self.assertEqual(diagram.count(symbol), 8)
            self.assertEqual(self.frame(app).count("──▶"), 3)
            self.assertEqual(self.frame(app).count("◀──"), 3)
            for key, edge, text in (("prepare", "#ff8080", "▲ 变基"),
                                    ("coder", "#3385ac", "● 编写中"),
                                    ("reviewer", "#647895", "审查 0"),
                                    ("merge", "#f59e0b", "! 合入 待1 已1")):
                station = app.query_one("#node-" + key)
                self.assertEqual(station.styles.border_left[1].hex.lower(), edge)
                self.assertNotEqual(station.styles.background, app.screen.styles.background)
                self.assertIn(text, " ".join(self.rendered(app, "#" + station.id).split()))
            prepare.focus()
            await pilot.pause()
            self.assertEqual(prepare.styles.border_top[1].hex.lower(), "#38bdf8")
            self.assertIn("04 PREPARE", diagram)
            self.assertIn("›▲ 变基", self.frame(app))
            self.assertIn("更新 ", self.frame(app).splitlines()[prepare.region.bottom - 1])
            await pilot.press("down")
            self.assertEqual(prepare.styles.border_left[1].hex.lower(), "#ff8080")
            self.assertEqual(app.focused.id, "node-reviewer")
            self.db.conn.execute("UPDATE tasks SET state='merged' WHERE state='ready_to_merge'")
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(app.query_one("#node-merge").styles.border_left[1].hex.lower(), "#28ae65")
            self.assertIn("✓ 合入 待0 已2", " ".join(self.frame(app).split()))

    async def test_tall_desktop_previews_priority_task_and_keeps_global_activity(self):
        for title, state in (("冲突中的任务", "blocked"), ("新任务", "preparing"),
                             ("已完成", "merged"), ("等待人工确认", "ready_to_merge"),
                             ("验证中的任务", "verifying")):
            tid = self.db.add(title)["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=?, blocked_from_state=? WHERE task_id=?",
                                 (state, "preparing" if state == "blocked" else None, tid))
        async with BoardApp(self.repo).run_test(size=(189, 63)) as pilot:
            app = pilot.app
            for size in ((189, 63), (116, 52)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                self.assert_pipeline(app)
                self.assert_visible(app, "#history", "#tasks", "#detail")
                self.assert_hidden(app, "#activity")
                self.assertEqual(app.query_one("#flow").region.height, 11)
                self.assertIn("04  变基", self.frame(app))
                self.assertIn("T-001  冲突中的任务", self.rendered(app, "#node-prepare"))
                self.assertIn("待确认 1   已合入 1", self.rendered(app, "#node-merge"))
                self.assertEqual(app.query_one("#node-prepare").styles.background,
                                 app.query_one("#node-merge").styles.background)
                self.assertEqual(app.cards["T-001"].styles.background, app.cards["T-004"].styles.background)
                history = app.query_one("#history")
                self.assertGreaterEqual(history.region.y, app.query_one("#tasks").region.bottom)
                self.assertEqual(len(self.rendered(app, "#history").splitlines()), 5)
                self.assertIn("T-005", self.rendered(app, "#history"))
                self.assertFalse(app.query_one("#node-prepare").allow_select)
                self.assertTrue(history.allow_select)
                self.assertTrue(app.query_one("#detail-body").allow_select)
                if size[0] == 189:
                    for card in app.cards.values():
                        self.assertTrue(app.query_one("#tasks").region.contains_region(card.region))
                await pilot.press("4")
                self.assert_cards(app, "T-001", "T-002")
                self.assertIn("最近动态 · 全局", self.frame(app))
                self.assertIn("T-005", self.rendered(app, "#history"))
                await pilot.press("0")
                await pilot.resize_terminal(116, 51)
                self.assert_visible(app, "#events", "#telemetry")
                self.assert_hidden(app, "#history")

    async def test_split_click_previews_and_focus_changes_leave_the_pipeline_alone(self):
        for i in range(4):
            self.db.add(f"任务 {i}", brief="长简报\n" * 50)
        for size, panel in (((189, 63), "all"), (DESKTOP, "all"), ((120, 24), "tasks")):
            async with BoardApp(self.repo, panel=panel).run_test(size=size) as pilot:
                app = pilot.app
                if app.has_pipeline:
                    # Finish the initial background Git read before counting UI redraws.
                    await app._poll_head()
                await pilot.pause()
                with patch.object(app, "_draw_pipeline", wraps=app._draw_pipeline) as draw:
                    hit = (3, 0 if panel == "tasks" else 1)
                    await pilot.click("#card-T-003", offset=hit)
                    self.assertEqual((app.focused.id, app.detail_id, app.detail_open), ("tasks", "T-003", False))
                    await pilot.press("down")
                    self.assertEqual(app.detail_id, "T-002")
                    await pilot.press("enter")
                    self.assertEqual(app.focused.id, "detail-scroll")
                    self.assertFalse(app.cards["T-002"].has_class("cursor"))
                    await pilot.press("escape")
                    self.assertTrue(app.cards["T-002"].has_class("cursor"))
                    await pilot.press("enter")
                    await pilot.click("#card-T-004", offset=hit)
                    self.assertEqual((app.focused.id, app.detail_id, app.detail_open), ("tasks", "T-004", False))
                    draw.assert_not_called()
                if panel == "all":
                    with patch.object(app.screen, "refresh", wraps=app.screen.refresh) as repaint:
                        await pilot.press("enter", "escape")
                        await pilot.click("#node-queued", offset=(3, 1))
                        self.assertEqual(app.filter_key, "queued")
                        self.assertFalse(any(not call.args and call.kwargs.get("repaint", True)
                                             for call in repaint.call_args_list))
                    await self.command(pilot, "files")
                    await pilot.click("#card-T-003", offset=(3, 1))
                    self.assertEqual((app.focused.id, app.selected), ("file-paths", "T-004"))

    async def test_phone_overview_tabs_card_and_back(self):
        self.db.add("任务详情", brief="完整中文简报")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.pause()
            self.assert_overview(app)
            self.assert_visible(app, "#tab-overview", "#tab-architecture", "#tab-tasks")
            self.assertIn("q 退出", self.frame(app).splitlines()[-1])
            self.assertIn("↵ 入队", self.rendered(app, "#add"))
            self.assertEqual(app.query_one("#title").region.right, app.query_one("#commands").region.right)
            self.assertRegex(self.rendered(app, "#node-lead"), r"1 总控 +1")
            self.assertIn("编写 0/1", self.rendered(app, "#telemetry"))
            self.assertEqual(app.query_one("#filter-all").styles.background.hex.lower(), "#38bdf8")
            self.assertGreater(app.query_one("#filter-active").region.x,
                               app.query_one("#filter-all").region.right)
            self.assertIn("/ 命令", self.rendered(app, "#commands"))
            await pilot.click("#commands")
            self.assert_visible(app, "#command", "#cmd-scope", "#cmd-paths", "#cmd-files")
            await pilot.press("escape")
            self.assertEqual(app.focused.id, "title")
            self.assert_hidden(app, "#command-box", "#status")
            for key in ("lead", "queued", "coder", "prepare", "reviewer", "verifier", "ui", "merge"):
                self.assertNotIn("…", self.rendered(app, "#node-" + key).splitlines()[0])
            self.assertFalse(app.query_one("#detail").is_on_screen)
            await pilot.click("#tab-architecture")
            self.assert_visible(app, "#pipeline", "#node-prepare", "#node-verifier")
            self.assertGreater(app.query_one("#flow").region.height, 12)
            self.assertIn("01 LEAD", self.frame(app))
            self.assertRegex(self.frame(app), r"›总控 +1")
            self.assertNotIn("j/k", self.rendered(app, "#shortcuts"))
            await pilot.press("right", "down")
            self.assertEqual(app.focused.id, "node-coder")
            self.assert_visible(app, "#link-0", "#events")
            self.assertFalse(app.query_one("#tasks").is_on_screen)
            await pilot.click("#tab-tasks")
            self.assert_visible(app, "#tasks", "#card-T-001")
            self.assertEqual(app.cards["T-001"].region.height, 2)
            self.assertIn("待派发", self.rendered(app, "#card-T-001"))
            self.assertFalse(app.query_one("#pipeline").is_on_screen)
            for back in ("#back", "escape"):
                await pilot.click("#card-T-001")
                self.assert_visible(app, "#detail", "#back")
                self.assertIn("完整中文简报", str(app.query_one("#detail-body", Static).content))
                if back == "#back":
                    await pilot.click(back)
                else:
                    await pilot.press(back)
                self.assert_visible(app, "#tasks", "#card-T-001")
                self.assertFalse(app.query_one("#detail").is_on_screen)
            await pilot.click("#tab-overview")
            self.assert_overview(app)
            self.assertEqual(app.cards["T-001"].region.height, 4)

    async def test_phone_overview_shows_framed_flow_and_preserves_conflict_details(self):
        self.db.add("待派发任务")
        self.db.add("下一项任务")
        tid = self.db.add("同步列表")["task_id"]
        reason = 'rebase_conflict ["src/列表.swift","app/View.swift"] 副本 /tmp/变基副本/工作区'
        self.db.conn.execute("UPDATE tasks SET state='blocked', blocked_from_state='preparing', "
                             "blocked_reason=? WHERE task_id=?", (reason, tid))
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            # FlowGrid schedules the station labels after its first layout.
            await pilot.wait_for_scheduled_animations()
            self.assert_overview(app)
            flow = app.query_one("#flow").region
            self.assertEqual(flow.height, 15)
            rows = self.frame(app).splitlines()[flow.y:flow.bottom]
            diagram = "\n".join(rows)
            for symbol in "╭╮╰╯":
                self.assertEqual(diagram.count(symbol), 8)
            self.assertEqual(diagram.count("──▶"), 2)
            self.assertEqual(diagram.count("◀──"), 2)
            self.assertEqual(diagram.count("▼"), 3)
            self.assertIn("4 变基冲突", rows[5])
            self.assertRegex(rows[9], r"5 审查 +0")
            self.assertRegex(rows[13], r"7 验收 +0")
            self.assertEqual(app.query_one("#pipeline").region.height, 18)
            listing = app.query_one("#tasks").region
            for card in app.query("TaskCard"):
                self.assertTrue(listing.contains_region(card.region), card.id)
            self.assert_cards(app, "T-001", "T-002", tid)
            self.assertTrue(app.query_one("#node-reviewer").has_class("st-idle"))

            await pilot.click("#node-prepare")
            card = app.query_one("#card-" + tid)
            station = app.query_one("#node-prepare")
            for widget in (station, card):
                self.assertTrue(widget.has_class("st-error"))
                self.assertEqual(widget.styles.border_left[1].hex.lower(), "#ff8080")
            summary = self.rendered(app, "#card-" + tid)
            self.assertIn("列表.swift ×2", summary)
            self.assertIn("变基冲突", self.frame(app).splitlines()[card.region.y])
            self.assertIn("4/8", summary)
            self.assertNotIn("rebase_conflict", summary)
            self.assertNotIn('["', summary)
            await pilot.click("#card-" + tid)
            self.assert_visible(app, "#detail")
            self.assertIn("‹ 返回", self.frame(app))
            body = app.query_one("#detail-body", Static).content.plain
            self.assertIn("变基冲突: 列表.swift ×2", body)
            self.assertIn(reason, body)
            self.assertLess(body.index("任务简报"), body.index("原始诊断"))
            self.assertEqual(self.db.task(tid)["blocked_reason"], reason)

            await pilot.press("escape")
            self.db.conn.execute("UPDATE tasks SET state='preparing', blocked_from_state=NULL, "
                                 "blocked_reason=NULL WHERE task_id=?", (tid,))
            app.refresh_board()
            await pilot.pause()
            for widget in (station, card):
                self.assertFalse(widget.has_class("st-error"))
                self.assertTrue(widget.has_class("st-active"))
                self.assertNotEqual(widget.styles.border_left[1].hex.lower(), "#ff8080")
            self.assertNotIn("变基冲突", self.rendered(app, "#card-" + tid))

    async def test_composer_panel_updates_recent_in_creation_order_and_keeps_draft(self):
        self.db.add("最早加入")
        async with BoardApp(self.repo, panel="composer").run_test(size=(70, 21)) as pilot:
            app = pilot.app
            self.assert_visible(app, "#composer", "#title", "#add", "#recent", "#commands")
            self.assert_hidden(app, "#command-box")
            await pilot.press("slash")
            self.assert_visible(app, "#command", "#cmd-paths", "#cmd-scope")
            await pilot.click("#cancel-command")
            self.assert_hidden(app, "#tabs", "#pipeline", "#tasks", "#filter-all", "#detail")
            await pilot.click("#title")
            await pilot.press(*"本窗新增", "enter")
            self.assertEqual(self.db.task("T-002")["title"], "本窗新增")
            self.assertIn("本窗新增", self.rendered(app, "#recent"))
            await pilot.press(*"尚未提交")
            self.db.add("外部新增")
            # Activity on an older task must not promote it above newer additions.
            self.db._event("T-001", "dispatch", role="coder")
            await pilot.pause(1.2)
            recent = self.rendered(app, "#recent")
            self.assertLess(recent.index("外部新增"), recent.index("本窗新增"))
            self.assertLess(recent.index("本窗新增"), recent.index("最早加入"))
            self.assertEqual(app.query_one("#title", TaskPrompt).text, "尚未提交")
            self.assertEqual(len(self.db.tasks()), 3)

    async def test_composer_uses_spare_height_and_keeps_cursor_above_receipts(self):
        for i in range(3):
            self.db.add(f"回执 {i}")
        async with BoardApp(self.repo, panel="composer").run_test(size=PHONE) as pilot:
            app = pilot.app
            prompt = app.query_one("#title", TaskPrompt)
            await pilot.pause()
            self.assertEqual(prompt.size.height, 22)
            await pilot.press("escape")
            await pilot.click("#title", offset=(8, 18))
            self.assertIs(app.focused, prompt)
            draft = "\n".join(f"描述第 {n} 行" for n in range(45))
            app.post_message(events.Paste(draft))
            await pilot.pause()
            for size, rows in ((PHONE, 33), ((48, 22), 11), ((56, 18), 7), ((38, 15), 6),
                               ((60, 18), 7), ((74, 25), 14), (PHONE, 33)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                self.assertEqual(prompt.size.height, rows)
                self.assertEqual(prompt.text, draft)
                self.assertIs(app.focused, prompt)
                self.assertIn("描述第 44 行", self.frame(app))
                if size[0] >= 48:
                    self.assertIn("未填路径，派发时独占仓库", self.frame(app))
                self.assert_visible(app, "#title", "#add", "#commands", "#recent", "#shortcuts")
                self.assertLessEqual(prompt.region.bottom, app.query_one("#add").region.y)
                self.assertTrue(app.query_one("#recent-scroll").region.contains_region(app.query_one("#recent").region))
            self.assertEqual(len(self.db.tasks()), 3)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.db.task("T-004")["brief"], draft.split("\n", 1)[1])
            self.assertEqual((prompt.text, prompt.size.height), ("", 22))
            self.assert_visible(app, "#status", "#recent")

    async def test_phone_board3_panes_share_tasks_without_nested_tabs(self):
        async with BoardApp(self.repo, panel="composer").run_test(size=PHONE) as pilot:
            app = pilot.app
            self.assert_hidden(app, "#tabs", "#pipeline", "#tasks")
            self.assert_visible(app, "#title", "#newline-hint", "#recent")
            app.post_message(events.Paste("手机录入\n跨窗检查"))
            app.post_message(events.Key("enter", "\r"))
            await pilot.pause()
            self.assertIn("手机录入", self.rendered(app, "#recent"))
            app.post_message(events.Paste("未发送的草稿"))
            await pilot.pause()
            for size in ((56, 18), PHONE):
                await pilot.resize_terminal(*size)
                self.assertEqual((app.focused.id, app.focused.text), ("title", "未发送的草稿"))
        async with BoardApp(self.repo, panel="arch").run_test(size=PHONE) as pilot:
            self.assert_hidden(pilot.app, "#tabs", "#composer", "#tasks")
            self.assert_pipeline(pilot.app)
            self.assertIn("T-001", self.rendered(pilot.app, "#events"))
        async with BoardApp(self.repo, panel="tasks").run_test(size=PHONE) as pilot:
            self.assert_hidden(pilot.app, "#tabs", "#composer", "#pipeline")
            await pilot.click("#card-T-001")
            self.assertIn("跨窗检查", self.frame(pilot.app))
            await pilot.click("#back")
            self.assert_visible(pilot.app, "#card-T-001")
            self.assertEqual(len(self.db.tasks()), 1)

    async def check_non_composer_shortcuts(self, pilot):
        app = pilot.app
        before = self.db.wait_events()
        await pilot.press("i", *"禁止新增", "enter", "escape", "slash")
        self.assert_hidden(app, "#composer", "#title", "#command-box", "#recent", "#tabs")
        await pilot.press("escape")
        self.assertEqual(self.db.wait_events(), before)

    async def test_arch_panel_fits_eight_stations_and_live_events_in_short_pane(self):
        self.db.add("架构事件")
        async with BoardApp(self.repo, panel="arch").run_test(size=(70, 18)) as pilot:
            app = pilot.app
            self.assert_pipeline(app)
            self.assert_visible(app, "#events", "#telemetry")
            self.assert_hidden(app, "#composer", "#recent", "#tasks", "#filter-all", "#detail", "#tabs")
            self.assertIn("T-001", self.rendered(app, "#events"))
            self.assertIn("main", self.rendered(app, "#telemetry"))
            for size in ((70, 18), (84, 18), (85, 18), PHONE):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                frame = self.frame(app).splitlines()
                turns = [("prepare", "reviewer")]
                if size == PHONE:
                    turns.extend([("queued", "coder"), ("verifier", "ui")])
                for start, end in turns:
                    upper = app.query_one("#node-" + start).region
                    lower = app.query_one("#node-" + end).region
                    self.assertEqual(upper.bottom + 1, lower.y)
                    arrow = frame[upper.bottom]
                    self.assertEqual(arrow.strip(), "▼")
                    self.assertEqual(arrow.index("▼"), upper.x + upper.width // 2)
                    self.assertEqual(arrow.index("▼"), lower.x + lower.width // 2)
                if size == PHONE:
                    self.assertEqual(self.frame(app).count("╭"), 8)
                else:
                    self.assertEqual(app.query_one("#node-queued").content_size.height, 3)
                    self.assertIn("T-001", self.rendered(app, "#node-queued"))
                    self.assertEqual(self.frame(app).count("│"), 48)
                    self.assertEqual(self.frame(app).count("╭"), 8)
                    self.assertGreaterEqual(app.query_one("#events").region.height, 3)
            # An iPhone half-pane needs one column of eight compact stations.
            await pilot.resize_terminal(23, 20)
            self.assert_pipeline(app)
            self.assert_visible(app, "#events", "#telemetry")
            self.assertIn("合入", self.rendered(app, "#node-merge"))
            await pilot.resize_terminal(70, 18)
            await pilot.click("#node-queued")
            await self.check_non_composer_shortcuts(pilot)
            self.assert_pipeline(app)
            self.assert_hidden(app, "#tasks", "#detail")
            self.db.add("另一窗口加入")
            app.refresh_board()
            await pilot.pause()
            self.assertIn("T-002", self.rendered(app, "#events"))

    async def test_filter_keeps_three_digit_counts_when_the_pane_shrinks(self):
        for n in range(100):
            self.db.add(f"排队 {n}")
        async with BoardApp(self.repo, panel="tasks").run_test(size=(70, 21)) as pilot:
            app = pilot.app
            self.assertIn("进行中 100", self.rendered(app, "#filter-active"))
            for width in (48, 42, 23):
                await pilot.resize_terminal(width, 20)
                self.assertIn("100", self.rendered(app, "#filter-active"))
                self.assertIn("100", self.rendered(app, "#filter-all"))
            await pilot.resize_terminal(70, 21)
            await pilot.pause()  # Let the resized buttons restore their full labels.
            self.assertIn("进行中 100", self.rendered(app, "#filter-active"))

    async def test_task_rows_fit_twenty_records_and_keep_selection_across_sizes(self):
        for n in range(24):
            self.db.add(f"检查布局 {n}")
        self.db.conn.execute("UPDATE tasks SET state='blocked', blocked_from_state='preparing', "
                             """blocked_reason='rebase_conflict ["src/DetailView.swift","b"]' WHERE task_id='T-024'""")
        async with BoardApp(self.repo, panel="tasks").run_test(size=(140, 24)) as pilot:
            app = pilot.app
            listing = app.query_one("#tasks")
            for size, height in (((140, 24), 1), (PHONE, 2)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                rows = [c for c in app.cards.values() if listing.region.contains_region(c.region)]
                self.assertEqual(len(rows), 20)
                self.assertTrue(all(c.region.height == height for c in rows))
                frame = self.frame(app)
                self.assertIn("第 1–20 条 / 共 24 条", frame)
                first = app.cards["T-024"].region
                text = "\n".join(line[:first.width] for line in frame.splitlines()[first.y:first.bottom])
                for value in ("› T-024", "检查布局 23", "变基冲突", "DetailView.swift ×2", "4/8"):
                    self.assertIn(value, text)
                self.assertFalse(text.startswith("╭"))
            await pilot.click("#card-T-023", offset=(10, 1))
            self.assertEqual(app.detail_id, "T-023")
            self.assert_visible(app, "#back")
            await pilot.press("escape", *("j" * 22))
            await pilot.pause()
            self.assertEqual(app.selected, "T-001")
            self.assertIn("第 5–24 条 / 共 24 条", self.frame(app))
            await pilot.resize_terminal(140, 24)
            await pilot.pause()
            self.assertTrue(listing.region.contains_region(app.cards["T-001"].region))
            self.assertIn("› T-001", self.frame(app))
            await pilot.press("enter")
            self.assertIn("› 任务详情 · T-001", self.frame(app))

    async def test_task_status_tabs_count_distinct_states_and_support_arrow_keys(self):
        states = ("merged", "blocked", "ready_to_merge", "ready_to_merge", "queued", "failed")
        for i, state in enumerate(states, 1):
            tid = self.db.add(f"任务 {i}")["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=?, candidate_key=? WHERE task_id=?",
                                 (state, f"key{i}", tid))
        self.db.conn.execute("INSERT INTO merge_ops VALUES('op','T-003','key3','e','main','queued')")
        async with BoardApp(self.repo, panel="tasks").run_test(size=PHONE) as pilot:
            app = pilot.app
            for label in ("全部 6", "进行中 2", "需处理 2", "待确认 1", "已合入 1"):
                self.assertIn(label, self.frame(app))
            await pilot.press("right")
            self.assertEqual(app.filtered, ["T-005", "T-003"])
            await pilot.press("right")
            self.assertEqual(app.filtered, ["T-006", "T-002"])
            await pilot.click("#filter-ready")
            await pilot.click("#filter-ready")
            self.assertEqual(app.filtered, ["T-004"])
            self.assertIn("! 待确认", self.frame(app))
            await pilot.press("right")
            self.assertEqual(app.filtered, ["T-001"])
            self.assertIn("✓ 已合入", self.frame(app))
            await pilot.press("right")
            self.assertEqual(app.filter_key, "all")
            app.query_one("#filter-ready").focus()
            await pilot.press("left")
            self.assertEqual(app.filter_key, "attention")
            await pilot.press("0")
            self.assertEqual(len(app.filtered), 6)

    async def test_tasks_panel_filters_and_returns_from_detail_after_shrinking(self):
        self.db.add("排队任务")
        self.db.add("需处理", brief="独立面板简报")
        self.db.conn.execute("UPDATE tasks SET state='blocked' WHERE task_id='T-002'")
        async with BoardApp(self.repo, panel="tasks").run_test(size=(140, 20)) as pilot:
            app = pilot.app
            self.assert_visible(app, "#filter-all", "#tasks", "#detail", "#card-T-001", "#card-T-002")
            self.assertLessEqual(app.query_one("#tasks").region.right, app.query_one("#detail").region.x)
            self.assert_hidden(app, "#composer", "#pipeline", "#recent", "#tabs", "#back")
            await self.check_non_composer_shortcuts(pilot)
            await pilot.click("#filter-attention")
            self.assert_cards(app, "T-002")
            await pilot.resize_terminal(70, 21)
            self.assert_hidden(app, "#detail", "#tabs", "#composer", "#pipeline")
            self.assert_visible(app, "#tasks", "#card-T-002")
            await pilot.resize_terminal(23, 20)
            self.assertIn("需处理", self.rendered(app, "#card-T-002"))
            await pilot.resize_terminal(70, 21)
            await pilot.click("#card-T-002")
            self.assert_visible(app, "#detail", "#back")
            self.assertIn("独立面板简报", str(app.query_one("#detail-body", Static).content))
            await pilot.click("#back")
            self.assert_hidden(app, "#detail", "#pipeline", "#composer")
            self.assert_cards(app, "T-002")
            await pilot.click("#filter-all")
            self.assert_cards(app, "T-001", "T-002")

    async def test_chinese_enter_and_add_button_update_queue_immediately(self):
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            title = app.query_one("#title", TaskPrompt)
            self.assertIn("拖入图片", title.placeholder)
            self.assertIn("入队", self.rendered(app, "#add"))
            self.assertIn(title.placeholder, self.frame(app))
            for n, text in enumerate(("添加中文任务", "第二项任务"), 1):
                await pilot.click("#title")
                await pilot.press(*text)
                if n == 1:
                    await pilot.press("enter")
                else:
                    await pilot.click("#add")
                await pilot.pause()
                tid = f"T-{n:03d}"
                self.assertEqual(self.db.task(tid)["title"], text)
                self.assertEqual(self.db.task(tid)["state"], "queued")
                self.assertEqual(title.text, "")
                self.assertIn(tid, self.rendered(app, "#status"))
                self.assertRegex(self.rendered(app, "#node-queued"), rf"(?<!\d){n}(?!\d)")
                self.assert_visible(app, f"#card-{tid}")
            self.assertEqual(len(self.db.tasks()), 2)

    async def test_native_composer_single_read_routes_paste_then_return_to_one_draft(self):
        image = self.repo.parent / "相册 1.heic"
        image.write_bytes(b"image from Rex")
        self.db.add("已有任务")
        for panel, size in (("all", PHONE), ("composer", (56, 18)), ("all", DESKTOP)):
            async with BoardApp(self.repo, panel=panel).run_test(size=size) as pilot:
                app = pilot.app
                if panel == "composer":
                    await pilot.press("escape")
                    self.assertEqual(app.focused.id, "recent-scroll")
                elif size == DESKTOP:
                    await pilot.press("enter")
                    self.assertTrue(app.detail_open)
                else:
                    self.assertEqual(app.focused.id, "tasks")
                before = len(self.db.tasks())
                # No idle frame between the attachment, caption and Return.
                app.post_message(events.Paste(f"'{image}' "))
                app.post_message(events.Paste("同步图文\r\n中文👋\r\n  qijk0123"))
                app.post_message(events.Key("enter", "\r"))
                # An idle frame may occur while the attachment worker is copying.
                async with asyncio.timeout(5):
                    while not app.query_one("#title", TaskPrompt).sent:
                        await pilot.pause()
                await pilot.pause()
                self.assertEqual(len(self.db.tasks()), before + 1)
                task = self.db.tasks()[-1]
                self.assertEqual((task["title"], task["brief"]), ("同步图文", "中文👋\n  qijk0123"))
                attachment, = task["attachments"]
                self.assertEqual(Path(attachment["path"]).read_bytes(), image.read_bytes())
                self.assertFalse(app.detail_open)
                self.assertEqual((app.focused.id, app.focused.text, app.files), ("title", "", []))

    async def test_native_composer_ime_commit_and_resume_at_draft_cursor(self):
        for panel in ("all", "composer"):
            async with BoardApp(self.repo, panel=panel).run_test(size=PHONE) as pilot:
                app = pilot.app
                if panel == "composer":
                    await pilot.press("escape")
                for char in "中文qij123":
                    app.post_message(events.Key(char, char))
                await pilot.pause()
                self.assertEqual((app.focused.id, app.focused.text), ("title", "中文qij123"))
                await pilot.press("left", "escape")
                app.post_message(events.Paste("续写"))
                await pilot.pause()
                self.assertEqual(app.focused.text, "中文qij12续写3")
                self.assertEqual(self.db.tasks(), [])

    async def test_native_composer_paste_on_tabs_and_file_review_preserves_message(self):
        doc = self.repo.parent / "方案.pdf"
        doc.write_bytes(b"PDF")
        self.db.add("原有任务")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.click("#tab-architecture")
            app.post_message(events.Paste("新草稿\n第一行"))
            await pilot.pause()
            prompt = app.query_one("#title", TaskPrompt)
            self.assertEqual((app.page, app.focused, prompt.text), ("overview", prompt, "新草稿\n第一行"))
            await pilot.click("#tab-tasks")
            app.post_message(events.Paste(doc.as_uri()))
            app.post_message(events.Paste("\n第二行\n  保留缩进"))
            app.post_message(events.Key("enter", "\r"))
            await pilot.pause()
            self.assertEqual(app.focused.id, "file-paths")
            self.assertEqual(app.focused.text.strip(), str(doc))
            self.assertIn("随附文字", self.frame(app))
            await pilot.press("shift+tab", "tab")
            self.assertEqual(app.focused.id, "file-paths")
            await pilot.click("#accept-files")
            self.assertEqual(prompt.plain, "新草稿\n第一行\n第二行\n  保留缩进")
            self.assertEqual(app.files, [str(doc)])
            self.assertEqual(len(self.db.tasks()), 1)

    async def test_ios_keyboard_only_opens_on_explicit_editor_taps(self):
        from rex_flow.rex_bridge import RexBridge
        self.db.add("浏览测试")
        with patch.dict(os.environ, {"REX_BLOCK": "block:test", "REX_SERVER": "unix:///isolated"}), \
                patch.object(RexBridge, "board_keyboard") as keyboard:
            async with BoardApp(self.repo, panel="composer").run_test(size=PHONE) as pilot:
                app = pilot.app
                await pilot.pause()
                self.assertEqual(app.focused.id, "title")
                app.post_message(events.Paste("先写草稿"))
                await pilot.resize_terminal(48, 22)
                await pilot.pause()
                keyboard.assert_not_called()
                await pilot.click("#title", offset=(5, 5))
                keyboard.assert_called_once_with(True)
                await pilot.click("#recent")
                keyboard.assert_called_with(False)
                keyboard.reset_mock()
                await pilot.click("#form-hint")
                keyboard.assert_called_once_with(False)
                keyboard.reset_mock()
                await pilot.click("#title", button=3)
                await pilot.press("escape", "i")
                keyboard.assert_not_called()
                await pilot.click("#prompt-mark")
                keyboard.assert_called_once_with(True)
                await pilot.press("escape")
                keyboard.assert_called_with(False)
                keyboard.reset_mock()
                await pilot.click("#title")
                await pilot.click("#add")
                await pilot.pause()
                self.assertEqual([c.args[0] for c in keyboard.call_args_list], [True, False])
                self.assertEqual(self.db.task("T-002")["title"], "先写草稿")
                keyboard.reset_mock()
            async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
                await pilot.click("#title")
                keyboard.assert_called_once_with(True)
                for selector in ("#tab-tasks", "#filter-active", "#card-T-002", "#back",
                                 "#tab-architecture", "#node-queued"):
                    keyboard.reset_mock()
                    await pilot.click(selector)
                    keyboard.assert_called_with(False)
                    self.assertTrue(all(c.args == (False,) for c in keyboard.call_args_list), selector)
            for panel in ("tasks", "arch"):
                keyboard.reset_mock()
                async with BoardApp(self.repo, panel=panel).run_test(size=PHONE) as pilot:
                    pilot.app.post_message(events.AppFocus())
                    await pilot.pause()
                    keyboard.assert_called_with(False)
                    await pilot.click("#filter-active" if panel == "tasks" else "#node-queued")
                    self.assertTrue(all(c.args == (False,) for c in keyboard.call_args_list))

    async def test_ios_keyboard_late_show_cannot_overtake_escape(self):
        from threading import Event
        from rex_flow.rex_bridge import RexBridge
        started, release = Event(), Event()
        completed = []

        def perform(visible):
            if visible:
                started.set()
                release.wait(5)
            completed.append(visible)

        with patch.dict(os.environ, {"REX_BLOCK": "block:test", "REX_SERVER": "unix:///isolated"}), \
                patch.object(RexBridge, "board_keyboard", side_effect=perform):
            async with BoardApp(self.repo, panel="composer").run_test(size=PHONE) as pilot:
                try:
                    await pilot.click("#title")
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    await pilot.press("escape")
                    self.assertEqual(pilot.app.focused.id, "recent-scroll")
                    self.assertEqual(completed, [])
                finally:
                    release.set()
                await pilot.app.workers.wait_for_complete()
                self.assertEqual(completed, [True, False])

    async def test_touch_prompt_newline_resize_and_command_focus_do_not_submit(self):
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.click("#prompt-mark")
            prompt = app.query_one("#title", TaskPrompt)
            self.assertIs(app.focused, prompt)
            await pilot.press(*"触屏录入")
            await pilot.click("#newline-hint")
            app.post_message(events.Paste("步骤一\n步骤二"))
            await pilot.pause()
            before = prompt.text, prompt.cursor_location
            self.assertEqual(before[0], "触屏录入\n步骤一\n步骤二")
            for size in ((36, 18), (40, 18), (48, 22), DESKTOP, PHONE):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                self.assert_visible(app, "#title", "#add", "#newline-hint", "#commands")
                self.assertEqual((prompt.text, prompt.cursor_location), before)
                self.assertIs(app.focused, prompt)
                self.assertIn("步骤二", self.frame(app))
            await pilot.click("#commands")
            await pilot.press("shift+tab")
            self.assertEqual(app.focused.id, "cmd-files")
            await pilot.press("tab")
            self.assertEqual(app.focused.id, "command")
            await pilot.click("#filter-all")
            self.assertEqual(app.focused.id, "command")
            await pilot.press("escape")
            self.assertEqual((prompt.text, prompt.cursor_location), before)
            self.assertEqual(self.db.tasks(), [])
            await pilot.click("#add")
            task, = self.db.tasks()
            self.assertEqual((task["title"], task["brief"]), ("触屏录入", "步骤一\n步骤二"))

    async def test_desktop_mouse_and_rapid_keyboard_protect_image_and_enqueue(self):
        image = self.repo.parent / "截图.png"
        image.write_bytes(b"image")
        self.db.add("原任务")
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            for char in "i标题qji123":
                app.post_message(events.Key(char, char))
            app.post_message(events.Paste(str(image)))
            await pilot.pause()
            prompt = app.query_one("#title", TaskPrompt)
            self.assertEqual(prompt.plain, "标题qji123")
            mark, = prompt.marks
            x = cell_len(prompt.plain)
            for offset, edge in ((1, mark.start), (7, mark.end)):
                await pilot.click("#title", offset=(x + offset, 0))
                self.assertEqual(prompt.cursor_location, (0, edge))
            await pilot.press("后")
            self.assertEqual(prompt.plain, "标题qji123后")
            self.assertEqual(app.files, [str(image)])
            await pilot.click("#add", button=3)
            await pilot.click("#node-queued", button=3)
            self.assertEqual(app.filter_key, "all")
            self.assertEqual(len(self.db.tasks()), 1)
            await pilot.click("#add")
            await pilot.pause()
            self.assertEqual(len(self.db.tasks()), 2)
            self.assertEqual(self.db.tasks()[-1]["title"], prompt.sent[-1])

    async def test_wheel_and_touch_scroll_preserve_task_and_draft(self):
        for n in range(10):
            self.db.add(f"检查滚动 {n}", brief="长文本\n" * 60)
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.click("#title")
            await pilot.press("稿")
            for selector in ("#tasks", "#detail-scroll"):
                view = app.query_one(selector)
                app.post_message(events.MouseScrollDown(None, view.region.x + 3, view.region.y + 2,
                                                         0, 1, 0, False, False, False))
                await pilot.pause()
                self.assertGreater(view.scroll_y, 0)
                if selector == "#tasks":
                    self.assertFalse(app.detail_open)
                    card = next(c for c in app.cards.values() if view.region.contains_region(c.region))
                    await pilot.click(card, offset=(2, 1))
                    self.assertTrue(app.detail_open)
                    self.assertEqual(app.detail_id, card.id.removeprefix("card-"))
            await pilot.click("#back")
            self.assertFalse(app.detail_open)
            self.assertEqual(app.query_one("#title", TaskPrompt).text, "稿")
            self.assertEqual(len(self.db.tasks()), 10)

    async def test_prompt_multiline_keys_recall_and_restore_unsent_draft(self):
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.press("i", *"标题", "ctrl+j", *"第一行", "shift+enter", *"第二行",
                              "backslash", "enter", "q", "j", "1")
            prompt = app.query_one("#title", TaskPrompt)
            self.assertIn("Ctrl+J 换行", self.frame(app))
            self.assertEqual(prompt.text, "标题\n第一行\n第二行\nqj1")
            self.assertEqual(prompt.size.height, 4)
            self.assertEqual(self.db.tasks(), [])
            await pilot.press("up", "ctrl+a", "补", "ctrl+e", "充", "enter")
            task, = self.db.tasks()
            self.assertEqual((task["title"], task["brief"]), ("标题", "第一行\n补第二行充\nqj1"))
            self.assertEqual(prompt.size.height, 1)
            self.assertIs(app.focused, prompt)
            await pilot.press(*"继续", "enter", *"新草稿", "left", "up")
            self.assertEqual(prompt.text, "继续")
            await pilot.press("up")
            self.assertEqual(prompt.text, "标题\n第一行\n补第二行充\nqj1")
            await pilot.press("up")
            self.assertEqual(prompt.cursor_location[0], 2)
            await pilot.press("down", "down", "down")
            self.assertEqual((prompt.text, prompt.cursor_location), ("新草稿", (0, 2)))
            await pilot.press("escape", "i")
            self.assertEqual(prompt.text, "新草稿")
            self.assertEqual(len(self.db.tasks()), 2)
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            await pilot.press("up")
            self.assertEqual(pilot.app.focused.text, "")

    async def test_prompt_rapid_keys_keep_each_submission_and_next_draft_separate(self):
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            await pilot.pause()
            # Simulate a single terminal read with no idle frame between keys.
            for char in "第一条\r第二条\r草稿":
                app.post_message(events.Key("enter" if char == "\r" else char, char))
            await pilot.pause()
            self.assertEqual([task["title"] for task in self.db.tasks()], ["第一条", "第二条"])
            self.assertEqual(app.focused.text, "草稿")

    async def test_prompt_paste_from_list_wraps_resizes_and_preserves_content(self):
        text = "检查列表\n  缩进\n\n" + "测试 mixed content " * 20 + "\n"
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            self.assertEqual(app.focused.id, "tasks")
            app.post_message(events.Paste(text))
            await pilot.pause()
            prompt = app.query_one("#title", TaskPrompt)
            self.assertIs(app.focused, prompt)
            self.assertEqual(prompt.text, text)
            # The Paste, TextArea.Changed and cursor scroll use separate frames.
            for _ in range(5):
                if prompt.size.height == 4 and prompt.scroll_y > 0:
                    break
                await pilot.pause()
            self.assertEqual(prompt.size.height, 4)
            self.assertGreater(prompt.scroll_y, 0)
            for size, limit in (((80, 24), 2), ((189, 63), 6)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                self.assertLessEqual(prompt.size.height, limit)
                self.assert_visible(app, "#title", "#add", "#commands")
                self.assertEqual(prompt.text, text)
            self.assertEqual(self.db.tasks(), [])
            await self.command(pilot, "paths src")
            with patch.object(Database, "add", side_effect=ValueError("模拟保存失败")):
                await pilot.press("enter")
            self.assertEqual(prompt.text, text)
            self.assertFalse(prompt.sent)
            self.assertEqual(app.owned_paths, ["src"])
            await pilot.click("#add")
            task, = self.db.tasks()
            self.assertEqual(task["title"], "检查列表")
            self.assertEqual(task["brief"], text.partition("\n")[2])
            await pilot.press("up")
            self.assertEqual(prompt.text, text)
            self.assertEqual(app.owned_paths, [])

    async def test_prompt_attachment_caption_retains_lines_and_never_replays_files(self):
        image = self.repo.parent / "截图.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            app.post_message(events.Paste(f"修复布局\r\n复现步骤\r\n  1. 点开列表\r\n'{image}'"))
            await pilot.pause()
            self.assertEqual(app.focused.id, "title")
            self.assertEqual(app.focused.text, "修复布局\n复现步骤\n  1. 点开列表[图片 #1]")
            self.assertEqual(app.files, [str(image)])
            self.assert_hidden(app, "#file-box", "#attach")
            self.assertEqual(self.db.tasks(), [])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.db.task("T-001")["brief"], "复现步骤\n  1. 点开列表")
            await pilot.press("up")
            self.assertEqual(app.files, [])
            self.assertEqual(app.focused.text, "修复布局\n复现步骤\n  1. 点开列表")

    async def test_commands_reject_invalid_values_keep_draft_and_resubmit(self):
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            title = app.query_one("#title", TaskPrompt)
            title.text = "修复列表\n保留本次简报"
            await pilot.wait_for_scheduled_animations()  # The second row moves the toolbar.
            await self.command(pilot, "scope web")
            await self.command(pilot, "paths src")
            await self.command(pilot, "paths ../other")
            self.assertEqual(app.focused.value, "/paths ../other")
            self.assertIn("不允许", self.rendered(app, "#command-help"))
            self.assertEqual(app.owned_paths, ["src"])
            await app._submit()
            self.assertEqual(self.db.tasks(), [])
            app.focused.value = "/paths src/a, src/b"
            await pilot.click("#apply-command")
            await self.command(pilot, "scope bad")
            self.assertIn("可选范围", self.frame(app))
            self.assertEqual(app.ui_scope, "web")
            await pilot.press("escape")
            self.assertEqual(title.text, "修复列表\n保留本次简报")
            await pilot.click("#add")
            task, = self.db.tasks()
            self.assertEqual(task["owned_paths"], ["src/a", "src/b"])
            self.assertEqual(task["brief"], "保留本次简报")
            self.assertEqual(task["required_scopes"], ["web"])
            self.assertEqual((app.owned_paths, app.ui_scope), ([], "none"))

    async def test_command_keyboard_and_cancel_preserve_image_cursor_and_literal_slashes(self):
        image = self.repo.parent / "截图.png"
        image.write_bytes(b"image")
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            for char in "/scope web\r":
                app.post_message(events.Key("enter" if char == "\r" else char, char))
            await pilot.pause()
            self.assertEqual(app.ui_scope, "web")
            await pilot.press("slash", *"paths", "space", *"src", "slash", "a", "enter")
            self.assertEqual(app.owned_paths, ["src/a"])
            await pilot.press("a", "slash", "b")
            app.post_message(events.Paste(str(image)))
            await pilot.press("left")
            title = app.query_one("#title", TaskPrompt)
            before = title.text, title.cursor_location, title.marks
            self.assertEqual(title.plain, "a/b")
            self.assertEqual(app.files, [str(image)])
            await pilot.press("escape", "slash")
            await pilot.click("#cmd-paths")
            self.assertEqual(app.focused.value, "/paths src/a")
            app.post_message(events.Paste("src/one\nsrc/two"))
            app.post_message(events.Key("enter", "\r"))
            await pilot.pause()
            self.assertTrue(app.command_open)
            self.assertIn("路径用逗号分隔", self.frame(app))
            self.assertEqual(app.focused.value, "/paths src/a")
            await pilot.resize_terminal(80, 24)
            await pilot.press("escape")
            self.assertIs(app.focused, title)
            self.assertEqual((title.text, title.cursor_location, title.marks), before)
            await self.command(pilot, "paths -")
            await self.command(pilot, "scope none")
            self.assertEqual((app.owned_paths, app.ui_scope), ([], "none"))
            self.assertEqual(self.db.tasks(), [])

    async def test_list_rapid_command_and_phone_paste_wait_for_confirmation(self):
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            for char in "/files":
                app.post_message(events.Key("slash" if char == "/" else char, char))
            await pilot.pause()
            self.assertEqual(app.focused.value, "/files")
            await pilot.press("enter")
            self.assertEqual(app.focused.id, "file-paths")
            await pilot.press("escape", *"保留草稿")
            app.post_message(events.Paste("/scope ios"))
            await pilot.pause()
            self.assertEqual(app.focused.value, "/scope ios")
            self.assertEqual(app.ui_scope, "none")
            await pilot.press("enter")
            self.assertEqual(app.ui_scope, "ios")
            self.assertEqual(app.focused.text, "保留草稿")
            self.assertEqual(self.db.tasks(), [])

    async def test_native_composer_combined_caption_and_rapid_command(self):
        image = self.repo.parent / "参考 图.jpg"
        image.write_bytes(b"image")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            app.post_message(events.Paste("/scope ios"))
            app.post_message(events.Key("enter", "\r"))
            await pilot.wait_for_scheduled_animations()  # Return is forwarded to the command editor.
            self.assertEqual(app.ui_scope, "ios")
            self.assertEqual(self.db.tasks(), [])
            app.post_message(events.Paste(f"'{image}' 修复对齐\n  检查键盘遮挡"))
            await pilot.pause()
            self.assertEqual((app.focused.id, app.files), ("title", [str(image)]))
            self.assertEqual(app.focused.plain, "修复对齐\n  检查键盘遮挡")
            self.assertEqual(self.db.tasks(), [])

    async def test_lead_does_not_get_file_command(self):
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
                await pilot.press("slash", *"files", "enter")
                self.assert_hidden(pilot.app, "#cmd-files", "#file-box")
                self.assertEqual(pilot.app.focused.id, "command")
                self.assertEqual(self.db.tasks(), [])

    async def test_poll_preserves_pasted_draft_cursor_and_focus_across_external_writes(self):
        self.db.add("已有任务")
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            await pilot.click("#title")
            title = app.query_one("#title", TaskPrompt)
            draft = "草稿 qoirjk 还在输入"
            title.post_message(events.Paste(draft))
            await pilot.press("left")
            self.assertEqual(title.cursor_location[1], len(draft) - 1)
            card = app.query_one("#card-T-001")
            await pilot.pause(1.2)
            self.assertIs(card, app.query_one("#card-T-001"))
            self.db.add("来自另一个连接")
            await pilot.pause(1.2)
            self.assert_cards(app, "T-001", "T-002")
            self.assertIs(app.focused, title)
            self.assertEqual((title.text, title.cursor_location[1]), (draft, len(draft) - 1))
            recent = self.rendered(app, "#events")
            self.assertLess(recent.index("T-002"), recent.index("T-001"))
            # A correction with no new event must still refresh via data_version.
            self.db.conn.execute("UPDATE tasks SET title='修正已有标题' WHERE task_id='T-001'")
            app.refresh_board()
            await pilot.pause()
            self.assertIn("修正已有标题", self.rendered(app, "#card-T-001"))
            self.assertIs(app.focused, title)
            body = app.query_one("#detail-body")
            with (patch.object(card, "update", side_effect=AssertionError("未变更不更新卡片")),
                  patch.object(body, "update", side_effect=AssertionError("未变更不重绘详情"))):
                self.db.add("另一条任务")
                app.refresh_board()
                await pilot.pause()

    @staticmethod
    def frame(app):
        return "\n".join(strip.text for strip in app.screen._compositor.render_strips())

    async def test_task_frames_follow_selection_and_keep_status_while_reading(self):
        for state in ("merged", "ready_to_merge", "coding", "blocked"):
            tid = self.db.add("任务 " + state)["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, tid))
        for panel, size in (("all", DESKTOP), ("all", PHONE)):
            with self.subTest(panel=panel, size=size):
                async with BoardApp(self.repo, panel=panel).run_test(size=size) as pilot:
                    app = pilot.app
                    await pilot.pause()
                    rows = self.frame(app).splitlines()
                    for tid, color in (("T-004", "#ff8080"), ("T-003", "#38bdf8"),
                                       ("T-002", "#f59e0b"), ("T-001", "#28ae65")):
                        card = app.cards[tid]
                        self.assertEqual(card.styles.border_left[1].hex.lower(), color)
                        self.assertTrue(app.query_one("#tasks").region.contains_region(card.region))
                        self.assertTrue(rows[card.region.y].startswith("╭"))
                        self.assertIn("╯", rows[card.region.bottom - 1])
                        self.assertIn(tid, rows[card.region.y])
                        self.assertRegex(rows[card.region.y], r"\d\d:\d\d ─╮")
                        self.assertIn("任务 ", rows[card.region.y + 1])
                    await pilot.press("j")
                    self.assertEqual(app.cards["T-003"].styles.border_top[1].hex.lower(), "#38bdf8")
                    self.assertEqual(app.cards["T-004"].styles.border_left[1].hex.lower(), "#ff8080")
                    self.assertNotEqual(app.cards["T-004"].styles.border_top[1].hex.lower(), "#38bdf8")
                    await pilot.press("enter")
                    self.assertIn("› 任务详情 · T-003", self.frame(app))
                    self.assertEqual(app.query_one("#detail").styles.border_right[1].hex.lower(), "#38bdf8")
                    await pilot.press("escape")
                    self.assertIn("›T-003", self.frame(app))

    async def test_resize_and_commands_keep_the_selected_card_in_view(self):
        for n in range(24):
            self.db.add(f"滚动任务 {n}")
        async with BoardApp(self.repo).run_test(size=(80, 24)) as pilot:
            app = pilot.app
            await pilot.press(*("j" * 12))
            tid = app.selected
            card = app.cards[tid]
            listing = app.query_one("#tasks")
            for height in (21, 24):
                await pilot.resize_terminal(80, height)
                await pilot.pause()
                self.assertEqual(card.region.height, 3 if height == 21 else 4)
                self.assertTrue(listing.region.contains_region(card.region))
            await pilot.press("slash", "escape", "escape")
            self.assertFalse(app.command_open)
            self.assertEqual(app.selected, tid)
            self.assertIs(app.focused, listing)
            self.assertTrue(listing.region.contains_region(card.region))

    async def test_short_viewports_render_real_rows_and_commands_with_menu(self):
        for n in range(6):
            self.db.add(f"任务正文 {n}", brief="完整简报正文")
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            for expanded in (False, True):
                if expanded:
                    await pilot.press("slash")
                    self.assertTrue(app.command_open)
                for width in (80, 95, 96, 99, 100, 116, 140):
                    with self.subTest(width=width, expanded=expanded):
                        await pilot.resize_terminal(width, 24)
                        await pilot.pause()
                        self.assert_pipeline(app)
                        frame = self.frame(app)
                        if width == 80 and not expanded:
                            self.assertIn("q 退出", frame.splitlines()[-1])
                        for tid in ("T-006", "T-005", "T-004"):
                            card = app.cards[tid]
                            self.assertTrue(app.query_one("#tasks").region.contains_region(card.region))
                            listing = app.query_one("#tasks").region
                            self.assertEqual(card.region.height, 4 if listing.height >= 12 else 3)
                            self.assertIn(tid, frame)
                        self.assertGreaterEqual(frame.count("等待派发"), 3)
                        self.assertGreaterEqual(frame.count("任务正文"), 3)
                        self.assertIn("待派发", frame)
                        if width >= 100:
                            self.assertIn("建议命令", frame)
                            self.assertIn("rex-flow dispatch T-006", frame)
                            self.assertIn("完整简报正文", frame)
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            await pilot.click("#tab-architecture")
            for height in (24, 14):
                await pilot.resize_terminal(80, height)
                app.query_one("#node-merge").focus()
                await pilot.pause()
                self.assert_pipeline(app)
                self.assertIn("›8 合入 0", self.frame(app))
                self.assertNotIn("j/k", self.rendered(app, "#shortcuts"))

    async def test_header_style_scoped_to_brand_and_phone_omits_solid_brand(self):
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            header = app.query_one("#header", Static)
            self.assertEqual(header.styles.background.hex.lower(), "#111a2e")
            text = header.content
            for token, fg, bg in (("rex-flow", "#0b1220", "#38bdf8"), ("测试项目", "#f1f5f9", None),
                                  ("seq", "#94a3b8", None)):
                style = text.get_style_at_offset(app.console, text.plain.index(token))
                self.assertEqual(style.color.name, fg)
                self.assertEqual(style.bgcolor.name if style.bgcolor else None, bg)
            await pilot.resize_terminal(*PHONE)
            self.assertNotIn("rex-flow", header.content.plain)
            self.assertIn("测试项目", header.content.plain)

    async def test_lead_header_follows_heartbeat_without_task_changes_or_rex_calls(self):
        async with BoardApp(self.repo, panel="tasks").run_test(size=PHONE) as pilot:
            app = pilot.app
            header = app.query_one("#header", Static)
            self.assertIn("Lead 未绑定", header.content.plain)
            path = self.db.directory / "lead.json"
            for health, label in (("busy", "忙碌"), ("online", "在线"), ("offline", "离线")):
                path.write_text(json.dumps(dict(target={"pid": 7}, heartbeat=time.time(), status=health)))
                app.refresh_board()
                self.assertIn("Lead " + label, header.content.plain)
                self.assertLessEqual(header.content.cell_len, PHONE[0])
            with patch.object(app, "notify") as notify:
                await pilot.click("#header")
                self.assertIn("管理 Lead", notify.call_args.args[0])

    async def test_detail_pin_filter_loss_deletion_and_no_implicit_substitution(self):
        for title in ("另一项任务", "正在阅读"):
            self.db.add(title)
        self.db.conn.execute("UPDATE tasks SET state='blocked', blocked_from_state='preparing'")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.click("#filter-attention")
            await pilot.press("enter")
            self.assertEqual(app.detail_id, "T-002")
            self.db.conn.execute("UPDATE tasks SET state='preparing',title='授权内容已更新' WHERE task_id='T-002'")
            app.refresh_board()
            await pilot.pause()
            self.assertEqual((app.detail_id, app.selected), ("T-002", "T-001"))
            self.assertIn("已移出当前筛选 · 返回列表", self.frame(app))
            self.assertIn("授权内容已更新", self.frame(app))
            self.assertIn("rex-flow show T-002", self.frame(app))
            await pilot.press("6", "j")
            self.assertIsNone(app.selected)
            self.assertIn("授权内容已更新", self.frame(app))
            await pilot.press("0")
            self.assertNotIn("已移出", self.frame(app))
            self.db.conn.execute("DELETE FROM tasks WHERE task_id='T-002'")
            app.refresh_board()
            await pilot.pause()
            self.assertIsNone(app.detail_id)
            self.assertNotIn("授权内容已更新", self.frame(app))
            self.assertNotIn("另一项任务", self.frame(app))
            await pilot.press("escape")
            self.assertEqual(app.focused.id, "tasks")
            self.assertIn("另一项任务", self.frame(app))

    async def test_detail_focus_scroll_back_resize_and_refresh_recovery(self):
        self.db.add("证据", brief="长简报\n" * 50)
        async with BoardApp(self.repo).run_test(size=(100, 24)) as pilot:
            app = pilot.app
            await pilot.pause()
            self.assertIn("›T-001", self.frame(app))
            await pilot.press("enter")
            scroll = app.query_one("#detail-scroll")
            self.assertIs(app.focused, scroll)
            scroll.scroll_to(y=7, animate=False)
            await pilot.pause()
            await pilot.press("escape", "enter")
            self.assertEqual(scroll.scroll_y, 7)
            for width in (99, 100, 48):
                await pilot.resize_terminal(width, 24)
                self.assertIs(app.focused, scroll)
                self.assert_visible(app, "#detail-scroll")
                self.assertIn("Esc 返回", self.frame(app))
            self.db.add("刷新后出现")
            with patch.object(board, "gui_snapshot", side_effect=sqlite3.OperationalError("SQLite busy")):
                self.assertFalse(app.refresh_board())
                await pilot.pause()
                self.assertIn("刷新失败 · SQLite busy", self.frame(app))
                await pilot.press("escape")
                await pilot.click("#tab-architecture")
                self.assertIn("刷新失败 · SQLite busy", self.frame(app))
            self.assertTrue(app.refresh_board())
            await pilot.pause()
            self.assertNotIn("刷新失败", self.frame(app))
            self.assertIn("T-002", app.records)

    async def test_reorder_reveals_only_a_previously_visible_focused_selection(self):
        for n in range(14):
            self.db.add(f"卡片 {n}")
        async with BoardApp(self.repo).run_test(size=(80, 24)) as pilot:
            app = pilot.app
            listing = app.query_one("#tasks")
            await pilot.press(*("j" * 9))
            tid = app.selected
            card = app.cards[tid]
            self.assertTrue(listing.region.contains_region(card.region))
            self.db._event(tid, "dispatch", role="coder")
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(app.selected, tid)
            self.assertTrue(listing.region.contains_region(card.region))
            listing.scroll_end(animate=False)
            await pilot.pause()
            self.assertFalse(listing.region.overlaps(card.region))
            y = listing.scroll_y
            self.db._event("T-011", "dispatch", role="coder")
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(listing.scroll_y, y)
            await pilot.press("i")
            self.db._event(tid, "dispatch", role="coder")
            app.refresh_board()
            await pilot.pause()
            self.assertEqual(listing.scroll_y, y)
            self.assertEqual(app.focused.id, "title")

    async def test_multiline_composer_paste_and_path_enter_never_submit(self):
        for panel, size in (("all", PHONE), ("composer", (56, 18))):
            async with BoardApp(self.repo, panel=panel).run_test(size=size) as pilot:
                app = pilot.app
                before = len(self.db.tasks())
                self.assertIn("未填路径，派发时独占仓库", self.frame(app))
                await pilot.press("i" if panel == "all" else "ctrl+e")
                title = app.query_one("#title", TaskPrompt)
                app.post_message(events.Paste("完整提交\n第一行\n第二行\n第三行"))
                await pilot.pause()
                await pilot.press("shift+enter", *"ioqjkr123456780")
                expected = "第一行\n第二行\n第三行\nioqjkr123456780"
                self.assertEqual(title.text, "完整提交\n" + expected)
                await self.command(pilot, "paths src/a，src/b")
                await self.command(pilot, "scope web")
                self.assertIs(app.focused, title)
                self.assertEqual(len(self.db.tasks()), before)
                self.assertIn("已设 2 条路径 · Web", self.frame(app))
                await pilot.click("#add")
                self.assertEqual(len(self.db.tasks()), before + 1)
                self.assertEqual(self.db.tasks()[-1]["brief"], expected)
                self.assertEqual(title.text, "")

    async def test_card_state_semantics_counts_and_local_filter_scope(self):
        for n in range(100):
            self.db.add(f"混合 é 任务 {n}")
        for i, state in enumerate(("merged", "merging", "ready_to_merge", "ready_to_merge", "coding"), 1):
            self.db.conn.execute("UPDATE tasks SET state=?, candidate_key=? WHERE task_id=?",
                                 (state, f"key{i}", f"T-{i:03d}"))
        self.db.conn.execute("INSERT INTO merge_ops VALUES('op','T-003','key3','e','main','queued')")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            self.assertIn("阻塞 0", self.rendered(app, "#telemetry"))
            self.assertRegex(self.rendered(app, "#node-queued"), r"待派发 +95")
            await pilot.click("#tab-architecture")
            self.assertRegex(self.rendered(app, "#node-queued"), r"T-100 T-099 \+93")
            await pilot.click("#tab-overview")
            self.assertNotRegex(self.frame(app), r"T-\d{0,2}…")
            listing = app.query_one("#tasks").region
            self.assertEqual(sum(listing.contains_region(c.region) for c in app.cards.values()), 4)
            await pilot.press("8")
            for tid, label in (("T-004", "! 待确认"), ("T-003", "已入队"), ("T-002", "合入中"), ("T-001", "✓ 已合入")):
                card = self.frame(app).splitlines()[app.cards[tid].region.y] + "\n" + self.rendered(app, "#card-" + tid)
                self.assertIn(label, card)
                self.assertIn("8/8", card)
                self.assertEqual("✓" in card, tid == "T-001")
                self.assertNotIn("—→—", card)
                self.assertRegex(card.splitlines()[0], r"\d\d:\d\d ─╮")
            self.assertIn("待1 队1 中1 已1", self.rendered(app, "#node-merge"))
            self.assertIn("队1 中1", self.rendered(app, "#node-merge"))
            self.assertIn("全局最近", self.rendered(app, "#events"))
            await pilot.press("3")
            self.assertEqual(self.frame(app).splitlines()[app.cards["T-005"].region.y].count("编写中"), 1)
            await pilot.press("6")
            self.assertIn("任务 · 验证 · 0 清除", self.frame(app))
        async with BoardApp(self.repo, panel="arch").run_test(size=(84, 18)) as pilot:
            await pilot.press("4")
            self.assertIn("本窗事件 · 变基", self.frame(pilot.app))
            self.assertIn("最近 20 条中无匹配", self.frame(pilot.app))
            await pilot.press("0")
            self.assertIn("全局最近", self.frame(pilot.app))

    async def test_three_receipts_and_compact_header(self):
        for n in range(4):
            self.db.add(f"回执 {n}")
        self.db.conn.execute("UPDATE events SET created_at=0 WHERE task_id='T-002'")
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            recent = self.rendered(pilot.app, "#recent").splitlines()
            self.assertEqual(len(recent), 3)
            self.assertNotIn("回执 0", self.frame(pilot.app))
            self.assertNotRegex(recent[0], r"\d\d-\d\d ")
            self.assertRegex(recent[2], r"\d\d-\d\d \d\d:\d\d")
            self.assertNotIn("rex-flow", self.rendered(pilot.app, "#header"))

    def reviewed_candidate(self):
        tid = self.db.add("等待串行验证", owned_paths=["app"])["task_id"]

        def coder(argv, cwd, **kwargs):
            (cwd / "app").write_text("updated")
            git(cwd, "add", "app")
            git(cwd, "commit", "-qm", "提交候选")
            return subprocess.CompletedProcess(argv, 0)

        scheduler.dispatch_coder(self.db, tid, launch_mode="local", runner=coder)
        task = self.db.prepare(tid)
        review = {k: task[k] for k in ("candidate_key", "base_sha", "head_sha")}
        review.update(decision="approve", risk="medium", findings=["并发时注意写入顺序"],
                      tool_denied=False, context_complete=True)
        reply = scheduler.review_task(self.db, tid, runner=lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(review), stderr=""))
        path = self.db.directory / "artifacts" / reply["attempt_id"] / "review.json"
        self.assertEqual(json.loads(path.read_text()), review)

    async def test_pipeline_filters_and_detail_show_sealed_review_and_prepare_conflict(self):
        self.reviewed_candidate()
        self.db.add("变基冲突")
        self.db.conn.execute("UPDATE tasks SET state='blocked', blocked_from_state='preparing', "
                             "blocked_reason='配置文件存在冲突' WHERE task_id='T-002'")
        self.db.add("排队等待")
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            before = self.db.wait_events()
            for selector in ("#node-verifier", "#card-T-001"):
                self.assertTrue(app.query_one(selector).has_class("st-attention"))
            await pilot.click("#node-verifier")
            self.assert_cards(app, "T-001")
            self.assertTrue(app.query_one("#node-verifier").has_class("st-attention"))
            self.assertTrue(app.query_one("#card-T-001").has_class("st-attention"))
            await pilot.click("#card-T-001")
            detail = str(app.query_one("#detail-body", Static).content)
            for text in ("medium", "并发时注意写入顺序", "rex-flow verify-next"):
                self.assertIn(text, detail)
            await pilot.click("#node-prepare")
            self.assert_cards(app, "T-002")
            await pilot.click("#card-T-002")
            self.assertIn("配置文件存在冲突", str(app.query_one("#detail-body", Static).content))
            await pilot.click("#node-prepare")
            self.assert_cards(app, "T-001", "T-002", "T-003")
            await pilot.click("#filter-attention")
            self.assert_cards(app, "T-002")
            await pilot.click("#filter-all")
            self.assert_cards(app, "T-001", "T-002", "T-003")
            self.assertEqual(self.db.wait_events(), before)

    async def test_phone_keyboard_shortcuts_and_reveal_selection_after_detail(self):
        for n in range(12):
            self.db.add(f"示例 {n}")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            self.assertIn("全部 12", self.rendered(app, "#filter-all"))
            await pilot.press("slash")
            self.assert_visible(app, "#command", "#cmd-paths", "#cmd-scope")
            await pilot.press("escape")
            draft = "任务ioqjkr123456780"
            await pilot.press(*draft)
            self.assertEqual(app.query_one("#title", TaskPrompt).text, draft)
            self.assertNotIn("q 退出", self.rendered(app, "#shortcuts"))
            await pilot.press("escape", "down", "up", "enter", *("j" * 7), "k")
            self.assertIn("T-006", self.rendered(app, "#detail-title"))
            body = app.query_one("#detail-body", Static).content.plain
            self.assertNotIn("T-006", body.splitlines()[0])
            self.assertIn("报告      当前快照无报告", body.splitlines())
            for label in ("Coder", "Reviewer", "Verifier", "最近报告"):
                self.assertNotIn(label, body)
            self.assertIn("q 退出", self.frame(app).splitlines()[-1])
            await pilot.press("escape")
            self.assert_visible(app, "#card-T-006")
            self.assertTrue(app.query_one("#tasks").region.contains_region(
                app.query_one("#card-T-006").region))
            await pilot.press("6")
            self.assert_cards(app)
            await pilot.press("0")
            self.assertEqual(app.query_one("#title", TaskPrompt).text, draft)

    async def test_ready_filter_shows_verifier_count_log_and_command_without_merging(self):
        self.reviewed_candidate()
        task = self.db.task("T-001")
        attempt = self.db.start_attempt("T-001", "verifier", task["head_sha"])
        log = str(self.db.directory / "artifacts" / attempt["attempt_id"] / "verify.log")
        self.db.record_report("T-001", "verifier", **attempt, payload={
            "candidate_key": task["candidate_key"], "passed": True, "test_count": 123, "log_path": log})
        self.db.add("继续排队")
        before = self.db.wait_events()
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            for selector in ("#node-merge", "#card-T-001"):
                self.assertTrue(app.query_one(selector).has_class("st-confirm"))
            await pilot.click("#filter-ready")
            self.assert_cards(app, "T-001")
            self.assertTrue(app.query_one("#card-T-001").has_class("st-confirm"))
            await pilot.press("enter")
            detail = str(app.query_one("#detail-body", Static).content)
            for value in ("Coder", "Reviewer", "Verifier", "123", log, "rex-flow request-merge T-001"):
                self.assertIn(value, detail)
            for name in ("分支", "候选", "预约路径", "界面范围", "建议命令", "Coder",
                         "Reviewer", "Verifier", "最近更新"):
                row = next(line for line in detail.splitlines() if line.startswith(name))
                value = row[len(name):].lstrip()
                self.assertTrue(value)
                self.assertEqual(cell_len(row[:-len(value)]), 10, row)
            history = _details(dict(app.records["T-001"], candidate_key="other")).plain
            self.assertIn("Reviewer  通过", history)
            self.assertIn("历史候选 " + task["candidate_key"][:7], history)
            await pilot.press("escape", "0")
            await pilot.click("#filter-merged")
            self.assert_cards(app)
            self.assertEqual(self.db.wait_events(), before)

    async def test_cancelling_verifier_holds_slot_until_confirmed_exit(self):
        self.reviewed_candidate()
        task = self.db.task("T-001")
        attempt = self.db.start_attempt("T-001", "verifier", task["head_sha"])
        self.db.cancel("T-001")
        async with BoardApp(self.repo).run_test(size=DESKTOP) as pilot:
            app = pilot.app
            self.assertIn("验证 1/1", self.rendered(app, "#telemetry"))
            self.assertIn("▓", self.rendered(app, "#telemetry"))
            await pilot.click("#node-verifier")
            self.assert_cards(app, "T-001")
            self.db.stop_attempt("T-001", attempt["attempt_id"])
            app.refresh_board()
            await pilot.pause()
            self.assertIn("验证 0/1", self.rendered(app, "#telemetry"))
            self.assert_cards(app)

    async def test_drop_images_keeps_text_selection_and_submits_only_on_enter(self):
        first = self.repo.parent / "截图 3.22.13\u202fPM.PNG"
        second = self.repo.parent / "方案 2.webp"
        first.write_bytes(b"first image")
        second.write_bytes(b"second image")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            await pilot.press("i", "修", "图", "left")
            prompt = app.focused
            app.post_message(events.Paste(f"'{first}' {second.as_uri()} "))
            await pilot.pause()
            self.assertIs(app.focused, prompt)
            self.assertEqual((prompt.text, prompt.cursor_location), ("修[图片 #1][图片 #2]图", (0, 15)))
            self.assertEqual(app.files, [str(first), str(second)])
            self.assertIn("修[图片 #1][图片 #2]图", self.frame(app))
            self.assert_visible(app, "#title", "#add")
            self.assert_hidden(app, "#file-box", "#attach")
            await pilot.press("left")
            self.assertEqual(prompt.cursor_location, (0, 8))
            await pilot.press("right", "backspace")
            self.assertIs(app.focused, prompt)
            self.assertEqual(app.files, [str(first)])
            self.assertEqual(prompt.text, "修[图片 #1]图")
            await pilot.press("ctrl+z")
            self.assertEqual(app.files, [str(first), str(second)])
            await pilot.press("ctrl+y")
            self.assertEqual(app.files, [str(first)])
            app.post_message(events.Paste(str(first).replace(" ", "\\ ")))
            await pilot.pause()
            self.assertEqual(app.files, [str(first)])
            await pilot.press("复")
            self.assertEqual(prompt.text, "修[图片 #1]复图")
            self.assertEqual(self.db.tasks(), [])
            self.assertFalse(list((self.db.directory / "briefs").glob("files-*")))
            await pilot.press("enter")
            await pilot.pause()
            task, = self.db.tasks()
            self.assertEqual((task["title"], task["brief"]), ("修复图", ""))
            file, = task["attachments"]
            self.assertEqual(file["name"], first.name)
            self.assertEqual(Path(file["path"]).read_bytes(), first.read_bytes())
            self.assertEqual(prompt.text, "")
            await pilot.press("up")
            self.assertEqual(prompt.text, "修复图")
            self.assertFalse(app.files)

    async def test_inline_image_is_an_editable_object_not_authority_from_text(self):
        image = self.repo.parent / "草图.png"
        image.write_bytes(b"image")
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            prompt = app.focused
            await pilot.press("上", "次", "enter")
            app.post_message(events.Paste(str(image)))
            await pilot.pause()
            await pilot.press("对", "照", "up")
            self.assertEqual((prompt.text, app.files), ("上次", []))
            await pilot.press("down")
            self.assertEqual((prompt.text, app.files), ("[图片 #1]对照", [str(image)]))
            await pilot.press("ctrl+a", "shift+right", "新")
            self.assertEqual((prompt.text, app.files), ("新对照", []))
            await pilot.press("ctrl+z", "ctrl+a", "delete")
            self.assertEqual((prompt.text, app.files), ("对照", []))
            app.post_message(events.Paste("[图片 #1]"))
            await pilot.pause()
            self.assertEqual(prompt.text, "[图片 #1]对照")
            await pilot.press("enter")
            task = self.db.task("T-002")
            self.assertEqual((task["title"], task["attachments"]), ("[图片 #1]对照", []))

    async def test_drop_images_from_composer_receipts_and_fallback_to_review(self):
        image = self.repo.parent / "参考图.jpg"
        image.write_bytes(b"image")
        link = self.repo.parent / "link.png"
        link.symlink_to(image)
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            await pilot.press("escape")
            app.post_message(events.Paste(str(image)))
            await pilot.pause()
            self.assertEqual(app.focused.id, "title")
            self.assertEqual(app.files, [str(image)])
            await pilot.press("a", "backspace")
            self.assertEqual(app.files, [str(image)])
            for path in (str(link), str(self.repo / "missing.png"),
                         " ".join(str(self.repo / f"{i}.png") for i in range(13))):
                app.post_message(events.Paste(path))
                await pilot.pause()
                self.assertEqual(app.focused.id, "file-paths")
                self.assert_hidden(app, "#title")
                await pilot.press("escape")
                self.assertEqual(app.files, [str(image)])
            image.unlink()
            await pilot.press("a", "enter")
            await pilot.pause()
            self.assertIn("添加失败", self.frame(app))
            self.assertEqual(app.files, [str(image)])
            self.assertEqual(app.query_one("#title", TaskPrompt).text, "[图片 #1]a")
            self.assertEqual(self.db.tasks(), [])

    async def test_rex_phone_paste_batch_confirm_and_dispatch(self):
        screenshot = self.repo.parent / "界面 1.png"
        doc = self.repo.parent / "参考 文档.pdf"
        screenshot.write_bytes(b"\x89PNG\r\n\x1a\n")
        doc.write_bytes(b"PDF document")
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            self.assertEqual(app.focused.id, "tasks")
            app.post_message(events.Paste(str(screenshot)))
            await pilot.pause()
            self.assertEqual(app.focused.id, "title")
            self.assertEqual(app.files, [str(screenshot)])
            self.assertIn("[图片 #1]", self.frame(app))
            await pilot.press("backspace")
            self.assertEqual(app.files, [])
            self.assertEqual(app.focused.id, "title")
            await self.command(pilot, "files")
            app.post_message(events.Paste(f"修复列表 '{screenshot}'"))
            await pilot.pause()
            app.post_message(events.Paste(doc.as_uri()))
            await pilot.pause()
            self.assertIn("随附文字将填入任务输入框", self.frame(app))
            self.assertEqual(app.focused.text.splitlines(), [str(screenshot), str(doc)])
            await pilot.click("#accept-files")
            self.assertEqual(app.files, [str(screenshot), str(doc)])
            self.assertEqual(app.query_one("#title", TaskPrompt).plain, "修复列表")
            self.assertEqual(self.db.tasks(), [])
            await self.command(pilot, "files")
            await pilot.click("#clear-files")
            await pilot.click("#accept-files")
            app.query_one("#title", TaskPrompt).text = ""
            app.post_message(events.Paste(f"修复列表 '{screenshot}' {doc.as_uri()} "))
            await pilot.pause()
            self.assert_visible(app, "#file-paths", "#accept-files")
            self.assertEqual(app.focused.id, "file-paths")
            self.assertEqual(app.focused.text.splitlines(), [str(screenshot), str(doc)])
            await pilot.press("enter")
            self.assertEqual(self.db.tasks(), [])
            await pilot.click("#accept-files")
            await pilot.pause()
            self.assertEqual(app.query_one("#title", TaskPrompt).plain, "修复列表")
            self.assertIn("[图片 #1][文件 #1]", self.frame(app))
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(len(self.db.tasks()), 1)
            self.assertEqual(app.files, [])
            self.assertIn("附件 2 个", self.frame(app))
            await pilot.click("#card-T-001")
            self.assertIn("界面 1.png", self.frame(app))
        task = self.db.task("T-001")
        self.assertEqual(task["title"], "修复列表")
        self.assertEqual(task["owned_paths"], [])
        self.assertEqual(task["brief"], "")
        self.assertEqual([item["name"] for item in task["attachments"]], [screenshot.name, doc.name])
        copied = Path(task["attachments"][0]["path"])
        self.assertTrue(copied.is_relative_to(self.db.directory))
        self.assertEqual(copied.stat().st_mode & 0o777, 0o400)
        screenshot.unlink()
        doc.unlink()
        self.assertEqual(copied.read_bytes(), b"\x89PNG\r\n\x1a\n")
        updated = self.db.update("T-001", brief="保留附件")
        self.assertEqual(updated["attachments"], task["attachments"])
        self.assertNotEqual(updated["brief_digest"], task["brief_digest"])
        self.assertEqual(self.db.update("T-001", brief="")["brief_digest"], task["brief_digest"])
        from rex_flow import wrapper
        brief, _ = wrapper.write_immutable_brief(self.db.directory, task, 1, {})
        self.assertIn(str(copied), brief.read_text())
        copied.chmod(0o600)
        copied.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "附件已变更"):
            scheduler.dispatch_coder(self.db, "T-001", launch_mode="local")
        self.assertEqual(self.db.task("T-001")["state"], "queued")

    async def test_rex_composer_edit_cancel_clear_failed_upload_keeps_draft(self):
        file = self.repo.parent / "附件 2.png"
        async with BoardApp(self.repo, panel="composer").run_test(size=(56, 18)) as pilot:
            app = pilot.app
            title = app.query_one("#title", TaskPrompt)
            await pilot.press(*"保留标题", "ctrl+j")
            title.post_message(events.Paste("/tmp/path.md"))
            await pilot.pause()
            await pilot.click("#literal-files")
            self.assertEqual(title.text, "保留标题\n/tmp/path.md")
            await self.command(pilot, "files")
            app.post_message(events.Paste(str(file).replace(" ", "\\ ")))
            await pilot.pause()
            await pilot.click("#accept-files")
            await pilot.click("#add")
            await pilot.pause()
            self.assertIn("添加失败", self.frame(app))
            self.assertEqual(app.files, [str(file)])
            self.assertEqual(title.plain, "保留标题\n/tmp/path.md")
            self.assertEqual(self.db.tasks(), [])
            await self.command(pilot, "files")
            await pilot.click("#clear-files")
            await pilot.press("escape")
            self.assertEqual(app.files, [str(file)])
            await self.command(pilot, "files")
            await pilot.click("#clear-files")
            await pilot.click("#accept-files")
            self.assertFalse(app.files)
            self.assertEqual(title.text, "保留标题\n/tmp/path.md")

    def test_attachment_permissions_limits_and_atomic_rollback(self):
        from rex_flow import attachments
        file = self.repo.parent / "test.dat"
        file.write_bytes(b"file")
        link = self.repo.parent / "link"
        link.symlink_to(file)
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            with self.assertRaises(PermissionError):
                self.db.add("无权读取", attachment_paths=[file])
        with patch.object(attachments, "MAX_BYTES", 6):
            for paths in ([link], [self.repo], [file, file], [file] * 13):
                with self.assertRaises(ValueError):
                    self.db.add("无效", attachment_paths=paths)
        with self.assertRaises(ValueError):
            self.db.add("无效预约", owned_paths=["../outside"], attachment_paths=[file])
        self.assertEqual(self.db.tasks(), [])
        self.assertFalse(list((self.db.directory / "briefs").glob("files-*")))
        args = cli.build_parser().parse_args(["--repo", str(self.repo), "add", "命令行", "--attach", str(file)])
        self.assertEqual(cli.run(args)["attachments"][0]["name"], file.name)

    async def test_authenticated_coder_is_readonly(self):
        tid = self.db.add("执行中的任务")["task_id"]
        base = git(self.repo, "rev-parse", "HEAD")
        ref = f"refs/heads/flow/{tid}"
        tree = create_worktree(self.repo, self.db.directory / "worktrees" / tid, ref, base)
        attempt = self.db.start_attempt(tid, "coder", base, worktree=tree, task_ref=ref)
        token = attempt["token"]
        self.assertEqual(self.db.validate_token("coder", token), tid)
        self.db.add("不属于当前令牌的任务")
        before = self.db.tasks()
        with patch.dict(os.environ, REX_FLOW_ROLE="coder", REX_FLOW_ATTEMPT_TOKEN=token):
            args = cli.build_parser().parse_args(["--repo", str(self.repo), "board"])
            with patch.object(board, "_gui_entrypoint", return_value=None):
                with self.assertRaises(PermissionError):
                    cli.run(args)
            with patch.object(board, "_gui_entrypoint") as entry:
                cli.run(args)
                entry.return_value.assert_called_once()
            with patch.object(board, "gui_snapshot", side_effect=AssertionError("禁止项目快照")):
                await self.check_worker_view(tid, before, attempt)

    async def check_worker_view(self, tid, before, attempt):
        async with BoardApp(self.repo).run_test(size=PHONE) as pilot:
            app = pilot.app
            title = app.query_one("#title", TaskPrompt)
            self.assertTrue(title.disabled)
            self.assertTrue(app.query_one("#add").disabled)
            self.assertIn("当前角色只读", self.rendered(app, "#status"))
            self.assert_cards(app, tid)
            self.assertNotIn("T-002", self.rendered(app, "#events"))
            self.assertNotIn("i 输入", self.rendered(app, "#shortcuts"))
            self.assertTrue(app.query_one("#commands").is_disabled)
            await pilot.press("slash")
            self.assertFalse(app.command_open)
            app.post_message(events.Paste("不能绕过只读"))
            await pilot.pause()
            self.assertEqual(title.text, "")
            title.text = "越权尝试"
            await pilot.click("#add")
            title.post_message(events.Key("enter", "\r"))
            await app._submit()
            await pilot.pause()
            self.assertEqual(self.db.tasks(), before)
            await pilot.press("enter")
            self.assertEqual(app.detail_id, tid)
            with patch.dict(os.environ, REX_FLOW_ROLE="human"):
                del os.environ["REX_FLOW_ATTEMPT_TOKEN"]
                self.db.stop_attempt(tid, attempt["attempt_id"])
            app.refresh_board()
            await pilot.pause()
            self.assert_cards(app)
            self.assertNotIn(tid, str(app.query_one("#detail-body", Static).content))
            self.assertIsNone(app.detail_id)
            self.assertIn("任务令牌已失效", self.frame(app))


if __name__ == "__main__":
    unittest.main()
