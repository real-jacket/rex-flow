"""Transactional project state. Only the trusted process calls the mutation API."""

import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import attachments, gates, git_ops
from .config import load_config, project_dir, project_lock, state_root
from .models import (
    CandidateKey, TERMINAL_STATES, authorize, canonical_json, compute_candidate_key,
    digest, validate_transition,
)

# One database per Git common directory. All worktrees share the same task IDs.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY, main_repo TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
    title TEXT NOT NULL, brief TEXT NOT NULL, brief_digest TEXT NOT NULL,
    state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    owned_paths TEXT NOT NULL, shared_resources TEXT NOT NULL, depends_on TEXT NOT NULL,
    ui_scope TEXT NOT NULL, required_scopes TEXT NOT NULL,
    design_approval_id TEXT, task_ref TEXT, worktree TEXT,
    base_sha TEXT, head_sha TEXT, candidate_key TEXT,
    blocked_from_state TEXT, blocked_reason TEXT, cleanup_state TEXT,
    round INTEGER NOT NULL DEFAULT 0, verify_failures INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS one_verifier ON tasks(project_id) WHERE state='verifying';
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    role TEXT NOT NULL, round INTEGER NOT NULL, start_sha TEXT NOT NULL,
    brief_digest TEXT NOT NULL, candidate_key TEXT, token_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_attempt ON attempts(task_id) WHERE status='active';
CREATE UNIQUE INDEX IF NOT EXISTS active_verifier ON attempts(role)
    WHERE role='verifier' AND status='active';
CREATE TABLE IF NOT EXISTS launches (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts, spec TEXT NOT NULL,
    brief_sha256 TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reports (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts, payload_digest TEXT NOT NULL,
    payload TEXT NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    attempt_id TEXT PRIMARY KEY REFERENCES reports, candidate_key TEXT NOT NULL,
    decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verifications (
    attempt_id TEXT PRIMARY KEY REFERENCES reports, candidate_key TEXT NOT NULL,
    passed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS acceptances (
    candidate_key TEXT PRIMARY KEY, manifest TEXT NOT NULL, root TEXT NOT NULL,
    evidence_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    op_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    kind TEXT NOT NULL, binding TEXT NOT NULL, evidence_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS merge_ops (
    op_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    candidate_key TEXT NOT NULL, evidence_digest TEXT NOT NULL, target_ref TEXT NOT NULL, status TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_merge ON merge_ops(status) WHERE status='merging';
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL REFERENCES projects,
    task_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cursors (
    project_id TEXT NOT NULL REFERENCES projects, consumer TEXT NOT NULL,
    seq INTEGER NOT NULL, PRIMARY KEY(project_id, consumer)
);
"""

_FIELDS = ("owned_paths", "shared_resources", "depends_on", "required_scopes")
_ACTIVE = {"coder": "coding", "reviewer": "reviewing", "verifier": "verifying"}


def _events(conn, project_id, after_seq, timeout_sec):
    if (type(after_seq) is not int or not 0 <= after_seq < 2**63
            or not 0 <= timeout_sec < float("inf")):
        raise ValueError("事件序号和等待时间必须为非负有限值")
    deadline = time.monotonic() + timeout_sec
    while True:
        # Never hold a read transaction while sleeping. A commit between SELECT
        # and sleep is visible on the next iteration, including at the deadline.
        rows = conn.execute(
            "SELECT * FROM events WHERE project_id=? AND seq>? ORDER BY seq LIMIT 500",
            (project_id, after_seq),
        ).fetchall()
        remaining = deadline - time.monotonic()
        if rows or remaining <= 0:
            return [dict(r, payload=json.loads(r["payload"])) for r in rows]
        time.sleep(min(0.05, remaining))


def wait_events(project_id: str, after_seq: int, timeout_sec: float):
    """Read an existing project without requiring a checkout or a running daemon."""
    if not project_id or Path(project_id).name != project_id or project_id == "..":
        raise ValueError("非法项目 ID")
    path = state_root() / project_id / "state.db"
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        return _events(conn, project_id, after_seq, timeout_sec)
    finally:
        conn.close()


class Database:
    def __init__(self, repo, *, readonly=False):
        self.config = load_config(repo)
        self.project_id = self.config["project_id"]
        self.repo = Path(self.config["main_repo"])
        self.directory = project_dir(repo)
        path = self.directory / "state.db"
        self.conn = sqlite3.connect(path.as_uri() + "?mode=ro" if readonly else path,
                                    uri=readonly, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        try:
            if readonly:
                self.conn.execute("BEGIN")
                project = self.conn.execute("SELECT * FROM projects").fetchone()
                if not project or tuple(project) != (self.project_id, str(self.repo)):
                    raise ValueError("状态库与实际项目不匹配")
                return
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
            self.conn.executescript(_SCHEMA)
            project = self.conn.execute("SELECT * FROM projects").fetchone()
            if not project:
                with self.transaction():
                    project = self.conn.execute("SELECT * FROM projects").fetchone()
                    if not project:
                        self.conn.execute("INSERT INTO projects VALUES (?,?)",
                                          (self.project_id, str(self.repo)))
            if project and tuple(project) != (self.project_id, str(self.repo)):
                raise ValueError("状态库与实际项目不匹配")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def _event(self, task_id, kind, **data):
        self.conn.execute(
            "INSERT INTO events(project_id,task_id,kind,payload,created_at) VALUES(?,?,?,?,?)",
            (self.project_id, task_id, kind, canonical_json(data), time.time()),
        )

    def wait_events(self, after_seq=0, timeout_sec=0):
        return _events(self.conn, self.project_id, after_seq, timeout_sec)

    def cursor(self, consumer):
        row = self.conn.execute("SELECT seq FROM cursors WHERE project_id=? AND consumer=?",
                                (self.project_id, consumer)).fetchone()
        return row[0] if row else 0

    def acknowledge(self, consumer, seq):
        with self.transaction():
            if not consumer or not consumer.strip() or not self.conn.execute(
                "SELECT 1 FROM events WHERE seq=? AND project_id=?", (seq, self.project_id)
            ).fetchone():
                raise ValueError("只能确认本项目已存在的事件")
            self.conn.execute(
                "INSERT INTO cursors VALUES (?,?,?) ON CONFLICT(project_id,consumer) "
                "DO UPDATE SET seq=max(seq,excluded.seq)", (self.project_id, consumer, seq),
            )

    @staticmethod
    def _decode(row):
        task = dict(row, **{k: json.loads(row[k]) for k in _FIELDS})
        task["attachments"] = json.loads(task.get("attachments", "[]"))
        return task

    def task(self, task_id):
        row = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"任务不存在 {task_id}")
        return self._decode(row)

    def tasks(self):
        return [self._decode(row) for row in self.conn.execute("SELECT * FROM tasks ORDER BY rowid")]

    def _move(self, task, state, reason=None):
        old, tid = task["state"], task["task_id"]
        validate_transition(old, state)
        self.conn.execute(
            "UPDATE tasks SET state=?,version=version+1,blocked_from_state=?,blocked_reason=? "
            "WHERE task_id=?", (state, old if state in {"blocked", "stalled"} else None, reason, tid),
        )
        if old == "ready_to_merge":
            self._supersede_requests(tid)
        self._event(tid, "state", previous=old, state=state, reason=reason)
        if state in {"failed", "cancelled"}:
            all_tasks = self.tasks()
            graph = {t["task_id"]: t["depends_on"] for t in all_tasks}
            downstream = gates.cancelled_dependents(graph, tid)
            for child in all_tasks:
                if child["task_id"] in downstream and child["state"] == "queued":
                    self._move(child, "blocked", f"dependency_{state}:{tid}")
        return self.task(tid)

    def _definition(self, title, brief, owned_paths, shared_resources, depends_on, ui_scope, files=()):
        if not title.strip() or ui_scope not in {"none", "ios", "web", "v8", "design_spec"}:
            raise ValueError("任务标题或界面范围无效")
        paths = gates.normalize_paths(self.repo, owned_paths)
        # Explicit new files acquire their generator locks before a worker starts.
        # A directory alone does not declare additions or deletions: reserve their
        # resource explicitly, or the delivery check will block unexpected changes.
        resources = set(shared_resources) | gates.shared_resources_for(
            [("M" if (self.repo / p).exists() else "A", p) for p in paths], self.config)
        scopes = gates.ui_scopes(paths, self.config, repo=self.repo) | ({ui_scope} - {"none"})
        dependencies = sorted(set(depends_on))
        resources = sorted(resources)
        inputs = [title, brief, paths, resources, dependencies, ui_scope]
        if files:
            inputs.append(files)
        return dict(title=title, brief=brief, owned_paths=paths, shared_resources=resources,
                    depends_on=dependencies, ui_scope=ui_scope, required_scopes=sorted(scopes),
                    brief_digest=digest(inputs))

    def _write_definition(self, tid, tasks, definition, *, create=False):
        graph = {t["task_id"]: t["depends_on"] for t in tasks}
        graph[tid] = definition["depends_on"]
        gates.validate_dependencies(graph)
        values = {k: canonical_json(v) if k in _FIELDS else v for k, v in definition.items()}
        if create:
            self.conn.execute(
                "INSERT INTO tasks(task_id,project_id,title,brief,brief_digest,state,owned_paths,"
                "shared_resources,depends_on,ui_scope,required_scopes) VALUES(:tid,:project_id,"
                ":title,:brief,:brief_digest,'queued',:owned_paths,:shared_resources,:depends_on,"
                ":ui_scope,:required_scopes)", dict(values, tid=tid, project_id=self.project_id))
            self._event(tid, "created", title=definition["title"])
        else:
            task = next(t for t in tasks if t["task_id"] == tid)
            changed = sorted(k for k in definition if k not in {"brief_digest", "required_scopes"}
                             and definition[k] != task[k])
            self.conn.execute(
                "UPDATE tasks SET title=:title,brief=:brief,owned_paths=:owned_paths,"
                "shared_resources=:shared_resources,depends_on=:depends_on,ui_scope=:ui_scope,"
                "required_scopes=:required_scopes,version=version+1,"
                "design_approval_id=CASE WHEN brief_digest=:brief_digest THEN design_approval_id END,"
                "brief_digest=:brief_digest WHERE task_id=:tid", dict(values, tid=tid))
            self._event(tid, "updated", fields=changed)
        for upstream in tasks:
            if (upstream["task_id"] in graph[tid] and
                    upstream["state"] in {"cancelled", "failed", "blocked"}):
                reason = upstream["blocked_reason"] or ""
                if upstream["state"] != "blocked" or reason.startswith("dependency_"):
                    return self._move(self.task(tid), "blocked", "dependency_unavailable:" + upstream["task_id"])
        return self.task(tid)

    def add(self, title, *, brief="", owned_paths=(), shared_resources=(), depends_on=(),
            ui_scope="none", attachment_paths=()):
        role = authorize("add")
        if attachment_paths and role != "human":
            raise PermissionError("仅人工录入可从主机添加附件")
        with attachments.snapshots(self.directory, attachment_paths) as files:
            definition = self._definition(title, brief, owned_paths, shared_resources, depends_on,
                                          ui_scope, files)
            with self.transaction():
                tasks = self.tasks()
                tid = f"T-{len(tasks) + 1:03d}"
                task = self._write_definition(tid, tasks, definition, create=True)
                if files:
                    # Lazy, transactional migration. Existing read-only boards need no upgrade.
                    if not self.conn.execute(
                            "SELECT 1 FROM pragma_table_info('tasks') WHERE name='attachments'").fetchone():
                        self.conn.execute("ALTER TABLE tasks ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'")
                    self.conn.execute("UPDATE tasks SET attachments=? WHERE task_id=?",
                                      (canonical_json(files), tid))
                    task["attachments"] = files
                return task

    def update(self, task_id, *, title=None, brief=None, owned_paths=None, shared_resources=None,
               depends_on=None, ui_scope=None):
        authorize("update")
        fields = dict(title=title, brief=brief, owned_paths=owned_paths,
                      shared_resources=shared_resources, depends_on=depends_on, ui_scope=ui_scope)
        if all(value is None for value in fields.values()):
            raise ValueError("请至少指定一个要更新的字段")
        # Dispatch reads the brief before issuing a token. Serialize that entire interval.
        with project_lock(self.directory), self.transaction():
            task = self.task(task_id)
            if task["state"] != "queued" or self._active(task_id):
                raise ValueError("只能更新处于 queued 且无活动尝试的任务")
            definition = self._definition(files=task["attachments"], **{k: task[k] if v is None else v for k, v in fields.items()})
            return self._write_definition(task_id, self.tasks(), definition)

    def approve_design(self, task_id, proposal_version):
        authorize("approve-design")
        if not proposal_version.strip():
            raise ValueError("缺少具体的设计提案版本")
        with self.transaction():
            task = self.task(task_id)
            if task["state"] != "queued":
                raise ValueError("设计授权必须在派发之前登记")
            op = str(uuid.uuid4())
            self.conn.execute("INSERT INTO approvals VALUES (?,?,?,?,?)",
                              (op, task_id, "design", task["brief_digest"], proposal_version))
            self.conn.execute("UPDATE tasks SET design_approval_id=?,version=version+1 WHERE task_id=?",
                              (op, task_id))
            self._event(task_id, "design_approved", approval_id=op, proposal=proposal_version)
            return self.task(task_id)

    def _check_design(self, task, scopes):
        approval = self.conn.execute(
            "SELECT op_id FROM approvals WHERE op_id=? AND task_id=? AND kind='design' AND binding=?",
            (task["design_approval_id"], task["task_id"], task["brief_digest"]),
        ).fetchone()
        gates.require_design_approval(scopes, approval[0] if approval else None)

    def _reserve(self, task, worktree, task_ref):
        scopes = gates.ui_scopes(task["owned_paths"], self.config, repo=worktree)
        self._check_design(task, scopes.union(task["required_scopes"]))
        for other in self.tasks():
            if other["task_id"] in task["depends_on"] and other["state"] != "merged":
                raise ValueError("依赖任务尚未合入")
            if (other["task_id"] == task["task_id"] or other["state"] in TERMINAL_STATES
                    or other["state"] == "queued" or not other["worktree"]):
                continue
            if other["worktree"] == str(worktree) or other["task_ref"] == task_ref:
                raise ValueError(f"工作树或分支已被任务 {other['task_id']} 占用")
            if gates.reservations_conflict(task["owned_paths"], task["shared_resources"],
                                           other["owned_paths"], other["shared_resources"]):
                raise ValueError(f"路径或共享资源冲突 {other['task_id']}")

    def start_attempt(self, task_id, role, start_sha, *, worktree=None, task_ref=None):
        """Issue a single scoped token to the trusted launcher. No worker is started here."""
        if role not in _ACTIVE:
            raise ValueError("未知的任务角色")
        authorize({"coder": "dispatch", "reviewer": "review", "verifier": "verify-next"}[role])
        if role == "coder":
            if not worktree or not task_ref:
                raise ValueError("缺少任务树或分支")
            worktree = git_ops.linked_worktree(worktree, self.repo)
            task_ref = "refs/heads/" + task_ref.removeprefix("refs/heads/")
            if (task_ref == self.config["target_ref"]
                    or git_ops.git(worktree, "symbolic-ref", "HEAD") != task_ref
                    or git_ops.git(worktree, "rev-parse", "HEAD") != start_sha):
                raise ValueError("任务树、分支或起点不匹配")
        with self.transaction():
            task = self.task(task_id)
            if self._active(task_id):
                raise ValueError("已有正在执行的尝试")
            if task["state"] == "stalled":
                if _ACTIVE[role] != task["blocked_from_state"]:
                    raise ValueError("恢复尝试必须匹配中断的角色")
                if role != "coder":
                    task = self._move(task, "reviewing" if role == "reviewer" else "verify_queued")
            if role == "coder":
                self._reserve(task, worktree, task_ref)
                self._move(task, "coding")
                self.conn.execute(
                    "UPDATE tasks SET round=round+1,worktree=?,task_ref=?,base_sha=NULL,"
                    "head_sha=NULL,candidate_key=NULL WHERE task_id=?",
                    (str(worktree), task_ref, task_id),
                )
            else:
                if not task["candidate_key"] or task["head_sha"] != start_sha:
                    raise ValueError("尝试未绑定实际候选")
                if role == "verifier":
                    if self.verifier_busy():
                        raise ValueError("上一验证进程尚未确认退出")
                    if task["state"] != "verify_queued":
                        raise ValueError("任务未排队验证")
                    self._move(task, "verifying")
                elif task["state"] != "reviewing":
                    raise ValueError("任务不可审查")
            task = self.task(task_id)
            attempt_id, token = str(uuid.uuid4()), secrets.token_urlsafe(32)
            self.conn.execute(
                "INSERT INTO attempts(attempt_id,task_id,role,round,start_sha,brief_digest,"
                "candidate_key,token_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (attempt_id, task_id, role, task["round"], start_sha, task["brief_digest"],
                 task["candidate_key"], digest(token), time.time()),
            )
            self._event(task_id, "attempt_started", attempt_id=attempt_id, role=role)
            return {"attempt_id": attempt_id, "token": token}

    def verifier_busy(self):
        # Cancellation changes the task state first. The slot is held until the
        # process really stops, including while its task is cancelling.
        return bool(self.conn.execute(
            "SELECT 1 FROM attempts WHERE role='verifier' AND status='active'"
        ).fetchone())

    def _active(self, task_id):
        return self.conn.execute("SELECT * FROM attempts WHERE task_id=? AND status='active'",
                                 (task_id,)).fetchone()

    def validate_token(self, role, token):
        row = self.conn.execute(
            "SELECT task_id FROM attempts WHERE token_hash=? AND role=? AND status='active'",
            (digest(token), role),
        ).fetchone()
        if not row:
            raise PermissionError("令牌无效或已过期")
        return row["task_id"]

    def notify_coder_ready(self, task_id, *, token, summary=""):
        """Notify the Lead without sealing the active attempt."""
        authorize("coder-done")
        if token != os.environ["REX_FLOW_ATTEMPT_TOKEN"]:
            raise PermissionError("令牌与当前尝试不匹配")
        with self.transaction():
            if self.validate_token("coder", token) != task_id:
                raise PermissionError("令牌不属于当前任务")
            task = self.task(task_id)
            attempt = self._active(task_id)
            if (task["state"] != "coding" or not attempt or attempt["role"] != "coder"
                    or attempt["round"] != task["round"]):
                raise ValueError("仅 coding 状态下的本轮活动 Coder 可通知审核")
            tree = git_ops.linked_worktree(task["worktree"], self.repo)
            if git_ops.git(tree, "symbolic-ref", "HEAD") != task["task_ref"]:
                raise ValueError("工作树当前分支与任务分支不匹配")
            head_sha = git_ops.git(tree, "rev-parse", "HEAD")
            if git_ops.git(tree, "status", "--porcelain", "-uall", "--ignore-submodules=none"):
                raise ValueError("工作树存在未提交的改动，请先 git commit 再通知 Lead")
            if git_ops.git(tree, "rev-parse", "HEAD") != head_sha:
                raise ValueError("检查期间 HEAD 已变化，请重新通知")
            payload = dict(head_sha=head_sha, round=task["round"], summary=summary[:200])
            self._event(task_id, "coder_ready", **payload)
            return dict(task_id=task_id, kind="coder_ready", **payload)

    def stop_attempt(self, task_id, attempt_id, reason="missing_report", *, blocked=False):
        """Called only once the owner has confirmed that the process has stopped."""
        authorize("dispatch")
        with self.transaction():
            task = self.task(task_id)
            attempt = self._active(task_id)
            if not attempt or attempt["attempt_id"] != attempt_id:
                raise ValueError("尝试已失效")
            self.conn.execute("UPDATE attempts SET status='stopped' WHERE attempt_id=?", (attempt_id,))
            if task["state"] == "cancelling":
                return self._move(task, "cancelled")
            return self._move(task, "blocked" if blocked else "stalled", reason)

    def _check_report(self, task, role, attempt_id, token, payload_hash):
        attempt = self.conn.execute("SELECT * FROM attempts WHERE attempt_id=?",
                                    (attempt_id,)).fetchone()
        if (not attempt or attempt["task_id"] != task["task_id"] or attempt["role"] != role
                or not hmac.compare_digest(attempt["token_hash"], digest(token))):
            raise ValueError("回执身份、角色或令牌不匹配")
        if (task["state"] in TERMINAL_STATES | {"cancelling"} or task["round"] != attempt["round"]
                or task["brief_digest"] != attempt["brief_digest"]
                or (role != "coder" and task["candidate_key"] != attempt["candidate_key"])):
            raise ValueError("终态、取消中或过期尝试")
        prior = self.conn.execute("SELECT * FROM reports WHERE attempt_id=?", (attempt_id,)).fetchone()
        if prior:
            if prior["payload_digest"] != payload_hash:
                raise ValueError("重复回执摘要冲突")
            return attempt, json.loads(prior["result"])
        if attempt["status"] != "active" or task["state"] != _ACTIVE[role]:
            raise ValueError("已过期的回执")
        return attempt, None

    def _delivery(self, task, start_sha):
        wt = task["worktree"]
        head = git_ops.inspect_worktree_delivery(wt, task["task_ref"], start_sha, main=self.repo)
        entries = git_ops.changed_entries(wt, start_sha, head)
        gates.validate_scope(wt, entries, task["owned_paths"], task["shared_resources"], self.config)
        scopes = set(task["required_scopes"]) | gates.ui_scopes(
            [p for _, p in entries], self.config, repo=wt)
        self._check_design(task, scopes)
        return head, sorted(scopes)

    def _coder_delivery(self, task, start_sha):
        """Only a rewritten Coder history may use the current target as its diff base."""
        wt = task["worktree"]
        head = git_ops.git(wt, "rev-parse", "--verify", "HEAD")
        base = start_sha
        if head != start_sha and not git_ops.is_ancestor(wt, start_sha, head):
            base = git_ops.git(self.repo, "rev-parse", "--verify", self.config["target_ref"])
        # _delivery requires a strict descendant, a real diff and the full scope checks.
        checked, scopes = self._delivery(task, base)
        if checked != head or (base != start_sha and
                git_ops.git(self.repo, "rev-parse", "--verify", self.config["target_ref"]) != base):
            raise ValueError("交付检查期间任务分支或目标分支已变化")
        return head, scopes, base

    def _finish_report(self, task, role, attempt_id, payload, payload_hash, state, reason=None):
        task_id = task["task_id"]
        result = {"task_id": task_id, "attempt_id": attempt_id, "state": state}
        self.conn.execute("INSERT INTO reports VALUES (?,?,?,?)",
                          (attempt_id, payload_hash, canonical_json(payload), canonical_json(result)))
        if role == "reviewer":
            self.conn.execute("INSERT INTO reviews VALUES (?,?,?)",
                              (attempt_id, task["candidate_key"], payload["decision"]))
        elif role == "verifier":
            self.conn.execute("INSERT INTO verifications VALUES (?,?,?)",
                              (attempt_id, task["candidate_key"], payload["passed"]))
        self.conn.execute("UPDATE attempts SET status='reported' WHERE attempt_id=?", (attempt_id,))
        self._move(task, state, reason)
        self._event(task_id, "reported", attempt_id=attempt_id, role=role, digest=payload_hash)
        return result

    def record_report(self, task_id, role, attempt_id, token, payload):
        """Commit the report, its projected result, and state/event updates together."""
        try:
            # The token scopes a worker's reads. Only the trusted parent may seal a report.
            authorize("dispatch" if role == "coder" else "review")
            payload_hash = digest(payload)
            task = self.task(task_id)
            attempt, prior = self._check_report(task, role, attempt_id, token, payload_hash)
            if prior:
                return prior
            if not isinstance(payload, dict):
                raise ValueError("回执必须为 JSON 对象")
            if role == "coder":
                if payload.get("status") != "done":
                    raise ValueError("无效交付状态")
                head, scopes, _ = self._coder_delivery(task, attempt["start_sha"])
                if payload.get("head_sha", head) != head:
                    raise ValueError("交付 SHA 不匹配")
            elif payload.get("candidate_key") != task["candidate_key"]:
                raise ValueError("回执与候选不匹配")
            elif role == "reviewer" and payload.get("decision") not in ("approve", "changes"):
                raise ValueError("无效审查结论")
            elif role == "verifier" and type(payload.get("passed")) is not bool:
                raise ValueError("无效验证结论")
            with self.transaction():
                task = self.task(task_id)
                _, prior = self._check_report(task, role, attempt_id, token, payload_hash)
                if prior:
                    return prior
                reason = None
                if role == "coder":
                    self.conn.execute("UPDATE tasks SET head_sha=?,required_scopes=? WHERE task_id=?",
                                      (head, canonical_json(scopes), task_id))
                    state = "checking"
                elif role == "reviewer":
                    state = "verify_queued" if payload["decision"] == "approve" else "fixing"
                    if state == "fixing" and task["round"] >= self.config.get("max_review_rounds", 3):
                        state, reason = "blocked", "review_limit"
                elif payload["passed"]:
                    state = "awaiting_acceptance" if task["required_scopes"] else "ready_to_merge"
                else:
                    state = "fixing"
                    self.conn.execute("UPDATE tasks SET verify_failures=verify_failures+1 WHERE task_id=?",
                                      (task_id,))
                    if task["verify_failures"] >= self.config.get("max_verify_retries", 2):
                        state, reason = "blocked", "verify_limit"
                return self._finish_report(task, role, attempt_id, payload, payload_hash, state, reason)
        except (ValueError, PermissionError) as error:
            # A rejected operation rolls back; its audit record must survive independently.
            with self.transaction():
                self._event(task_id, "report_rejected", attempt_id=attempt_id, role=role, reason=str(error))
                if isinstance(error, gates.GateError):
                    current = self._active(task_id)
                    task = self.task(task_id)
                    if current and current["attempt_id"] == attempt_id and task["state"] == "coding":
                        self.conn.execute("UPDATE attempts SET status='rejected' WHERE attempt_id=?",
                                          (attempt_id,))
                        self._move(task, "blocked", "scope_violation")
            raise

    def seal_stalled_coding(self, task_id: str) -> dict:
        """Recover the stopped round without issuing a token or changing Git history."""
        role = authorize("seal")
        with project_lock(self.directory):
            task = self.task(task_id)
            if (task["state"] != "stalled" or task["blocked_from_state"] != "coding"
                    or self._active(task_id)):
                raise ValueError("只能补封存已停止且无活跃尝试的 Coder 交付")
            attempt = self.conn.execute(
                "SELECT * FROM attempts WHERE task_id=? AND role='coder' ORDER BY rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if (not attempt or attempt["status"] != "stopped" or attempt["round"] != task["round"]
                    or attempt["brief_digest"] != task["brief_digest"]):
                raise ValueError("没有匹配当前轮次与简报的已停止 Coder 尝试")
            if load_config(self.repo) != self.config:
                raise ValueError("可信配置已变化，请重新打开状态库")
            start = attempt["start_sha"]
            head, scopes, base = self._coder_delivery(task, start)
            if self.config.get("coder_check"):
                from . import wrapper
                wrapper.check_stalled_coder(self, task, base, head)
                if self._coder_delivery(task, start) != (head, scopes, base):
                    raise ValueError("快速检查期间交付已变化")
            with self.transaction():
                if self.task(task_id)["version"] != task["version"] or self._active(task_id):
                    raise ValueError("任务已变化或已有正在执行的尝试")
                aid = attempt["attempt_id"]
                payload = {"status": "done", "head_sha": head}
                self.conn.execute("UPDATE tasks SET head_sha=?,required_scopes=? WHERE task_id=?",
                                  (head, canonical_json(scopes), task_id))
                self._finish_report(task, "coder", aid, payload, digest(payload), "checking")
                self._event(task_id, "delivery_sealed", role=role, attempt_id=aid,
                            start_sha=start, base_sha=base, head_sha=head)
                return self.task(task_id)

    def _candidate(self, task, base, head):
        return compute_candidate_key(CandidateKey(
            self.project_id, task["task_id"], self.config["target_ref"], base, head,
            task["brief_digest"], self.config["gate_version"], self.config["merge_strategy"],
        ))

    def prepare(self, task_id):
        """Freeze B/H after a successful coder check. A conflict keeps the task tree intact."""
        authorize("prepare")
        with project_lock(self.directory):
            return self._prepare(task_id)

    def _check_prepare_source(self, task):
        wt = git_ops.linked_worktree(task["worktree"], self.repo)
        if (git_ops.git(wt, "rev-parse", "HEAD") != task["head_sha"]
                or git_ops.git(wt, "symbolic-ref", "HEAD") != task["task_ref"]):
            raise ValueError("交付后任务分支已改变")

    def _prepare(self, task_id):
        task = self.task(task_id)
        if task["state"] == "blocked" and task["blocked_from_state"] == "preparing":
            # Do not erase the previous diagnosis if this is no longer the delivered tree.
            if self._active(task_id):
                raise ValueError("已有正在执行的尝试")
            self._check_prepare_source(task)
        elif task["state"] not in {"checking", "verify_queued", "awaiting_acceptance", "ready_to_merge"}:
            raise ValueError("任务当前不可准备候选")
        with self.transaction():
            if self.task(task_id)["version"] != task["version"] or self._active(task_id):
                raise ValueError("任务已变化或已有正在执行的尝试")
            task = self._move(task, "preparing")
        try:
            wt = git_ops.linked_worktree(task["worktree"], self.repo)
            target = self.config["target_ref"]
            base = git_ops.git(self.repo, "rev-parse", "--verify", target)
            prepared = git_ops.prepare_candidate_ff(
                wt, target, base, expected_task_ref=task["task_ref"], expected_head_sha=task["head_sha"],
            )
            if prepared.get("cleanup_pending"):
                with self.transaction():
                    self._event(task_id, "rebase_cleanup_pending", reason=prepared["cleanup_pending"])
            if prepared["status"] == "conflict":
                location = f" 副本 {prepared['worktree']}" if "worktree" in prepared else ""
                raise ValueError("rebase_conflict " + canonical_json(prepared["conflicts"]) + location)
            head, scopes = self._delivery(task, base)
            if head != prepared["head_sha"]:
                raise ValueError("准备期间任务分支已改变")
            key = self._candidate(task, base, head)
        except ValueError as error:
            with self.transaction():
                if self.task(task_id)["version"] == task["version"]:
                    self._move(task, "blocked", str(error))
            raise
        with self.transaction():
            if self.task(task_id)["version"] != task["version"]:
                raise ValueError("候选准备已过期")
            self.conn.execute(
                "UPDATE tasks SET base_sha=?,head_sha=?,candidate_key=?,required_scopes=? WHERE task_id=?",
                (base, head, key, canonical_json(scopes), task_id),
            )
            return self._move(task, "reviewing")

    def reopen_for_fix(self, task_id: str, reason: str) -> dict:
        role = authorize("reopen")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("打回修复必须填写非空原因")
        reason = reason.strip()
        with project_lock(self.directory), self.transaction():
            task = self.task(task_id)
            if self._active(task_id):
                raise ValueError("已有正在执行的尝试，不能打回修复")
            if task["state"] not in {"blocked", "verify_queued", "awaiting_acceptance", "ready_to_merge"}:
                raise ValueError("当前任务状态不允许打回修复")
            if task["state"] == "blocked" and task["blocked_from_state"] == "merging":
                raise ValueError("合入现场未确认，请先执行 rex-flow reconcile 并人工核对")
            # Carry this round's diagnosis forward without changing the original brief.
            fix_note = "\n".join(filter(None, (task["blocked_reason"], reason)))
            updated = self._move(task, "fixing", fix_note)
            self._event(task_id, "task_reopened", role=role, previous=task["state"],
                        blocked_from_state=task["blocked_from_state"], reason=reason)
            return updated

    def cancel(self, task_id):
        authorize("cancel")
        with project_lock(self.directory), self.transaction():
            task = self.task(task_id)
            if task["state"] in {"cancelled", "cancelling"}:
                return task
            task = self._move(task, "cancelling")
            if self._active(task_id):
                return task
            return self._move(task, "cancelled")

    def fail(self, task_id, reason):
        authorize("cancel")
        with self.transaction():
            if self._active(task_id):
                raise ValueError("必须先确认任务进程已退出")
            return self._move(self.task(task_id), "failed", reason)

    def accept_ui(self, task_id, manifest_path):
        authorize("accept-ui")
        path = Path(manifest_path).resolve(strict=True)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        task = self.task(task_id)
        if task["state"] != "awaiting_acceptance":
            raise ValueError("任务当前不接受验收")
        key = task["candidate_key"]
        evidence = gates.validate_evidence(manifest, key, task["required_scopes"], path.parent)
        with self.transaction():
            if self.task(task_id)["version"] != task["version"]:
                raise ValueError("验收期间候选已变更")
            self.conn.execute("INSERT OR REPLACE INTO acceptances VALUES (?,?,?,?)",
                              (key, canonical_json(manifest), str(path.parent), evidence))
            self._event(task_id, "ui_accepted", candidate_key=key, evidence_digest=evidence)
            return self._move(task, "ready_to_merge")

    def _evidence(self, task):
        return self._evidence_snapshot(task, verify_files=True)[0]

    def _evidence_snapshot(self, task, *, verify_files=False):
        """UI reads stored digests only. The Git path always reopens the evidence."""
        if task["state"] != "ready_to_merge":
            raise ValueError("任务未满足合并条件")
        if verify_files and self.config != load_config(self.repo):
            raise ValueError("门禁配置已变更，请重新审查和验证")
        key = self._candidate(task, task["base_sha"], task["head_sha"])
        if task["candidate_key"] != key:
            raise ValueError("候选键已失效")
        self._check_design(task, task["required_scopes"])
        evidence = []
        reports = {}
        for table, success in (("reviews", "decision='approve'"), ("verifications", "passed=1")):
            row = self.conn.execute(
                f"SELECT payload_digest, payload FROM {table} v JOIN reports USING(attempt_id) "
                "JOIN attempts a USING(attempt_id) WHERE a.task_id=? AND a.round=? "
                f"AND v.candidate_key=? AND a.candidate_key=? AND {success} ORDER BY a.rowid DESC LIMIT 1",
                (task["task_id"], task["round"], key, key),
            ).fetchone()
            if not row:
                raise ValueError("缺少绑定本轮候选的审查或验证回执")
            evidence.append(row["payload_digest"])
            reports[table] = json.loads(row["payload"])
        if task["required_scopes"]:
            ui = self.conn.execute("SELECT * FROM acceptances WHERE candidate_key=?", (key,)).fetchone()
            if not ui:
                raise ValueError("缺少 UI 验收")
            if verify_files:
                result = gates.validate_evidence(json.loads(ui["manifest"]), key,
                                                 task["required_scopes"], Path(ui["root"]))
                if result != ui["evidence_digest"]:
                    raise ValueError("验收证据已变更")
            evidence.append(ui["evidence_digest"])
        return digest(evidence), reports

    def _supersede_requests(self, task_id):
        self.conn.execute(
            "UPDATE merge_ops SET status='superseded' WHERE task_id=? AND status IN ('requested','queued')",
            (task_id,),
        )

    def _operation(self, op_id):
        row = self.conn.execute("SELECT * FROM merge_ops WHERE op_id=?", (op_id,)).fetchone()
        return dict(row) if row else None

    def operation_status(self, op_id):
        authorize("request-merge")
        op_id = str(uuid.UUID(op_id))
        return self._operation(op_id) or {"op_id": op_id, "status": "unknown"}

    def latest_operation(self, task_id):
        authorize("request-merge")
        row = self.conn.execute(
            "SELECT * FROM merge_ops WHERE task_id=? "
            "ORDER BY status IN ('merged','merging','queued') DESC, rowid DESC LIMIT 1", (task_id,),
        ).fetchone()
        return dict(row) if row else None

    def _check_unused_approval(self, op_id):
        if self.conn.execute("SELECT 1 FROM approvals WHERE op_id=?", (op_id,)).fetchone():
            raise ValueError("操作 ID 已用于审批")

    def _check_not_queued(self, task_id):
        pending = self.conn.execute(
            "SELECT op_id FROM merge_ops WHERE task_id=? AND status='queued'", (task_id,),
        ).fetchone()
        if pending:
            raise ValueError(f"该任务已确认入队，请查询 status --op-id {pending[0]}")

    def preview_merge(self, task_id):
        """Allocate the client ID before prompting. No durable intent until confirmation."""
        authorize("request-merge")
        self._check_not_queued(task_id)
        task = self.task(task_id)
        evidence, reports = self._evidence_snapshot(task)
        review, verification = reports["reviews"], reports["verifications"]
        return dict(task_id=task_id, title=task["title"], version=task["version"],
                    op_id=str(uuid.uuid4()), candidate_key=task["candidate_key"],
                    target_ref=self.config["target_ref"], base_sha=task["base_sha"],
                    head_sha=task["head_sha"], evidence_digest=evidence,
                    risk=review.get("risk", "未评级"), findings=review.get("findings", [])[:3],
                    test_count=verification.get("test_count"), log_path=verification.get("log_path"),
                    required_scopes=task["required_scopes"])

    def enqueue_merge(self, task_id, op_id, confirm, version, evidence_digest):
        """Persist one human-confirmed intent. Do not hold a Git lock in the Action."""
        authorize("merge")
        op_id = str(uuid.UUID(op_id))
        with self.transaction():
            previous = self._operation(op_id)
            if previous:
                if (previous["task_id"] != task_id or previous["candidate_key"] != confirm
                        or previous["evidence_digest"] != evidence_digest or previous["status"] == "requested"):
                    raise ValueError("操作 ID 已使用或绑定其他候选")
                return dict(previous, enqueued=False)
            self._check_unused_approval(op_id)
            self._check_not_queued(task_id)
            task = self.task(task_id)
            if (task["version"] != version or task["candidate_key"] != confirm
                    or self._evidence_snapshot(task)[0] != evidence_digest):
                raise ValueError("任务版本、候选或验收证据已变化，请重新确认")
            self._supersede_requests(task_id)
            self.conn.execute("INSERT INTO merge_ops VALUES (?,?,?,?,?,?)",
                              (op_id, task_id, confirm, evidence_digest, self.config["target_ref"], "queued"))
            self.conn.execute("UPDATE tasks SET version=version+1 WHERE task_id=?", (task_id,))
            self._event(task_id, "merge_queued", op_id=op_id, candidate_key=confirm,
                        evidence_digest=evidence_digest, version=version)
            return dict(self._operation(op_id), enqueued=True)

    def run_queued_merge(self, op_id):
        authorize("merge")
        op = self.operation_status(op_id)
        if op["status"] != "queued":
            raise ValueError("只能执行已人工确认入队的合入操作")
        return self.merge(op["task_id"], op["op_id"], op["candidate_key"])

    def request_merge(self, task_id, op_id=None):
        """Present a candidate. This does not authorize, run or enqueue a Git mutation."""
        authorize("request-merge")
        op_id = str(uuid.uuid4()) if op_id is None else str(uuid.UUID(op_id))
        task = self.task(task_id)
        evidence = self._evidence(task)
        key = task["candidate_key"]
        with self.transaction():
            self._check_not_queued(task_id)
            if self.task(task_id)["version"] != task["version"]:
                raise ValueError("提请期间候选发生变化")
            previous = self._operation(op_id)
            if previous:
                if (previous["task_id"] != task_id or previous["candidate_key"] != key
                        or previous["evidence_digest"] != evidence or previous["status"] != "requested"):
                    raise ValueError("操作 ID 已使用或绑定其他候选")
            else:
                self._check_unused_approval(op_id)
                self.conn.execute("INSERT INTO merge_ops VALUES (?,?,?,?,?,?)",
                                  (op_id, task_id, key, evidence, self.config["target_ref"], "requested"))
                self._event(task_id, "merge_requested", op_id=op_id, candidate_key=key)
            return dict(self._operation(op_id), base_sha=task["base_sha"], head_sha=task["head_sha"],
                        required_scopes=task["required_scopes"], title=task["title"])

    def merge(self, task_id, op_id, confirm):
        authorize("merge")
        with project_lock(self.directory):
            op = self._operation(op_id)
            if not op or op["task_id"] != task_id or op["candidate_key"] != confirm:
                raise ValueError("操作 ID 或人工确认的候选键不匹配")
            if op["status"] in {"superseded", "aborted"}:
                raise ValueError("提请已失效，需要重新提请并人工确认")
            if op["status"] not in {"requested", "queued"}:
                return op
            task = self.task(task_id)
            args = self.repo, op["target_ref"], task["base_sha"], task["head_sha"], task["task_ref"]
            try:
                if (task["candidate_key"] != confirm or self._evidence(task) != op["evidence_digest"]
                        or self.config["target_ref"] != op["target_ref"]):
                    raise ValueError("提请的候选或证据已失效")
                git_ops.check_merge_preconditions(*args)
            except (ValueError, OSError) as error:
                # An observed drift must invalidate requests on every device, even
                # if the original ref or evidence file is subsequently restored.
                with self.transaction():
                    self._supersede_requests(task_id)
                    # Retire read-only previews held by other clients as well.
                    self.conn.execute("UPDATE tasks SET version=version+1 WHERE task_id=?", (task_id,))
                    self._event(task_id, "merge_rejected", op_id=op_id, reason=str(error))
                raise
            with self.transaction():
                if self.task(task_id)["version"] != task["version"] or self._operation(op_id) != op:
                    raise ValueError("合并前状态已变更")
                self.conn.execute("INSERT INTO approvals VALUES (?,?,?,?,?)",
                                  (op_id, task_id, "merge", confirm, op["evidence_digest"]))
                self.conn.execute("UPDATE merge_ops SET status='merging' WHERE op_id=?", (op_id,))
                self._move(task, "merging")
                self._event(task_id, "merge_started", op_id=op_id, candidate_key=confirm)
            try:
                git_ops.merge_ff_only_fixed_sha(*args)
            except git_ops.GitError:
                self._recover(op)
                raise
            return self._finish(op, "merged")

    def _finish(self, op, outcome):
        with self.transaction():
            task = self.task(op["task_id"])
            if task["state"] != "merging" or task["candidate_key"] != op["candidate_key"]:
                raise ValueError("待核对操作与当前候选不符")
            state = {"merged": "merged", "aborted": "ready_to_merge"}.get(outcome, "blocked")
            self._move(task, state, outcome if state == "blocked" else None)
            if state == "merged":
                # Record integration before any independent, retryable cleanup.
                self.conn.execute("UPDATE tasks SET cleanup_state='cleanup_pending' WHERE task_id=?",
                                  (task["task_id"],))
            self.conn.execute("UPDATE merge_ops SET status=? WHERE op_id=?", (outcome, op["op_id"]))
            self._event(task["task_id"], "merge_result", op_id=op["op_id"], outcome=outcome)
            return self._operation(op["op_id"])

    def _recover(self, op):
        task = self.task(op["task_id"])
        outcome = git_ops.merge_recovery_state(self.repo, op["target_ref"], task["base_sha"],
                                               task["head_sha"])
        return self._finish(op, outcome)

    def _adopt_external_merge(self, task):
        tid = task["task_id"]
        if (task["state"] in TERMINAL_STATES or not task["task_ref"] or task["round"] <= 0
                or self._active(tid)):
            return None
        first = self.conn.execute(
            "SELECT start_sha FROM attempts WHERE task_id=? AND role='coder' ORDER BY rowid LIMIT 1",
            (tid,),
        ).fetchone()
        if not first:
            return None
        try:
            snapshot = git_ops.external_merge_snapshot(
                self.repo, task["task_ref"], self.config["target_ref"], first["start_sha"], task["worktree"])
        except (git_ops.GitError, OSError):
            # A missing branch or unsafe checkout must not block independent tasks.
            return None
        if not snapshot:
            return None
        head, target = snapshot
        with self.transaction():
            if (self.task(tid)["version"] != task["version"] or self._active(tid)
                    or self.conn.execute("SELECT 1 FROM merge_ops WHERE task_id=? AND status='merging'",
                                         (tid,)).fetchone()):
                return None
            # This records a Git fact, without granting an ordinary transition to merged.
            self.conn.execute(
                "UPDATE tasks SET state='merged',head_sha=?,base_sha=?,blocked_from_state=NULL,"
                "blocked_reason=NULL,cleanup_state='cleanup_pending',version=version+1 WHERE task_id=?",
                (head, target, tid),
            )
            self._supersede_requests(tid)
            audit = dict(previous_state=task["state"], adopted_head_sha=head, target_sha=target)
            self._event(tid, "external_merge_adopted", **audit)
            return dict(task_id=tid, status="merged", **audit)

    def reconcile(self, *, adopt_merged: bool = False):
        """Classify interrupted Git operations. Never replay a merge or remove a tree."""
        authorize("reconcile")
        with project_lock(self.directory):
            ops = self.conn.execute("SELECT * FROM merge_ops WHERE status='merging'").fetchall()
            results = [self._recover(op) for op in ops]
            if adopt_merged:
                if self.config != load_config(self.repo):
                    raise ValueError("项目配置已变化，请重新打开状态库")
                for task in self.tasks():
                    adopted = self._adopt_external_merge(task)
                    if adopted:
                        results.append(adopted)
            return results

