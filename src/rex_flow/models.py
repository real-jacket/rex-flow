"""Task transitions, candidate identities, and CLI role boundaries."""

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from enum import StrEnum


class TaskState(StrEnum):
    QUEUED = "queued"
    CODING = "coding"
    CHECKING = "checking"
    PREPARING = "preparing"
    REVIEWING = "reviewing"
    VERIFY_QUEUED = "verify_queued"
    VERIFYING = "verifying"
    AWAITING_ACCEPTANCE = "awaiting_acceptance"
    READY_TO_MERGE = "ready_to_merge"
    MERGING = "merging"
    MERGED = "merged"
    FIXING = "fixing"
    STALLED = "stalled"
    BLOCKED = "blocked"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    FAILED = "failed"


STATES = frozenset(s.value for s in TaskState)
TERMINAL_STATES = frozenset({"merged", "cancelled", "failed"})

# The database must also check the attempt, evidence and any outstanding Git
# operation. In particular, only reconciliation may undo a pending merge.
TRANSITIONS = {
    "queued": {"coding"},
    "coding": {"checking", "stalled"},
    "checking": {"preparing", "fixing"},
    "preparing": {"reviewing"},
    "reviewing": {"verify_queued", "fixing", "stalled"},
    "verify_queued": {"verifying", "preparing", "fixing"},
    "verifying": {"awaiting_acceptance", "ready_to_merge", "fixing", "stalled"},
    "awaiting_acceptance": {"ready_to_merge", "preparing", "fixing"},
    "ready_to_merge": {"merging", "preparing", "fixing"},
    "merging": {"merged", "ready_to_merge", "blocked"},
    "fixing": {"coding"},
    "stalled": {"queued", "coding", "checking", "reviewing", "verify_queued"},
    "blocked": {"queued", "fixing", "preparing"},
    "cancelling": {"cancelled", "blocked"},
    "merged": set(),
    "cancelled": set(),
    "failed": set(),
}
for _state in STATES - TERMINAL_STATES - {"merging", "cancelling"}:
    TRANSITIONS[_state].update({"blocked", "cancelling", "failed"} - {_state})


def validate_transition(old: str, new: str) -> None:
    if new not in TRANSITIONS.get(old, ()):
        raise ValueError(f"非法任务状态变更 {old!r} → {new!r}")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CandidateKey:
    project_id: str
    task_id: str
    target_ref: str
    base_sha: str
    head_sha: str
    brief_digest: str
    gate_version: str
    merge_strategy: str = "ff-only"


def compute_candidate_key(candidate: CandidateKey) -> str:
    return digest(asdict(candidate))


_READ = frozenset({"status", "show", "events", "wait-events"})
_LEAD = _READ | {"board", "web", "workspace", "add", "update", "watch-lead", "request-merge",
                 "reopen", "seal", "dispatch", "_run-coder"}
ROLE_PERMISSIONS = {
    "human": _LEAD | {"lead", "init", "config-set", "approve-design", "accept-ui", "merge", "_run-merge", "cancel", "reconcile",
                      "apply-preset", "doctor", "prepare", "review", "verify-next", "cleanup"},
    "lead": _LEAD,
    "coder": _READ | {"coder-done"},
    "reviewer": _READ,
    "verifier": _READ,
}


def role_from_env() -> str:
    """Restrict the local CLI. Only the trusted caller can authenticate an attempt."""
    role = os.environ.get("REX_FLOW_ROLE", "human")
    token = os.environ.get("REX_FLOW_ATTEMPT_TOKEN")
    if role not in ROLE_PERMISSIONS:
        raise PermissionError("未知的 REX_FLOW_ROLE")
    if role == "human" and token is not None:
        raise PermissionError("持有任务令牌的进程不能以人工身份操作")
    if role in {"coder", "reviewer", "verifier"} and not token:
        raise PermissionError("缺少 REX_FLOW_ATTEMPT_TOKEN")
    if token is not None and (not token or any(ch.isspace() for ch in token)):
        raise PermissionError("任务令牌格式无效")
    return role


def authorize(command: str) -> str:
    role = role_from_env()
    if command in {"update", "watch-lead", "web"} and "REX_FLOW_ATTEMPT_TOKEN" in os.environ:
        raise PermissionError(f"持有任务令牌的进程不能执行 {command}")
    if command not in ROLE_PERMISSIONS[role]:
        raise PermissionError(f"角色 {role} 无权执行 {command}")
    return role
