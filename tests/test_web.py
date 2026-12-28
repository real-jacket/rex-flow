"""Exercise the actual loopback HTTP boundary against an isolated WAL project."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import attachments, cli, config, web
from rex_flow.db import Database
from rex_flow.git_ops import git


def upload(payload=b"", **changes):
    data = dict(title="检查手机", brief="第一行\n第二行", paths=["src/app"], scope="ios", files=[])
    data.update(changes)
    return json.dumps(data, ensure_ascii=False).encode() + b"\n" + payload


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".web-test-")))
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": str(tmp), "TMPDIR": str(tmp),
            "REX_FLOW_STATE_DIR": str(tmp / "state")}, clear=True))
        self.repo = tmp / "项目 #1"
        self.repo.mkdir()
        git(self.repo, "init", "-qb", "main")
        self.config = config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))

    def serve(self, add=False):
        server = self.enterContext(web.WebBoard(self.repo, allow_add=add))
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.server = server
        return server

    def request(self, path="/api/board", body=None, **headers):
        s = self.server
        defaults = {"Authorization": "Bearer " + s.token, "Host": f"localhost:{s.server_port}"}
        if body is not None:
            defaults.update({"Content-Type": "application/octet-stream", "Origin": s.origin,
                             "Idempotency-Key": "a" * 32})
        conn = HTTPConnection(*s.server_address, timeout=15)
        try:
            conn.request("GET" if body is None else "POST", path, body, defaults | headers)
            response = conn.getresponse()
            data = response.read()
            if data and response.headers.get_content_type() == "application/json":
                data = json.loads(data)
            return response.status, data, response.headers
        finally:
            conn.close()

    def test_cli_and_role_gates_precede_project_lookup(self):
        parser = cli.build_parser()
        args = parser.parse_args(["--repo", str(self.repo), "web", "--leaf", "--allow-add"])
        with patch.object(web, "run") as run:
            cli.run(args)
            run.assert_called_once_with(self.repo, allow_add=True, leaf=True)
        for role in ("coder", "reviewer", "verifier", "lead", "human"):
            with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN="worker"):
                with self.assertRaises(PermissionError):
                    cli.run(args)
                with self.assertRaises(PermissionError):
                    web.WebBoard(self.repo / "missing")
        with patch.dict(os.environ, REX_FLOW_ROLE="lead"):
            with self.assertRaises(PermissionError):
                web.WebBoard(self.repo, allow_add=True)
            self.assertFalse(self.serve().snapshot()["allowAdd"])

    def test_assets_auth_origin_and_default_readonly(self):
        s = self.serve()
        self.assertEqual(s.server_address[0], "127.0.0.1")
        for path in ("/", "/board.css", "/board.js"):
            status, data, headers = self.request(path, Authorization="")
            self.assertEqual(status, 200)
            self.assertNotIn(s.token.encode(), data)
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Cache-Control"], "no-store")
        for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"},
                        {"Host": "foreign.example"}, {"Origin": "https://example.org"},
                        {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.request(**headers)[0], 403)
        self.assertEqual(self.request("/api/tasks", upload())[0], 403)
        for path in ("/state.db", "/../web.py", "/api/merge", "/api/dispatch", "/api/board?repo=other"):
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.db.tasks(), [])

    def test_live_snapshot_etag_and_project_change(self):
        self.serve()
        status, empty, headers = self.request()
        self.assertEqual((status, empty["tasks"], empty["seq"]), (200, [], 0))
        self.assertEqual((empty["project"], empty["branch"]), ("项目 #1", "main"))
        self.assertEqual(len(empty["stations"]), 8)
        cache = {"If-None-Match": headers["ETag"]}
        self.assertEqual(self.request(**cache)[:2], (304, b""))
        self.db.add("<img src=x>", brief="一\n二")
        status, data, _ = self.request(**cache)
        self.assertEqual(status, 200)
        self.assertEqual(data["tasks"][0]["title"], "<img src=x>")
        self.assertEqual(data["tasks"][0]["brief"], "一\n二")
        config.save_config(self.repo, dict(self.config, target_ref="refs/heads/other"))
        self.assertEqual(self.request()[0], 403)

    def test_states_conflict_and_private_fields(self):
        self.serve()
        for i, state in enumerate(("blocked", "ready_to_merge", "ready_to_merge", "merged")):
            tid = self.db.add(str(i))["task_id"]
            self.db.conn.execute("UPDATE tasks SET state=?,candidate_key=?,blocked_from_state=?,"
                                 "blocked_reason=? WHERE task_id=?", (state, "secret"+str(i),
                                 "preparing" if not i else None,
                                 'rebase_conflict ["a", "b"] /private/worktree' if not i else None, tid))
        self.db.conn.execute("INSERT INTO merge_ops VALUES ('op','T-003','secret2','proof','main','queued')")
        _, data, _ = self.request()
        self.assertNotIn("secret", str(data))
        self.assertNotIn("/private/worktree", str(data))
        rows = sorted(data["tasks"], key=lambda t: t["id"])
        self.assertEqual([t["label"] for t in rows], ["变基冲突", "待确认", "已入队", "已合入"])
        self.assertEqual([t["attention"] for t in rows], [True, True, False, False])
        self.assertEqual(rows[0]["conflicts"], ["a", "b"])
        self.assertEqual(rows[0]["stage"], "prepare")
        self.assertEqual(rows[0]["command"], "rex-flow prepare T-001")

    def test_human_upload_retry_and_digest(self):
        self.serve(True)
        raw = b"\x89PNG\n\x00"
        meta = [{"name": "截图.png", "size": len(raw)}, {"name": "截图.png", "size": 2}]
        body = upload(raw+b"ok", files=meta)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.request("/api/tasks", body)[:2], range(2)))
        self.assertEqual(replies, [(201, {"id": "T-001"})] * 2)
        self.assertEqual(self.request("/api/tasks", upload())[0], 409)
        task, = self.db.tasks()
        attachments.verify(self.db.directory, task)
        self.assertEqual(task["brief"], "第一行\n第二行")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["owned_paths"], ["src/app"])
        self.assertIn("ios", task["required_scopes"])
        self.assertEqual([Path(f["path"]).read_bytes() for f in task["attachments"]], [raw,b"ok"])
        self.assertEqual(self.request()[1]["tasks"][0]["files"], meta)
        self.assertEqual(len(self.db.wait_events()), 1)

    def test_invalid_inputs_and_rollback(self):
        self.serve(True)
        for name in ("..", ".", "/tmp/foo", "a/b", "bad\nname", "a\\b"):
            self.assertEqual(self.request("/api/tasks", upload(files=[dict(name=name, size=0)]))[0], 400)
        for body in (upload(paths=["../unsafe"]), upload(title=" "), upload(scope="unknown"),
                     upload(files=[dict(name="z", size=0)]*13), upload(b"extra"),
                     upload(files=[dict(name="x", size=1)]), upload(attachment_paths=["host"]),
                     upload(b"a", files=[dict(name="a", size=1)], paths=[".git/config"])):
            self.assertEqual(self.request("/api/tasks", body)[0], 400)
        self.assertEqual(self.request("/api/tasks", upload(), Origin="null")[0], 403)
        self.assertEqual(self.request("/api/tasks", upload(), **{"Content-Length":"999999999"})[0], 413)
        self.assertEqual(list((self.db.directory / "briefs").iterdir()), [])
        self.assertFalse(self.db.tasks())

    def test_leaf_ticket_is_single_use_and_expires(self):
        s = self.serve()
        s.ticket, s.ticket_expiry = "test", time.monotonic() + 5
        def exchange():
            return self.request("/api/leaf", b"", Authorization="Bearer test")
        self.assertEqual(exchange()[:2], (200, {"token": s.token}))
        self.assertEqual(exchange()[0], 403)
        s.ticket, s.ticket_expiry = "test", time.monotonic() - 1
        self.assertEqual(exchange()[0], 403)

    def test_busy_recovers_and_lost_role_clears_access(self):
        self.serve(True)
        with patch.object(web.board, "gui_snapshot", side_effect=sqlite3.OperationalError("private")):
            status, data, _ = self.request()
            self.assertEqual(status, 503)
            self.assertNotIn("private", str(data))
        self.assertEqual(self.request()[0], 200)
        with patch.dict(os.environ, REX_FLOW_ATTEMPT_TOKEN="worker"):
            self.assertEqual(self.request()[0], 403)
            self.assertEqual(self.request("/api/tasks", upload())[0], 403)

    def test_missing_database_never_initialized(self):
        repo = self.repo.parent / "empty"
        repo.mkdir()
        git(repo, "init", "-qb", "main")
        config.init_project(repo)
        with self.assertRaises(sqlite3.OperationalError):
            web.WebBoard(repo)
        self.assertFalse((config.project_dir(repo) / "state.db").exists())
