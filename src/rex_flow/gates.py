"""Repository scope, dependency and UI gates. None of these functions write state.

Evidence JSON: {"candidate_key": K, "scenes": [{"platform": "ios", "width": 375,
"appearance": "light", "path": "small.png", "sha256": "..."}]}. Paths are relative
to the manifest directory. Optional page/state/phase fields distinguish groups.
Each iOS group needs all six width/appearance pairs. Other platforms need at least
one artifact per required platform, with an optional name to distinguish views.

Config resource_triggers maps a resource to suffixes, e.g. {"xcode_project":
[".swift"]}. Additions, removals and renames acquire that resource. Explicit
project.yml and project.pbxproj reservations use the same xcode_project lock.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from pathlib import Path
import unicodedata


class GateError(ValueError):
    """A failed gate must not advance the task."""


def _relative(path: str | Path) -> Path:
    if not isinstance(path, (str, Path)) or "\0" in str(path):
        raise GateError("路径必须是有效的相对路径")
    rel = Path(path)
    if (rel.is_absolute() or not rel.parts or ".." in rel.parts
            or any(part.casefold() == ".git" for part in rel.parts)):
        raise GateError(f"不允许使用路径 {path!r}")
    return rel


def normalize_path(repo: Path, path: str | Path) -> str:
    """Resolve aliases under the root, including symlinks to not-yet-created files."""
    rel = _relative(path)
    try:
        root = Path(repo).resolve(strict=True)
        location = (root / rel).resolve().relative_to(root)
    except (ValueError, OSError, RuntimeError) as exc:
        raise GateError(f"路径无法解析或超出仓库范围 {path!r}") from exc
    return _relative(location).as_posix()


def normalize_paths(repo: Path, paths: Iterable[str]) -> list[str]:
    return sorted({normalize_path(repo, path) for path in paths})


def _lock_path(path: str) -> Path:
    # Reserve conservatively on case-insensitive macOS volumes. This comparison
    # does not confer write permission to different spellings on sensitive ones.
    return _relative(unicodedata.normalize("NFC", str(path)).casefold())


def paths_overlap(left: str, right: str) -> bool:
    a, b = _lock_path(left), _lock_path(right)
    return a.is_relative_to(b) or b.is_relative_to(a)


def reservations_conflict(paths_a, resources_a, paths_b, resources_b) -> bool:
    a, b = tuple(paths_a), tuple(paths_b)
    return (not a or not b or bool(set(resources_a).intersection(resources_b))
            or any(paths_overlap(x, y) for x in a for y in b))


def validate_dependencies(graph: Mapping[str, Iterable[str]]) -> None:
    sorter = TopologicalSorter()
    for task, dependencies in graph.items():
        deps = set(dependencies)
        missing = deps.difference(graph)
        if missing:
            raise GateError(f"{task} 的依赖不存在 {sorted(missing)}")
        sorter.add(task, *deps)
    try:
        sorter.prepare()
    except CycleError as exc:
        raise GateError(f"依赖成环 {exc.args[1]}") from exc


def cancelled_dependents(graph: Mapping[str, Iterable[str]], task_id: str) -> set[str]:
    """Collect every downstream task once, including indirect dependents."""
    children = defaultdict(set)
    for task, parents in graph.items():
        for parent in parents:
            children[parent].add(task)
    seen, pending = {task_id}, [task_id]
    while pending:
        for child in children[pending.pop()]:
            if child not in seen:
                seen.add(child)
                pending.append(child)
    return seen - {task_id}


def shared_resources_for(entries: Iterable[tuple[str, str]], config: Mapping) -> set[str]:
    resources = set()
    triggers = config.get("resource_triggers", {"xcode_project": [".swift"]})
    if not isinstance(triggers, Mapping) or any(
        not isinstance(resource, str) or not resource or not isinstance(suffixes, list)
        or not suffixes or not all(isinstance(s, str) and s for s in suffixes)
        for resource, suffixes in triggers.items()
    ):
        raise GateError("resource_triggers 应将资源名映射到非空后缀列表")
    for status, path in entries:
        name = _lock_path(path)
        for shared in config.get("shared_resources", ()):
            if paths_overlap(name, shared):
                # Direct edits and generator inputs must contend on one lock.
                if _lock_path(shared).name in {"project.yml", "project.pbxproj"}:
                    resources.add("xcode_project")
                else:
                    resources.add(shared)
        if status in {"A", "D", "R", "C"}:
            for resource, suffixes in triggers.items():
                if any(name.name.endswith(suffix.casefold()) for suffix in suffixes):
                    resources.add(resource)
    return resources


def validate_scope(repo: Path, entries: Iterable[tuple[str, str]], owned_paths,
                   reserved_resources, config: Mapping) -> None:
    """Check both endpoints of each rename, represented by two R entries."""
    changes = list(entries)
    owned = tuple(_relative(path) for path in owned_paths)
    for _, path in changes:
        # Both the Git entry and its destination must be in the reservation.
        for current in (_relative(path), Path(normalize_path(repo, path))):
            if owned and not any(current.is_relative_to(parent) for parent in owned):
                raise GateError(f"scope_violation 路径未预约 {path!r}")
    if owned:  # An empty declaration holds the whole repository exclusively.
        missing = shared_resources_for(changes, config).difference(reserved_resources)
        if missing:
            raise GateError(f"scope_violation 共享资源未预约 {sorted(missing)}")


def ui_scopes(paths: Iterable[str], config: Mapping, *, repo=None) -> set[str]:
    """Match both a watched name and its in-repo symlink target, retaining the platform."""
    def aliases(path):
        names = {_lock_path(path)}
        if repo is not None:
            names.add(_lock_path(normalize_path(repo, path)))
        return names

    rules = []
    for path in config.get("design_spec_paths", ()):
        rules.append((aliases(path), "design_spec"))
    for path in config.get("ui_watch_paths", ()):
        name = _lock_path(path)
        platform = {"web": "web", "designs": "v8", "design.md": "design_spec"}.get(
            name.parts[0], "ios")
        rules.append((aliases(path), platform))
    scopes = set()
    for path in paths:
        for name in aliases(path):
            for roots, platform in rules:
                if any(name.is_relative_to(root) for root in roots):
                    scopes.add(platform)
    return scopes


def _scope_set(scopes: Iterable[str]) -> set[str]:
    names = {scopes} if isinstance(scopes, str) else set(scopes)
    if names - {"none", "ios", "web", "v8", "design_spec"}:
        raise GateError("未知的界面验收范围")
    return names - {"none"}


def require_design_approval(scopes: Iterable[str], design_approval_id: str | None) -> None:
    if {"v8", "design_spec"} & _scope_set(scopes):
        if not isinstance(design_approval_id, str) or not design_approval_id.strip():
            raise GateError("设计稿或规范变更须先取得具体提案授权")


IOS_SCENES = {(width, appearance) for width in (375, 402, 440) for appearance in ("light", "dark")}


def _artifact_digest(root: Path, path: str) -> str:
    artifact = Path(root) / normalize_path(root, path)
    try:
        if not artifact.is_file() or not artifact.stat().st_size:
            raise GateError(f"证据不是非空普通文件 {path!r}")
        with artifact.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as exc:
        raise GateError(f"证据文件不可读 {path!r}") from exc


def validate_evidence(manifest: dict, candidate_key: str, scopes: Iterable[str], root: Path) -> str:
    """Re-read every artifact on both acceptance and merge, and bind its hash to K."""
    if not candidate_key or not isinstance(manifest, dict) or manifest.get("candidate_key") != candidate_key:
        raise GateError("验收证据与候选键不匹配")
    scenes = manifest.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise GateError("缺少验收场景")
    required = _scope_set(scopes)
    platforms, hashes = set(), set()
    groups = defaultdict(set)
    for scene in scenes:
        if not isinstance(scene, dict):
            raise GateError("验收场景格式错误")
        platform = scene.get("platform")
        if not isinstance(platform, str) or platform not in required:
            raise GateError(f"验收平台不匹配 {platform!r}")
        platforms.add(platform)
        labels = tuple(scene.get(key, "") for key in ("page", "state", "phase"))
        if not all(isinstance(text, str) for text in labels):
            raise GateError("场景标识必须是字符串")
        if platform == "ios":
            width, appearance = scene.get("width"), scene.get("appearance")
            if (type(width) is not int or not isinstance(appearance, str)
                    or (width, appearance) not in IOS_SCENES):
                raise GateError("iOS 场景尺寸或外观无效")
            key = (width, appearance)
        else:
            key = scene.get("name", "")
            if not isinstance(key, str):
                raise GateError("场景名称必须是字符串")
        group = groups[platform, labels]
        if key in group:
            raise GateError(f"验收场景重复 {platform} {key}")
        group.add(key)
        digest = _artifact_digest(root, scene.get("path"))
        if digest != scene.get("sha256") or digest in hashes:
            raise GateError("验收证据 SHA-256 不匹配或重复使用同一份证据")
        hashes.add(digest)
    if required != platforms:
        raise GateError(f"缺少平台验收记录 {sorted(required - platforms)}")
    for (platform, labels), keys in groups.items():
        if platform == "ios" and keys != IOS_SCENES:
            raise GateError(f"iOS 场景覆盖不完整 {labels} {sorted(IOS_SCENES - keys)}")
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()
