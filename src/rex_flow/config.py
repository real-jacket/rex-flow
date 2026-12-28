"""Project registration and trusted, out-of-tree configuration."""

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from itertools import chain
from pathlib import Path

from .git_ops import git, main_worktree, normalize_common_dir
from .models import authorize, digest

_SUBDIRS = ("briefs", "artifacts", "worktrees", "runs")


def state_root() -> Path:
    override = os.environ.get("REX_FLOW_STATE_DIR")
    root = Path(override).expanduser() if override is not None else Path.home() / ".local/state/rex-flow"
    if not root.is_absolute():
        raise ValueError("REX_FLOW_STATE_DIR 必须是绝对路径")
    if root.is_symlink():
        raise ValueError("状态根目录不能是符号链接")
    return root.resolve()


def _identifier(common: Path, main: Path) -> str:
    prefix = hashlib.sha256(os.fsencode(common)).hexdigest()[:12]
    return f"{prefix}-{main.name}"


def project_id(repo) -> str:
    return _identifier(normalize_common_dir(repo), main_worktree(repo))


def _check_private(path: Path, *, directory: bool) -> None:
    """Reject shared or redirected state before reading or replacing it."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    check_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not check_type(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or (not directory and info.st_nlink != 1)):
        raise ValueError(f"不可信的状态路径或权限 {path}")


def _locations(repo) -> tuple[Path, Path]:
    common = normalize_common_dir(repo)
    # This also covers initialization from a linked worktree, including when
    # the override points at a different worktree of the same project.
    trees = git(repo, "worktree", "list", "--porcelain", "-z").split("\0")
    roots = [Path(item.removeprefix("worktree ")).resolve()
             for item in trees if item.startswith("worktree ")]
    if not roots or git(roots[0], "rev-parse", "--is-inside-work-tree") != "true":
        raise ValueError("找不到主工作树")
    directory = state_root() / _identifier(common, roots[0])
    for root in [common, *roots]:
        # samefile also catches alternate spellings on case-insensitive volumes.
        prefix = Path(*directory.parts[:len(root.parts)])
        if directory.is_relative_to(root) or (prefix.exists() and root.exists() and prefix.samefile(root)):
            raise ValueError("状态目录必须位于目标仓库及其全部工作树之外")
    _check_private(directory.parent, directory=True)
    _check_private(directory, directory=True)
    for name in _SUBDIRS:
        _check_private(directory / name, directory=True)
    for name in ("config.json", "state.db", "state.db-wal", "state.db-shm"):
        _check_private(directory / name, directory=False)
    return directory, roots[0]


def project_dir(repo) -> Path:
    return _locations(repo)[0]


def _target_ref(repo, target: str) -> str:
    branch = target.removeprefix("refs/heads/")
    if not branch or branch == "HEAD" or branch.startswith(("-", "refs/")):
        raise ValueError("目标必须是本地分支")
    ref = f"refs/heads/{branch}"
    git(repo, "check-ref-format", ref)
    return ref


def _validate(main: Path, directory: Path, config: dict) -> None:
    if (not isinstance(config, dict) or config.get("project_id") != directory.name
            or config.get("main_repo") != str(main)):
        raise ValueError("外部配置与项目或主工作树不匹配")
    target = config.get("target_ref")
    if not isinstance(target, str) or _target_ref(main, target) != target:
        raise ValueError("目标必须是完整的本地分支引用")
    if config.get("merge_strategy") != "ff-only":
        raise ValueError("仅支持 ff-only 快进合并")
    if not isinstance(config.get("gate_version"), str) or not config["gate_version"].strip():
        raise ValueError("缺少门禁版本 gate_version")
    triggers = config.get("resource_triggers", {})
    if not isinstance(triggers, dict):
        raise ValueError("共享资源触发规则必须是对象")
    for key, minimum in (("max_parallel_coders", 1), ("max_review_rounds", 1), ("max_verify_retries", 0)):
        if key in config and (type(config[key]) is not int or config[key] < minimum):
            raise ValueError(f"{key} 必须为不小于 {minimum} 的整数")
    for key in ("coder_spec", "reviewer_spec"):
        if key in config:
            from .agents import as_spec, family_of
            spec = as_spec(config[key])
            family_of(spec)
            if key == "reviewer_spec" and spec.allow_unsafe_skip:
                raise ValueError("Reviewer 不允许跳过权限")
    fields = ["shared_resources", "ui_watch_paths", "design_spec_paths", "verify_cmd"]
    fields.extend(k for k in ("coder_check", "required_paths", "managed_project_paths") if k in config)
    for key, values in chain(((k, config.get(k)) for k in fields), triggers.items()):
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError(f"{key} 必须是字符串列表")


def _effective(config: dict) -> dict:
    # Binding a user-supplied version alone would let a changed verify_cmd reuse
    # an earlier approval. Recompute even for manual edits of the trusted file.
    policy = dict(config)
    revision = re.sub(r"@[0-9a-f]{64}$", "", policy.pop("gate_version"))
    if not revision.strip():
        raise ValueError("缺少门禁版本 gate_version")
    return dict(policy, gate_version=f"{revision}@{digest(policy)}")


@contextmanager
def project_lock(directory: Path):
    """Serialize policy changes, Git updates and reconciliation outside SQLite."""
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _write(path: Path, config: dict, *, initialize: bool = False) -> None:
    with project_lock(path.parent):
        if not initialize or not path.exists():
            _replace(path, config)


def _replace(path: Path, config: dict) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            json.dump(_effective(config), tmp, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def load_config(repo) -> dict:
    directory, main = _locations(repo)
    path = directory / "config.json"
    if not path.exists():
        raise ValueError("项目尚未注册，请先运行 rex-flow init")
    config = json.loads(path.read_text(encoding="utf-8"))
    _validate(main, directory, config)
    return _effective(config)


def save_config(repo, config: dict) -> None:
    authorize("config-set")
    directory, main = _locations(repo)
    _validate(main, directory, config)
    _write(directory / "config.json", config)


def init_project(repo, target_ref: str = "main") -> dict:
    authorize("init")
    directory, main = _locations(repo)
    target = _target_ref(main, target_ref)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    for name in _SUBDIRS:
        (directory / name).mkdir(mode=0o700, exist_ok=True)
    path = directory / "config.json"
    if not path.exists():
        config = {
            "project_id": directory.name,
            "main_repo": str(main),
            "target_ref": target,
            "gate_version": "1",
            "merge_strategy": "ff-only",
            "verify_cmd": [],
            "max_parallel_coders": 1,
            "resource_triggers": {"xcode_project": [".swift"]},
            "shared_resources": [
                "project.yml", "AIFinanceApp.xcodeproj/project.pbxproj",
                "AIFinanceApp/App/AIFinanceAppApp.swift",
            ],
            "ui_watch_paths": [
                "AIFinanceApp/Features/", "AIFinanceApp/DesignSystem/",
                "AIFinanceApp/App/ContentView.swift", "web/", "designs/", "DESIGN.md",
            ],
            "design_spec_paths": ["designs/", "DESIGN.md"],
        }
        _write(path, config, initialize=True)
    return load_config(repo)
