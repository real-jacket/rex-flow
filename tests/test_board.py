"""Offline Board tests using real SQLite snapshots and a simulated curses screen."""

import base64
from contextlib import redirect_stdout
import curses
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import board, config
from rex_flow.db import Database
from rex_flow.git_ops import git


def records(stream):
    result = []
    for record in stream.getvalue().split("\033\\"):
        if record:
            assert record.startswith("\033]7501;")
            pairs = record.removeprefix("\033]7501;").split(":")
            result.append(dict(pair.split("=", 1) for pair in pairs))
    return result


class OscTests(unittest.TestCase):
    def test_untrusted_text_cannot_inject_a_control_or_split_utf8(self):
        raw = "\033]7501;state=clear\007\x00\x85\u202e" + "中文🚀" * 1200
        seq = board.osc_record("abcdef123456-项目", "T-001", "blocked", raw, raw)
        self.assertEqual(seq.count("\033]7501;"), 1)
        self.assertLessEqual(len(seq.encode("ascii")), 4096)
        row, = records(io.StringIO(seq))
        self.assertEqual(row["app"], "rex-flow-board")
        self.assertEqual(row["id"], "flow/abcdef123456/T-001")
        for key, bound in (("title", 192), ("msg", 2048)):
            data = base64.b64decode(row[key], validate=True)
            self.assertLessEqual(len(data), bound)
            self.assertGreater(len(data), bound - 4)
            self.assertTrue(data.decode("utf-8").isprintable())
            self.assertIn("中文", data.decode())
        for task_id in ("", "a/b", "x:state=clear", "a" * 33):
            with self.assertRaises(ValueError):
                board.osc_record("demo", task_id, "clear")

    def test_rate_limit_deduplication_and_precise_clear_for_removal_and_exit(self):
        stream = io.StringIO()
        publish = board.OscPublisher("demo", stream)
        tasks = [dict(task_id=f"T-{i}", state="coding", title="编码")
                 for i in range(board.OSC_LIMIT + 2)]
        publish.update(tasks, now=0)
        self.assertEqual(len(records(stream)), board.OSC_LIMIT)
        tasks[0]["title"] = "已更新"
        publish.update(tasks, now=0.5)
        self.assertEqual(len(records(stream)), board.OSC_LIMIT)
        publish.update(tasks, now=1)
        publish.update(tasks, now=2)
        self.assertEqual(len(records(stream)), board.OSC_LIMIT + 1)
        tasks[0]["state"] = "merged"
        tasks.pop(1)
        publish.update(tasks, now=3)
        clear = [r["id"] for r in records(stream) if r["state"] == "clear"]
        self.assertCountEqual(clear, ["flow/demo/T-0", "flow/demo/T-1"])
        publish.close()
        publish.close()
        rows = records(stream)
        sent = {r["id"] for r in rows if r["state"] != "clear"}
        self.assertCountEqual([r["id"] for r in rows if r["state"] == "clear"], sent)

    def test_chinese_wrapping_preserves_combining_marks(self):
        self.assertEqual(board._wrap("AB界e\u0301图", 4), ["AB界", "e\u0301图"])
        self.assertEqual(board._wrap("中英字", 3), ["中", "英", "字"])


class BoardTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".board-test-"))
        root = Path(tmp)
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "TMPDIR": tmp, "HOME": tmp, "TERM": "xterm",
            "REX_FLOW_STATE_DIR": str(root / "board #?"),
        }, clear=True))
        self.repo = root / "项目"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.conf = config.init_project(self.repo)
        self.directory = config.project_dir(self.repo)

    def test_never_initializes_a_missing_db(self):
        path = self.directory / "state.db"
        with self.assertRaises(sqlite3.OperationalError):
            board.run(self.repo, once=True)
        self.assertFalse(path.exists())

    def test_snapshot_reads_wal_without_advancing_cursors_or_writing(self):
        with Database(self.repo) as db:
            a = db.add("任务甲\033]0;hidden\007\nlog")
            db.add("任务乙", depends_on=[a["task_id"]])
            db.add("任务丙")
            db.add("任务丁")
            db.add("任务戊")
            db.cancel("T-005")
            db.conn.execute("UPDATE tasks SET state='blocked', blocked_reason='需处理冲突' "
                            "WHERE task_id='T-003'")
            db.conn.execute("UPDATE tasks SET state='ready_to_merge',base_sha=?,head_sha=?,"
                            "candidate_key='candidate' WHERE task_id='T-004'", ("1" * 40, "2" * 40))
            db.conn.execute("INSERT INTO acceptances VALUES ('candidate','{}','evidence/说明','digest')")
            events = db.wait_events()
            version = db.conn.execute("PRAGMA data_version").fetchone()[0]
            stream = io.StringIO()
            with redirect_stdout(stream), patch.object(curses, "wrapper") as wrapper:
                board.run(self.repo)
            wrapper.assert_not_called()
            text = stream.getvalue()
            self.assertNotIn("\033", text)
            self.assertNotIn("T-005", text)
            for fragment in (db.project_id, "refs/heads/main", f"seq={events[-1]['seq']}",
                             "任务甲", "等待上游 T-001", "blocked", "需处理冲突", "1111111→2222222",
                             "rex-flow request-merge T-004", "evidence/说明"):
                self.assertIn(fragment, text)
            self.assertEqual(db.wait_events(), events)
            self.assertEqual(db.conn.execute("SELECT * FROM cursors").fetchall(), [])
            self.assertEqual(db.conn.execute("PRAGMA data_version").fetchone()[0], version)

    def test_confirmed_merge_shows_only_the_current_queued_operation(self):
        op = "d0294ecd-2f1d-4039-a0bb-10b025677eb4"
        with Database(self.repo) as db:
            db.add("已确认合入")
            db.conn.execute("UPDATE tasks SET state='ready_to_merge',candidate_key='current'")
            for oid, key, status in ((op, "current", "queued"), ("old", "prev", "queued"),
                                     ("unused", "current", "requested")):
                db.conn.execute("INSERT INTO merge_ops VALUES (?, 'T-001', ?, 'digest', 'main', ?)",
                                (oid, key, status))
            out = io.StringIO()
            with redirect_stdout(out):
                board.run(self.repo, once=True, plain=True)
            text = out.getvalue()
            self.assertIn("已确认，等待合入", text)
            self.assertIn(f"rex-flow status --op-id {op}", text)
            self.assertNotIn("request-merge", text)
            self.assertEqual(text.count("status --op-id"), 1)
            stream = io.StringIO()
            board.OscPublisher(db.project_id, stream).update(board._snapshot(db.conn, self.directory)[1])
            self.assertEqual(records(stream)[0]["state"], "working")

    def test_interactive_detail_navigation_resize_and_forced_refresh(self):
        with Database(self.repo) as db:
            db.add("任务一")
            db.add("任务二", brief="第二项的详细说明")
            db.conn.execute("UPDATE tasks SET state='verify_queued',candidate_key='k' "
                            "WHERE task_id='T-002'")
            db.conn.execute("INSERT INTO attempts VALUES ('id','T-002','reviewer',0,"
                            "'base','brief','k','hidden','reported',0)")
            db.conn.execute("INSERT INTO reports VALUES ('id','digest',?,'{}')",
                            (json.dumps({"decision": "approve", "risk": "low"}),))
            screen = Mock()
            screen.getmaxyx.return_value = (18, 75)
            screen.getch.side_effect = [ord("j"), 10, curses.KEY_DOWN, curses.KEY_UP,
                                        curses.KEY_RESIZE, 10, ord("k"), ord("r"), ord("q")]
            with patch.object(board, "_snapshot", wraps=board._snapshot) as read:
                board._interactive(screen, db.conn, self.conf, self.directory, None)
            self.assertEqual(read.call_count, 2)
            text = "\n".join(c.args[2] for c in screen.addstr.call_args_list)
            self.assertIn("第二项的详细说明", text)
            self.assertIn("approve", text)
            self.assertIn("review.json", text)
            self.assertIn("rex-flow verify-next", text)
            self.assertNotIn("hidden", text)
            self.assertEqual(db.task("T-002")["state"], "verify_queued")

    def test_missing_terminfo_falls_back_to_one_plain_snapshot(self):
        with Database(self.repo) as db:
            db.add("终端降级")
        stream = io.StringIO()
        stream.isatty = lambda: True
        with redirect_stdout(stream), patch("sys.stdin.isatty", return_value=True), \
                patch.object(curses, "wrapper", side_effect=curses.error) as wrapper:
            board.run(self.repo)
        wrapper.assert_called_once()
        self.assertEqual(stream.getvalue().count("终端降级"), 1)
        self.assertNotIn("\033", stream.getvalue())

    def test_data_version_polls_do_not_redraw_unchanged_frames(self):
        with Database(self.repo) as reader, Database(self.repo) as writer:
            screen = Mock()
            screen.getmaxyx.return_value = (12, 50)

            def key():
                if screen.getch.call_count == 2:
                    writer.add("新任务")
                return ord("q") if screen.getch.call_count == 3 else -1

            screen.getch.side_effect = key
            with patch("rex_flow.board.time.monotonic", side_effect=[0, 0, 1, 1, 2, 2]):
                board._interactive(screen, reader.conn, self.conf, self.directory, None)
            self.assertEqual(screen.refresh.call_count, 2)
            self.assertIn("新任务", "".join(c.args[2] for c in screen.addstr.call_args_list))
            self.assertTrue(all(c.args[0] == 1000 for c in screen.timeout.call_args_list))

    def test_single_publisher_releases_lock_and_clears_on_exception(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            with self.assertRaises(KeyboardInterrupt), board._publisher(self.directory, True) as p:
                with self.assertRaises(ValueError), board._publisher(self.directory, True):
                    self.fail("不应允许重复发布")
                p.update([dict(task_id="T-001", state="coding", title="任务")])
                raise KeyboardInterrupt
            with board._publisher(self.directory, True):
                pass
        first, last = records(stream)
        self.assertEqual(first["state"], "working")
        self.assertEqual(last, {"state": "clear", "id": first["id"]})
