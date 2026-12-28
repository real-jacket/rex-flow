"""Single-project dispatch, serial verification and non-destructive maintenance."""

from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

from . import agents, attachments, config, git_ops, isolation, rex_bridge, wrapper
from .models import authorize, canonical_json, digest


def _current(db):
    if db.config != config.load_config(db.repo):
        raise ValueError("项目配置已变化，请重新打开状态库")
    return git_ops.git(db.repo, "rev-parse", "--verify", db.config["target_ref"])


def dispatch_coder(db, task_id, *, session_id=None, coder_spec=None, launch_mode="tab",
                   note=None, rex=None, runner=None):
    role = authorize("dispatch")
    if launch_mode not in ("tab", "local") or (launch_mode == "tab" and not session_id):
        raise ValueError("请选择本地启动或指定 Rex 目标会话")
    spec = agents.as_spec(coder_spec or db.config.get("coder_spec", {"cli": "agy"}))
    agents.family_of(spec)
    if role != "human" and (spec.allow_unsafe_skip or spec.family):
        raise PermissionError("Lead 不得跳过授权或覆盖模型家族")
    with config.project_lock(db.directory):
        base = _current(db)
        task = db.task(task_id)
        if task["state"] not in {"queued", "fixing", "stalled"} or (
                task["state"] == "stalled" and task["blocked_from_state"] != "coding"):
            raise ValueError("当前状态不可派发 Coder")
        active = db.conn.execute(
            "SELECT count(*) FROM attempts WHERE role='coder' AND status='active'"
        ).fetchone()[0]
        if active >= db.config.get("max_parallel_coders", 1):
            raise ValueError("并行 Coder 数量已达上限")
        tree = db.directory / "worktrees" / task_id
        ref = f"refs/heads/flow/{task_id}"
        # Refuse a missing approval, dependency or conflicting reservation before
        # creating anything in Git. start_attempt checks again under BEGIN IMMEDIATE.
        attachments.verify(db.directory, task)
        db._reserve(task, db.repo, ref)
        if task["state"] == "queued":
            git_ops.create_worktree(db.repo, tree, ref, base)
            start = base
        else:
            if task["worktree"] != str(tree) or task["task_ref"] != ref:
                raise ValueError("任务树登记不一致")
            start = git_ops.git(tree, "rev-parse", "HEAD")
            if git_ops.git(tree, "status", "--porcelain", "-uall"):
                raise ValueError("任务树有未提交内容，已保留现场，请人工核对")
        # Starting a new attempt clears blocked_reason. Use the pre-dispatch snapshot.
        fix_note = "\n".join(filter(None, (task["blocked_reason"], (note or "").strip())))
        attempt = db.start_attempt(task_id, "coder", start, worktree=tree, task_ref=ref)
        aid = attempt["attempt_id"]
        try:
            context = {"start_sha": start, "target_ref": db.config["target_ref"]}
            if fix_note:
                context["fix_note"] = fix_note
            if task["round"]:
                previous = db.conn.execute(
                    "SELECT payload FROM reports JOIN attempts USING(attempt_id) "
                    "WHERE task_id=? AND round=? AND role IN ('reviewer','verifier') "
                    "ORDER BY attempts.rowid DESC LIMIT 1", (task_id, task["round"]),
                ).fetchone()
                if previous:
                    context["previous_report"] = json.loads(previous[0])
            _, checksum = wrapper.write_immutable_brief(db.directory, task, task["round"] + 1, context)
            with db.transaction():
                db.conn.execute("INSERT INTO launches(attempt_id,spec,brief_sha256) VALUES (?,?,?)",
                                (aid, canonical_json(asdict(spec)), checksum))
                db._event(task_id, "dispatch", attempt_id=aid, mode=launch_mode, session_id=session_id,
                          family=agents.family_of(spec), brief_sha256=checksum)
        except Exception:
            db.stop_attempt(task_id, aid, "brief_setup_failed")
            raise
    if launch_mode == "local":
        return run_ticket(db, task_id, aid, runner=runner)
    # No raw credentials, user-supplied task text or executable paths in a ticket.
    entry = Path(__file__).resolve().parents[2] / "bin" / "rex-flow"
    argv = [sys.executable, "-I", "-B", str(entry), "--repo", str(db.repo),
            "_run-coder", task_id, "--attempt-id", aid, "--state-dir", str(db.directory.parent)]
    try:
        window = (rex or rex_bridge).new_window(session_id, f"↪ {task_id} {task['title']}",
                                               tree, argv, focus=False)
    except Exception:
        # A timeout can mean that the child is already running. Never revoke a
        # claimed attempt or issue another launch without reconciling it.
        with db.transaction():
            db._event(task_id, "launch_uncertain", attempt_id=aid)
            if db.conn.execute("UPDATE launches SET claimed=1 WHERE attempt_id=? AND claimed=0",
                               (aid,)).rowcount:
                db.conn.execute("UPDATE attempts SET status='stopped' WHERE attempt_id=?", (aid,))
                task = db.task(task_id)
                if task["state"] == "cancelling":
                    db._move(task, "cancelled")
                else:
                    db._move(task, "stalled", "launch_failed")
        raise
    with db.transaction():
        db._event(task_id, "window_created", attempt_id=aid, session_id=session_id,
                  window_id=window.get("window_id"), block_ids=window.get("block_ids", []))
    return {"task_id": task_id, "attempt_id": aid, "window": window, "state": db.task(task_id)["state"]}


def run_ticket(db, task_id, attempt_id, *, runner=None):
    """Claim exactly once. Generate the child token only in the trusted wrapper."""
    authorize("_run-coder")
    with db.transaction():
        task = db.task(task_id)
        launch = db.conn.execute("SELECT * FROM launches WHERE attempt_id=?", (attempt_id,)).fetchone()
        active = db._active(task_id)
        if (not launch or launch["claimed"] or not active or active["role"] != "coder"
                or active["attempt_id"] != attempt_id):
            raise ValueError("启动请求已失效或已领取")
        token = secrets.token_urlsafe(32)
        db.conn.execute("UPDATE launches SET claimed=1 WHERE attempt_id=?", (attempt_id,))
        db.conn.execute("UPDATE attempts SET token_hash=? WHERE attempt_id=?", (digest(token), attempt_id))
    try:
        brief = db.directory / "briefs" / f"{task_id}-v{task['round']}.md"
        if brief.is_symlink() or hashlib.sha256(brief.read_bytes()).hexdigest() != launch["brief_sha256"]:
            raise ValueError("不可变简报已变更")
        attachments.verify(db.directory, task)
        command = agents.build_coder_command(json.loads(launch["spec"]), task["worktree"], brief)
    except Exception:
        db.stop_attempt(task_id, attempt_id, "invalid_launch")
        raise
    return wrapper.run_coder_attempt(db, task_id, {"attempt_id": attempt_id, "token": token},
                                     command, runner=runner, coder_check=db.config.get("coder_check"))


def review_task(db, task_id, spec=None, *, runner=None):
    authorize("review")
    task = db.task(task_id)
    coder = wrapper.coder_spec(db, task)
    default = {"cli": "codex" if coder.cli == "agy" else "agy"}
    spec = spec or db.config.get("reviewer_spec", default)
    agents.assert_cross_family(coder, spec)
    attempt = db.start_attempt(task_id, "reviewer", task["head_sha"])
    return wrapper.run_reviewer_attempt(db, task_id, attempt, spec, runner=runner)


def process_verify_queue(db, *, runner=None, simulator_lease=None, limit=None):
    """FIFO is by entry into verify_queued, independent of task creation order."""
    authorize("verify-next")
    queue = db.conn.execute(
        "SELECT t.task_id FROM tasks t JOIN events e ON e.task_id=t.task_id "
        "WHERE t.state='verify_queued' AND e.kind='state' "
        "AND json_extract(e.payload,'$.state')='verify_queued' "
        "GROUP BY t.task_id ORDER BY max(e.seq)"
    ).fetchall()
    results = []
    executed = 0
    for (tid,) in queue:
        if limit is not None and executed >= limit:
            break
        with config.project_lock(db.directory):
            if db.verifier_busy():
                break
            task = db.task(tid)
            if task["state"] != "verify_queued":
                continue
            # Preparation happens before the verifier is claimed. A rebased
            # candidate always returns to review, even if the rebase was clean.
            base = _current(db)
            try:
                head = git_ops.git(db.repo, "rev-parse", "--verify", task["task_ref"])
            except git_ops.GitError:
                head = None  # Let preparation block this task, then advance the queue.
            if (base != task["base_sha"] or head != task["head_sha"]
                    or db._candidate(task, task["base_sha"], task["head_sha"]) != task["candidate_key"]):
                try:
                    results.append(db._prepare(tid))
                except ValueError:
                    if db.task(tid)["state"] != "blocked":
                        raise
                    results.append(db.task(tid))
                continue
            attempt = db.start_attempt(tid, "verifier", task["head_sha"])
        executed += 1
        lease = simulator_lease
        if isinstance(lease, dict) and "attempt_id" not in lease:
            lease = dict(lease, attempt_id=attempt["attempt_id"])
        try:
            results.append(wrapper.run_verifier_attempt(db, tid, attempt, runner=runner,
                                                        simulator_lease=lease))
        except ValueError:
            latest = db.task(tid)
            if latest["state"] not in {"blocked", "stalled", "cancelled"}:
                raise
            results.append(latest)
    return results


def cleanup_task(db, task_id, allowed_generated_paths=(), *, force_ignored: bool = False):
    authorize("cleanup")
    with config.project_lock(db.directory):
        task = db.task(task_id)
        if task["state"] not in {"merged", "cancelled"} or db._active(task_id):
            raise ValueError("只允许清理已合并或已确认停止的取消任务")
        if task["cleanup_state"] == "cleaned":
            return task
        result = {"status": "cleaned"}
        if task["worktree"]:
            expected = task["head_sha"]
            if force_ignored and not expected and task["state"] == "cancelled":
                # A cancelled Coder may never have sealed a delivery.
                attempt = db.conn.execute(
                    "SELECT start_sha FROM attempts WHERE task_id=? AND role='coder' AND round=?",
                    (task_id, task["round"]),
                ).fetchone()
                expected = attempt["start_sha"] if attempt else None
            if force_ignored and (not expected or not task["task_ref"]):
                raise ValueError("缺少已登记的任务分支或提交，拒绝强制清理")
            result = git_ops.safe_cleanup_worktree(
                db.repo, task["worktree"], allowed_generated_paths, expected_head_sha=expected,
                expected_task_ref=task["task_ref"], force_ignored=force_ignored,
            )
        with db.transaction():
            db.conn.execute("UPDATE tasks SET cleanup_state=?,version=version+1 WHERE task_id=?",
                            (result["status"], task_id))
            db._event(task_id, "cleanup", **result)
        return dict(db.task(task_id), cleanup_reason=result.get("reason"))


def doctor(repo, *, rex=None, simctl_runner=None):
    """Read-only inventory. A missing tool never masks another failed check."""
    authorize("doctor")
    checks = []
    search_path = wrapper.trusted_path()
    for name in ("git", "rex", "agy", "codex"):
        path = None
        try:
            if name == "rex":
                path = getattr(rex, "rex_bin", None) if rex else rex_bridge.find_rex_bin()
                if not isinstance(path, str):
                    path = "injected"
                version = (rex or rex_bridge).version()
            else:
                path = shutil.which(name, path=search_path)
                if not path or not os.path.isabs(path):
                    raise ValueError(f"找不到可信的 {name} 路径")
                result = subprocess.run([path, "--version"], capture_output=True, text=True,
                                        env=dict(os.environ, PATH=search_path),
                                        stdin=subprocess.DEVNULL, timeout=10, check=True)
                version = (result.stdout or result.stderr).strip()
            if not version:
                raise ValueError("无版本信息")
            checks.append(dict(name=name, path=path, version=version, ok=True, reason=""))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            checks.append(dict(name=name, path=path, ok=False, reason=str(exc)))
    try:
        policy = config.load_config(repo)
        directory = config.project_dir(repo)
        if any(not os.access(p, os.W_OK | os.R_OK | os.X_OK) or p.stat().st_mode & 0o077
               for p in (directory, directory.parent)):
            raise ValueError("状态目录必须归本用户私有且可读写")
        checks.append(dict(name="state", ok=True, reason="", path=str(directory)))
    except (ValueError, OSError) as exc:
        checks.append(dict(name="state", ok=False, reason=str(exc)))
        return checks
    checks.extend(isolation.checks(repo, policy, simctl_runner=simctl_runner))
    return checks


def apply_preset(repo, preset_path):
    """Authorize external policy inputs, never repository-supplied overrides."""
    authorize("apply-preset")
    directory = config.project_dir(repo)
    path = Path(preset_path).resolve(strict=True)
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("请提供独立的可信预设文件")
    roots = [git_ops.normalize_common_dir(repo)]
    for entry in git_ops.git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
        if entry.startswith("worktree "):
            roots.append(Path(entry[9:]).resolve())
    if any(path.is_relative_to(root) for root in roots):
        raise ValueError("禁止采用目标仓库或任务树内的配置")
    preset = json.loads(path.read_text(encoding="utf-8"))
    allowed = {"max_parallel_coders", "max_review_rounds", "max_verify_retries", "shared_resources",
               "resource_triggers", "ui_watch_paths", "design_spec_paths", "required_paths",
               "managed_project_paths", "verify_cmd", "ios_isolation", "coder_check",
               "coder_spec", "reviewer_spec"}
    if not isinstance(preset, dict) or preset.keys() - allowed:
        raise ValueError("预设含有未授权的项目身份或配置字段")
    with config.project_lock(directory):
        original = config.load_config(repo)
        updated = {**original, **preset}
        if "ios_isolation" in preset:
            if not isinstance(preset["ios_isolation"], dict):
                raise ValueError("隔离策略必须是对象")
            ios = {**original.get("ios_isolation", {}), **preset["ios_isolation"]}
            isolation._bundle(ios)
            updated["ios_isolation"] = ios
        config._validate(Path(original["main_repo"]), directory, updated)
        config._replace(directory / "config.json", updated)
        return config.load_config(repo)
