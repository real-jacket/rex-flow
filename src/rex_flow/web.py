"""Single-project loopback board. Serve only bundled assets and a scoped API."""

from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

from . import attachments, board, models
from .config import load_config, project_dir
from .db import Database

_ASSETS = {"/": ("index.html", "text/html"), "/board.css": ("board.css", "text/css"),
           "/board.js": ("board.js", "text/javascript")}
_META_LIMIT = 128 * 1024


class DuplicateKey(ValueError):
    """The client reused a submission ID for different bytes."""


def _task(row):
    # Never serialize the DB row, event payloads, worker reports or attachment paths.
    files = json.loads(row.get("attachments", "[]"))
    reason = row["reason"]
    conflicts = []
    if reason.startswith("rebase_conflict "):
        try:
            names, _ = json.JSONDecoder().raw_decode(reason.split(" ", 1)[1].lstrip())
            if isinstance(names, list):
                conflicts = [name for name in names if isinstance(name, str)]
        except (ValueError, RecursionError):
            pass
        reason = f"变基冲突 · {len(conflicts)} 个文件" if conflicts else "变基冲突"
    return dict(id=row["task_id"], title=row["title"], brief=row["brief"],
                state=board._display_state(row), label=board.state_label(row),
                stage=board._station(row), attention=board._needs_attention(row),
                terminal=row["state"] in models.TERMINAL_STATES, updated=row["updated"],
                branch=row["task_ref"], base=row["base_sha"], head=row["head_sha"],
                note=reason, command=row["next"], conflicts=conflicts,
                paths=json.loads(row["owned_paths"]), scopes=json.loads(row["required_scopes"]),
                files=[dict(name=f["name"], size=f["size"]) for f in files])


def _submission(stream, length, folder):
    # One UTF-8 JSON line, then the raw File bodies in order. No local path input.
    line = stream.readline(min(length, _META_LIMIT + 1))
    if not line.endswith(b"\n") or len(line) > _META_LIMIT:
        raise ValueError
    data = json.loads(line.decode("utf-8"))
    if not isinstance(data, dict) or set(data) != {"title", "brief", "paths", "scope", "files"}:
        raise ValueError
    title, brief, paths, scope, files = (data[k] for k in ("title", "brief", "paths", "scope", "files"))
    if (not isinstance(title, str) or not title.strip() or len(title) > 200
            or not isinstance(brief, str) or len(brief) > 16000 or not isinstance(scope, str)
            or not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths)
            or not isinstance(files, list) or len(files) > attachments.MAX_FILES):
        raise ValueError
    remaining = length - len(line)
    if remaining > attachments.MAX_BYTES:
        raise ValueError
    sources = []
    fingerprint = hashlib.sha256(line)
    for i, item in enumerate(files):
        if not isinstance(item, dict) or set(item) != {"name", "size"}:
            raise ValueError
        name, size = item["name"], item["size"]
        if (not isinstance(name, str) or not name.isprintable() or not name.strip()
                or name in {".", ".."} or "/" in name or "\\" in name or len(name.encode()) > 255
                or type(size) is not int or not 0 <= size <= remaining):
            raise ValueError
        path = folder / str(i) / name
        path.parent.mkdir(mode=0o700)
        with path.open("xb") as out:
            remaining -= size
            while size:
                chunk = stream.read(min(size, 256 * 1024))
                if not chunk:
                    raise ValueError
                fingerprint.update(chunk)
                out.write(chunk)
                size -= len(chunk)
        sources.append(path)
    if remaining:
        raise ValueError
    return fingerprint.digest(), dict(title=title.strip(), brief=brief, owned_paths=paths,
                                      ui_scope=scope, attachment_paths=sources)


class WebBoard(ThreadingHTTPServer):
    # Let an in-flight private upload finish or roll back on Ctrl+C.
    daemon_threads = False

    def __init__(self, repo, *, allow_add=False):
        role = models.authorize("web")
        if allow_add and role != "human":
            raise PermissionError("仅人工可启用网页录入")
        self.allow_add = allow_add
        self.config = load_config(repo)
        self.repo = Path(self.config["main_repo"])
        self.directory = project_dir(repo)
        with closing(board.open_reader(self.config, self.directory)):
            pass
        self.identity = self._identity()
        self.token = secrets.token_urlsafe(32)
        self.ticket = None
        self.lock = threading.Lock()
        self.saved = {}
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://localhost:{self.server_port}"
        self.url = self.origin + "/#" + self.token

    def _identity(self):
        config = (self.directory / "config.json").lstat()
        db = (self.directory / "state.db").lstat()
        return config.st_ino, config.st_mtime_ns, db.st_dev, db.st_ino

    def check_project(self):
        models.authorize("web")
        try:
            if self._identity() == self.identity and not self.directory.is_symlink():
                return
        except FileNotFoundError:
            pass
        raise PermissionError

    def snapshot(self):
        self.check_project()
        with closing(board.open_reader(self.config, self.directory)) as reader:
            seq, rows, _ = board.gui_snapshot(reader, self.directory, panel="arch")
        return dict(project=self.repo.name, branch=self.config["target_ref"].removeprefix("refs/heads/"),
                    seq=seq, tasks=[_task(row) for row in rows], allowAdd=self.allow_add,
                    stations=[dict(id=k, name=v) for k, v in board.STATION_NAMES.items()])

    def add(self, key, fingerprint, fields):
        with self.lock:
            self.check_project()
            if not self.allow_add or models.authorize("web") != "human":
                raise PermissionError
            if key in self.saved:
                previous, tid = self.saved[key]
                if previous != fingerprint:
                    raise DuplicateKey
                return tid
            if load_config(self.repo) != self.config or project_dir(self.repo) != self.directory:
                raise PermissionError
            with Database(self.repo) as db:
                if db.config != self.config or db.directory != self.directory:
                    raise PermissionError
                tid = db.add(**fields)["task_id"]
                self.saved[key] = fingerprint, tid
                return tid


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass  # No request data in terminal logs.

    def _reply(self, status, data, mime="application/json", etag=None):
        if not isinstance(data, bytes):
            data = models.canonical_json(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; img-src blob:; connect-src 'self'; frame-ancestors 'none'; "
                         "form-action 'none'; base-uri 'none'")
        if etag:
            self.send_header("ETag", etag)
        if status != 304:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _authorized(self, secret):
        values = self.headers.get_all("Authorization", [])
        return (secret and len(values) == 1 and values[0].isascii()
                and secrets.compare_digest(values[0], "Bearer " + secret))

    def _handle(self):
        s = self.server
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if len(hosts) != 1 or not re.fullmatch(r"(localhost|127\.0\.0\.1):[0-9]{1,5}", hosts[0]):
            raise PermissionError
        if self.command == "GET" and self.path in _ASSETS:
            name, mime = _ASSETS[self.path]
            return self._reply(200, (Path(__file__).with_name("web_assets") / name).read_bytes(), mime)
        if (origins and origins != ["http://" + hosts[0]]
                or self.headers.get("Sec-Fetch-Site", "same-origin") not in {"none", "same-origin"}):
            raise PermissionError
        if self.command == "POST" and self.path == "/api/leaf":
            with s.lock:
                if not self._authorized(s.ticket) or time.monotonic() > s.ticket_expiry:
                    raise PermissionError
                s.ticket = None
            return self._reply(200, {"token": s.token})
        if not self._authorized(s.token):
            raise PermissionError
        if self.command == "GET" and self.path == "/api/board":
            data = models.canonical_json(s.snapshot()).encode()
            tag = '"' + hashlib.sha256(data).hexdigest() + '"'
            if self.headers.get("If-None-Match") == tag:
                return self._reply(304, b"", etag=tag)
            return self._reply(200, data, etag=tag)
        if self.command == "POST" and self.path == "/api/tasks":
            if not s.allow_add or not origins or models.authorize("web") != "human":
                raise PermissionError
            key = self.headers.get("Idempotency-Key", "")
            if not re.fullmatch("[0-9a-f]{32}", key):
                raise ValueError
            if (self.headers.get_all("Content-Type") != ["application/octet-stream"]
                    or self.headers.get_all("Transfer-Encoding")
                    or len(self.headers.get_all("Content-Length", [])) != 1):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= _META_LIMIT + attachments.MAX_BYTES:
                return self._reply(413, {"error": "附件总大小不能超过 64 MiB"})
            s.check_project()
            root = s.directory / "briefs"
            if root.is_symlink():
                raise PermissionError
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                fingerprint, fields = _submission(self.rfile, length, Path(tmp))
                tid = s.add(key, fingerprint, fields)
            return self._reply(201, {"id": tid})
        return self._reply(404, {"error": "接口不存在"})

    def do_GET(self):
        try:
            self._handle()
        except PermissionError:
            self._reply(403, {"error": "访问已失效，请重新启动看板"})
        except DuplicateKey:
            self._reply(409, {"error": "该提交编号已使用，请先核对任务队列"})
        except (ValueError, RecursionError):
            self._reply(400, {"error": "请检查标题、相对路径、界面范围和附件"})
        except (OSError, sqlite3.Error):
            self._reply(503, {"error": "状态库暂时不可用，请稍后重试"})

    do_POST = do_GET


def run(repo, *, allow_add=False, leaf=False):
    from .wrapper import trusted_path
    with WebBoard(repo, allow_add=allow_add) as server:
        mode = "可添加任务和附件" if allow_add else "只读"
        print(f"rex-flow · {board._text(server.repo.name)} · {mode} · 链接仅供本人使用\n{server.url}",
              flush=True)
        browser = shutil.which("leaf", path=trusted_path()) if leaf else None
        if browser:
            # Keep the reusable bearer out of process arguments and Leaf history.
            server.ticket = secrets.token_urlsafe(32)
            server.ticket_expiry = time.monotonic() + 30
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                subprocess.run([browser, "browser", server.origin + "/#leaf." + server.ticket], check=False)
            finally:
                server.shutdown()
                thread.join()
        else:
            if leaf:
                print("未找到 Leaf，请用浏览器打开上方链接。")
            print("按 Ctrl+C 停止服务。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
