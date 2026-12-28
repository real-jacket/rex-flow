"""Git primitives for the trusted caller. All mutation targets are explicit."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Iterable


class GitError(ValueError):
    """A Git operation failed or a safety precondition was not satisfied."""


def _run(repo, *args: str, allowed=(0,), stdin: bytes | None = None) -> subprocess.CompletedProcess:
    # Do not inherit another worktree's GIT_DIR, index, config or replace refs.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
    env.update(
        LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1", GIT_EDITOR="false", GIT_SEQUENCE_EDITOR="false",
    )
    cmd = [
        "git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
        "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false",
        "-c", "rebase.updateRefs=false", "-c", "gc.auto=0", *args,
    ]
    try:
        result = subprocess.run(
            cmd, cwd=repo, env=env, stdin=subprocess.DEVNULL if stdin is None else None,
            input=stdin, capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise GitError(f"无法执行 Git 操作，需先核对现场。{exc}") from exc
    if result.returncode not in allowed:
        reason = os.fsdecode(result.stderr or result.stdout).strip()
        raise GitError(reason or f"git {args[0]} 失败，退出码 {result.returncode}")
    return result


def git(repo, *args: str) -> str:
    """Run a trusted argv, preserving NUL records and non-UTF-8 filenames."""
    return os.fsdecode(_run(repo, *args).stdout).removesuffix("\n")


def normalize_common_dir(repo) -> Path:
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def _worktrees(repo) -> list[Path]:
    records = git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0")
    return [Path(row.partition("\0")[0].removeprefix("worktree ")).resolve()
            for row in records if row.startswith("worktree ")]


def main_worktree(repo) -> Path:
    trees = _worktrees(repo)
    if not trees or git(trees[0], "rev-parse", "--is-inside-work-tree") != "true":
        raise GitError("没有可操作的主工作树")
    return trees[0]


def _primary(repo) -> Path:
    path = Path(repo).resolve()
    if path != main_worktree(path):
        raise GitError("操作路径不是已登记的主工作树根目录")
    return path


def linked_worktree(worktree, main=None) -> Path:
    raw = Path(worktree)
    if raw.is_symlink():
        raise GitError("拒绝通过符号链接操作任务工作树")
    path = raw.resolve()
    trees = _worktrees(main if main is not None else path)
    if (path not in trees[1:] or (path / ".git").is_symlink() or not (path / ".git").is_file()
            or normalize_common_dir(path) != normalize_common_dir(trees[0])
            or Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path):
        raise GitError("拒绝操作主工作树或未登记的任务工作树")
    return path


def _branch(repo, name: str) -> str:
    short = name.removeprefix("refs/heads/")
    if not short or short.startswith(("-", "refs/")) or short == "HEAD":
        raise GitError("只允许本地分支")
    ref = f"refs/heads/{short}"
    git(repo, "check-ref-format", ref)
    return ref


def _sha(value: str) -> str:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise GitError("必须使用完整的提交 SHA")
    return value


def _resolve(repo, ref: str) -> str:
    return _sha(git(repo, "rev-parse", "--verify", "--end-of-options", ref))


def is_ancestor(repo, base: str, head: str) -> bool:
    result = _run(repo, "merge-base", "--is-ancestor", _sha(base), _sha(head), allowed=(0, 1))
    return result.returncode == 0


def _require_branch(repo, ref: str) -> None:
    if git(repo, "symbolic-ref", "-q", "HEAD") != ref:
        raise GitError(f"当前检出的分支不是 {ref}")


def _check_clean(repo, *, include_ignored=False) -> list[str]:
    git_dir = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD",
                   "REVERT_HEAD", "sequencer", "index.lock", "BISECT_LOG"):
        if (git_dir / marker).exists():
            raise GitError(f"Git 操作尚未结束，发现 {marker}")
    # A sparse checkout or assume-unchanged entry can hide local edits from status.
    entries = git(repo, "ls-files", "-v", "-z").split("\0")
    if any(entry and (entry[0] == "S" or entry[0].islower()) for entry in entries):
        raise GitError("索引存在跳过检查的文件，无法证明工作树干净")
    opts = ["--ignored"] if include_ignored else []
    result = _run(repo, "status", "--porcelain=v1", "-z", "-uall", "--no-renames",
                  "--ignore-submodules=none", *opts)
    if result.stderr:
        raise GitError(f"无法完整检查工作树。{os.fsdecode(result.stderr).strip()}")
    ignored = []
    for row in os.fsdecode(result.stdout).split("\0"):
        if row.startswith("!! "):
            ignored.append(row[3:])
        elif row:
            raise GitError(f"工作树存在未提交、暂存或未跟踪文件。{row!r}")
    return ignored


def _cleanup_identity(main: Path, path: Path, ref: str) -> tuple[Path, bytes]:
    """Bind removal to the original Git registration, directory and branch."""
    admin = Path(git(path, "rev-parse", "--absolute-git-dir")).resolve()
    if admin.parent != normalize_common_dir(main) / "worktrees":
        raise GitError("工作树管理目录不属于当前仓库")
    info = path.stat()
    fields = (admin, path, ref, str(info.st_dev), str(info.st_ino))
    return admin / "rex-flow-owner", b"\0".join(map(os.fsencode, fields))


def create_worktree(main_repo, worktree_path, task_ref: str, start_sha: str) -> Path:
    main = _primary(main_repo)
    destination = Path(worktree_path)
    if destination.exists() or destination.is_symlink():
        raise GitError("任务工作树路径已存在")
    path = destination.resolve()
    if path.is_relative_to(main) or path.is_relative_to(normalize_common_dir(main)):
        raise GitError("任务工作树必须位于主仓库外")
    ref = _branch(main, task_ref)
    git(main, "worktree", "add", "--no-track", "-b", ref.removeprefix("refs/heads/"),
        "--", str(path), _sha(start_sha))
    linked_worktree(path, main)
    _require_branch(path, ref)
    if _resolve(path, "HEAD") != start_sha:
        raise GitError("任务工作树起始提交不匹配")
    owner, identity = _cleanup_identity(main, path, ref)
    try:
        with owner.open("xb") as stream:
            stream.write(identity)
    except OSError as exc:
        raise GitError("无法独占记录任务工作树身份，已保留工作树") from exc
    return path


def changed_entries(repo, base_sha: str, head_sha: str) -> list[tuple[str, str]]:
    """A rename contributes two R records, so both ends must be in scope."""
    raw = git(repo, "diff", "--name-status", "-z", "-M", "--no-ext-diff",
              "--no-textconv", "--ignore-submodules=none", _sha(base_sha), _sha(head_sha), "--")
    fields = iter(raw.split("\0"))
    entries = []
    for status in fields:
        if status:
            kind = status[0]
            entries.append((kind, next(fields)))
            if kind in ("R", "C"):
                entries.append((kind, next(fields)))
    return entries


def changed_paths_with_renames(repo, base_sha: str, head_sha: str) -> set[str]:
    return {path for _, path in changed_entries(repo, base_sha, head_sha)}


def _require_delta(repo, base: str, head: str) -> None:
    if base == head or not is_ancestor(repo, base, head):
        raise GitError("没有基于指定起点的新提交")
    if not changed_entries(repo, base, head):
        raise GitError("提交没有有效差异")


def inspect_worktree_delivery(worktree, task_ref: str, start_sha: str, *, main=None) -> str:
    path = linked_worktree(worktree, main)
    _require_branch(path, _branch(path, task_ref))
    _check_clean(path)
    head = _resolve(path, "HEAD")
    _require_delta(path, start_sha, head)
    return head


def _rebase(path: Path, base: str) -> dict | None:
    # Global Git config stays disabled. Fill only missing identity fields from
    # the delivered HEAD, scoped to this rebase (including a detached copy).
    name, email = git(path, "show", "-s", "--no-show-signature",
                      "--format=%cn%x00%ce", "HEAD", "--").split("\0")
    identity = []
    for key, value in (("user.name", name), ("user.email", email)):
        if not _run(path, "config", "--get", key, allowed=(0, 1)).stdout.strip():
            if not value.strip():
                raise GitError(f"仓库和任务 HEAD 均缺少变基所需的 {key}")
            identity.extend(("-c", f"{key}={value}"))
    try:
        git(path, *identity, "rebase", "--no-autostash", "--no-update-refs", base)
    except GitError as exc:
        conflicts = git(path, "diff", "-z", "--name-only", "--diff-filter=U", "--")
        if not conflicts:
            raise
        return {"status": "conflict", "conflicts": conflicts.split("\0")[:-1],
                "message": str(exc)}
    return None


def _install_rebase(path: Path, copy: Path, task: str, head: str, target: str,
                    base: str, new: str) -> None:
    ignored = _check_clean(path, include_ignored=True)
    if ignored:
        # A change to .gitignore can turn retained caches into untracked files.
        # Block before moving H, while the original delivery can still be retried.
        records = _run(copy, "check-ignore", "--no-index", "-z", "--stdin", allowed=(0, 1),
                       stdin=os.fsencode("\0".join(ignored) + "\0"))
        exposed = set(ignored).difference(os.fsdecode(records.stdout).split("\0"))
        if exposed:
            raise GitError(f"变基后本地文件将不再被忽略，请先移出工作树。{min(exposed)!r}")
    _require_branch(path, task)
    if _resolve(path, "HEAD") != head or _resolve(path, target) != base:
        raise GitError("变基期间任务分支或基准已变化")

    # checkout rejects ignored file collisions before touching the index. Avoid
    # checkout -B: it could overwrite a concurrent update to the task branch.
    git(path, "checkout", "--no-overwrite-ignore", "--detach", new)
    try:
        _run(path, "update-ref", "--stdin", stdin=os.fsencode(
            f"verify {target} {base}\n"
            f"update {task} {new} {head}\n"
            f"symref-update HEAD {task} oid {new}\n"
        ))
    except GitError as exc:
        # Restore only our own pristine detached checkout. Never rewind a branch.
        if (not git(path, "branch", "--show-current") and _resolve(path, "HEAD") == new
                and _resolve(path, task) == head):
            _check_clean(path)
            git(path, "checkout", "--no-overwrite-ignore", "--no-guess",
                task.removeprefix("refs/heads/"))
        raise GitError(f"变基后无法安全更新引用，请核对任务树 {path} 的 HEAD 和分支。{exc}") from exc


def _rebase_in_copy(path: Path, task: str, head: str, target: str, base: str) -> dict:
    # Resolve the same trusted project directory as the CLI, even for direct callers.
    from .config import project_dir

    runs = project_dir(path) / "runs"
    main = main_worktree(path)
    source = _cleanup_identity(main, path, task)
    copy = Path(tempfile.mkdtemp(prefix="rebase-", dir=runs))
    git(path, "worktree", "add", "--detach", "--", str(copy), head)
    linked_worktree(copy, main)
    identity = _cleanup_identity(main, copy, "HEAD")

    def check_copy(expected):
        if (_cleanup_identity(main, copy, "HEAD") != identity
                or git(copy, "branch", "--show-current") or _resolve(copy, "HEAD") != expected
                or _check_clean(copy, include_ignored=True)):
            raise GitError(f"变基副本身份或内容已变化，已保留 {copy}")

    check_copy(head)
    conflict = _rebase(copy, base)
    if conflict:
        return dict(conflict, worktree=str(copy))

    new = _resolve(copy, "HEAD")
    check_copy(new)
    result = {"status": "prepared", "head_sha": new}
    try:
        _require_delta(copy, base, new)
        git(path, "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
            "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
            "--no-auto-maintenance", "--", str(copy), "HEAD")
        linked_worktree(path, main)
        if _cleanup_identity(main, path, task) != source:
            raise GitError("变基期间任务工作树已被替换")
        _install_rebase(path, copy, task, head, target, base, new)
    finally:
        # Plain worktree remove also deletes ignored files. Recheck ownership
        # and cleanliness, and never turn a completed ref update into a retry.
        try:
            linked_worktree(copy, main)
            check_copy(new)
            git(main, "worktree", "remove", "--", str(copy))
        except (GitError, OSError) as exc:
            result["cleanup_pending"] = f"{copy} {exc}"
    return result


def prepare_candidate_ff(worktree, base_ref: str, base_sha: str, *,
                         expected_task_ref: str | None = None,
                         expected_head_sha: str | None = None) -> dict:
    """Only rebase a clean linked task tree. Leave conflicts for a human."""
    path = linked_worktree(worktree)
    target = _branch(path, base_ref)
    task = _branch(path, git(path, "symbolic-ref", "-q", "HEAD"))
    head = _resolve(path, "HEAD")
    if ((expected_task_ref is not None and task != expected_task_ref)
            or (expected_head_sha is not None and head != expected_head_sha)):
        raise GitError("交付后任务分支已改变")
    if task == target or _resolve(path, target) != _sha(base_sha):
        raise GitError("任务分支与基准相同或基准已变化")
    if is_ancestor(path, base_sha, head):
        result = {"status": "prepared", "head_sha": head}
    else:
        if is_ancestor(path, head, base_sha):
            raise GitError("任务提交已包含在基准内")
        git(path, "merge-base", base_sha, head)  # Refuse unrelated histories.
        _require_branch(path, task)
        if _resolve(path, "HEAD") != head:
            raise GitError("变基前任务分支已变化")
        if _check_clean(path, include_ignored=True):
            try:
                result = _rebase_in_copy(path, task, head, target, base_sha)
            except OSError as exc:
                raise GitError(f"无法操作变基副本。{exc}") from exc
        else:
            conflict = _rebase(path, base_sha)
            result = conflict or {"status": "prepared", "head_sha": _resolve(path, "HEAD")}
        if result["status"] == "conflict":
            return result
    _require_branch(path, task)
    _check_clean(path)
    if _resolve(path, target) != base_sha or _resolve(path, "HEAD") != result["head_sha"]:
        raise GitError("准备期间任务分支或基准已变化")
    _require_delta(path, base_sha, result["head_sha"])
    return result


def check_merge_preconditions(main_repo, target_ref: str, expected_base_sha: str,
                              expected_head_sha: str, task_ref: str) -> None:
    """Check Git facts. The caller independently checks K and evidence in SQLite."""
    main = _primary(main_repo)
    target = _branch(main, target_ref)
    task = _branch(main, task_ref)
    _require_delta(main, expected_base_sha, expected_head_sha)
    _check_clean(main)
    _require_branch(main, target)
    if _resolve(main, "HEAD") != _sha(expected_base_sha):
        raise GitError("目标分支已偏离已验证的基准 B")
    if _resolve(main, task) != _sha(expected_head_sha):
        raise GitError("任务分支已偏离已验证的候选 H")


def merge_ff_only_fixed_sha(main_repo, target_ref: str, expected_base_sha: str,
                            expected_head_sha: str, task_ref: str) -> str:
    """Caller serializes operations and records merging before this second check."""
    main_repo = Path(main_repo).resolve()
    check_merge_preconditions(main_repo, target_ref, expected_base_sha, expected_head_sha, task_ref)
    git(main_repo, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore",
        expected_head_sha)
    if merge_recovery_state(main_repo, target_ref, expected_base_sha, expected_head_sha) != "merged":
        raise GitError("合并后现场与预期不符，请先对账")
    return expected_head_sha


def merge_recovery_state(main_repo, target_ref: str, base_sha: str, head_sha: str) -> str:
    """Classify, never retry, an interrupted merge."""
    try:
        main = _primary(main_repo)
        _require_branch(main, _branch(main, target_ref))
        _check_clean(main)
        current = _resolve(main, "HEAD")
        if base_sha != head_sha and is_ancestor(main, base_sha, head_sha):
            if current == base_sha:
                return "aborted"
            if current == head_sha:
                return "merged"
            if is_ancestor(main, head_sha, current):
                return "needs_audit"
    except (GitError, OSError):
        pass  # Never assume success or retry if Git is unavailable.
    return "dirty_or_diverged"


def external_merge_snapshot(main_repo, task_ref, target_ref, initial_sha, worktree_path):
    """Prove a non-empty delivery is already reachable without changing either ref."""
    ref = _branch(main_repo, task_ref)
    target = _branch(main_repo, target_ref)
    head = _resolve(main_repo, ref)
    base = _resolve(main_repo, target)
    if ref == target or not is_ancestor(main_repo, head, base):
        return None
    # A newly allocated branch also points at a commit reachable from the target.
    _require_delta(main_repo, initial_sha, head)
    if worktree_path and os.path.lexists(worktree_path):
        path = linked_worktree(worktree_path, main_repo)
        _require_branch(path, ref)
        _check_clean(path, include_ignored=False)
        if _resolve(path, "HEAD") != head:
            return None
    elif git(main_repo, "for-each-ref", "--format=%(worktreepath)", ref):
        # A moved checkout cannot be treated as an already removed worktree.
        return None
    if _resolve(main_repo, ref) != head or _resolve(main_repo, target) != base:
        return None
    return head, base


def safe_cleanup_worktree(main_repo, worktree_path,
                          allowed_generated_paths: Iterable[str] = (), *,
                          expected_head_sha: str | None = None, expected_task_ref: str | None = None,
                          force_ignored: bool = False) -> dict:
    """Remove only an owned, clean task tree. Never delete its branch."""
    try:
        main = _primary(main_repo)
        path = linked_worktree(worktree_path, main)
        ignored = _check_clean(path, include_ignored=True)
        if not force_ignored:
            allowed = {os.fspath(item) for item in allowed_generated_paths}
            for filename in ignored:
                file = path / filename
                if filename not in allowed or not file.is_file() or file.is_symlink():
                    raise GitError(f"发现未确认归属的忽略项 {filename!r}")
        ref = git(path, "symbolic-ref", "-q", "HEAD")
        if expected_task_ref is not None and ref != _branch(main, expected_task_ref):
            raise GitError("登记的任务分支不匹配，拒绝清理")
        owner, identity = _cleanup_identity(main, path, ref)
        if owner.is_symlink() or not owner.is_file() or owner.read_bytes() != identity:
            raise GitError("无法确认原任务工作树的身份、路径和分支")
        if expected_head_sha is not None and _resolve(path, "HEAD") != _sha(expected_head_sha):
            raise GitError("工作树提交已变化，拒绝清理")
        if force_ignored and ignored:
            # --force disables Git's own dirty-tree check. Repeat it immediately before removal.
            _check_clean(path, include_ignored=False)
            git(main, "worktree", "remove", "--force", "--", str(path))
        else:
            git(main, "worktree", "remove", "--", str(path))
    except (GitError, OSError) as exc:
        return {"status": "cleanup_pending", "reason": str(exc)}
    return {"status": "cleaned"}
