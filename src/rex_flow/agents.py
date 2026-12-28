"""Pure Agent command builders and validation of untrusted review output."""

from dataclasses import dataclass
import json
from pathlib import Path
import re

from .models import canonical_json


@dataclass(frozen=True, slots=True)
class AgentSpec:
    cli: str
    model: str | None = None
    effort: str | None = None
    allow_unsafe_skip: bool = False
    family: str | None = None


_DEFAULT_FAMILY = {"agy": "gemini", "codex": "openai"}
_ALIASES = {
    "openai": {"openai", "gpt", "codex", "o1", "o3", "o4"},
    "gemini": {"google", "gemini", "agy", "antigravity"},
    "anthropic": {"anthropic", "claude", "opus", "sonnet", "haiku"},
}


def _known_family(value: str) -> str | None:
    # Prefer the model over its provider prefix (e.g. proxy/claude-sonnet).
    for part in reversed(re.split(r"[\s./:_-]+", value.casefold())):
        for family, aliases in _ALIASES.items():
            if part in aliases:
                return family
    return None


def _family_label(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少模型家族")
    return _known_family(value) or value.strip().casefold()


def as_spec(spec: AgentSpec | dict) -> AgentSpec:
    if isinstance(spec, dict):
        try:
            spec = AgentSpec(**spec)
        except TypeError as exc:
            raise ValueError("模型配置字段无效") from exc
    if not isinstance(spec, AgentSpec) or spec.cli not in ("agy", "codex"):
        raise ValueError("仅支持 agy 和 codex")
    if type(spec.allow_unsafe_skip) is not bool:
        raise ValueError("跳过授权开关必须是布尔值")
    if spec.model is not None and (
        not isinstance(spec.model, str) or not spec.model or spec.model.startswith("-")
        or not spec.model.isprintable() or spec.model.strip() != spec.model
    ):
        raise ValueError("模型名称无效")
    if spec.effort is not None and (
        spec.cli != "codex" or not isinstance(spec.effort, str)
        or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", spec.effort)
    ):
        raise ValueError("仅 codex 支持指定推理力度，参数须为单个名称")
    return spec


def family_of(spec: AgentSpec | dict) -> str:
    """An opaque model alias needs a family declared in trusted configuration."""
    spec = as_spec(spec)
    detected = _known_family(spec.model) if spec.model else None
    if spec.family is not None:
        declared = _family_label(spec.family)
        if detected and detected != declared:
            raise ValueError("声明的家族与已知模型不符")
        return declared
    if spec.model and not detected:
        raise ValueError("无法识别模型家族，请在可信配置中明确指定 family")
    return detected or _DEFAULT_FAMILY[spec.cli]


def assert_cross_family(coder_spec: AgentSpec | dict, reviewer_spec: AgentSpec | dict) -> None:
    coder, reviewer = as_spec(coder_spec), as_spec(reviewer_spec)
    if coder.cli == reviewer.cli or family_of(coder) == family_of(reviewer):
        raise ValueError("实现与审查必须使用不同 CLI 和不同模型家族")


def _model_args(spec: AgentSpec) -> list[str]:
    family_of(spec)  # Reject a mismatched declaration before launching either role.
    args = []
    if spec.model:
        args.extend(["-m" if spec.cli == "codex" else "--model", spec.model])
    if spec.effort:
        args.extend(["-c", f"model_reasoning_effort={spec.effort}"])
    return args


def _prompt(brief_path, instruction: str) -> str:
    return f"{instruction} 请读取不可变简报 {canonical_json(str(Path(brief_path).resolve()))}。"


def _agy_settings(*roots: str) -> str:
    return canonical_json({"trustedWorkspaces": list(dict.fromkeys(roots)), "showFeedbackSurvey": False})


def build_coder_command(spec: AgentSpec | dict, worktree, brief_path) -> list[str]:
    spec = as_spec(spec)
    args = _model_args(spec)
    root = str(Path(worktree).resolve())
    prompt = _prompt(brief_path, "在指定工作树内完成任务并提交。")
    if spec.cli == "codex":
        if spec.allow_unsafe_skip:
            args.append("--yolo")
        return ["codex", *args, "-C", root, prompt]
    if spec.allow_unsafe_skip:
        args.append("--dangerously-skip-permissions")
    return ["agy", *args, "--settings", _agy_settings(root), "-i", prompt]


def build_reviewer_command(spec: AgentSpec | dict, worktree, brief_path, schema_path) -> list[str]:
    """The wrapper sets cwd to the snapshot and supplies the Codex prompt on stdin."""
    spec = as_spec(spec)
    args = _model_args(spec)
    schema = str(Path(schema_path).resolve())
    root = str(Path(worktree).resolve())
    if spec.cli == "codex":
        return ["codex", "exec", *args, "--sandbox", "read-only", "--output-schema", schema,
                "-C", root, "-"]
    prompt = _prompt(brief_path, "仅使用内置 read_file 工具分页读取简报、diff.patch 与只读快照源文件。"
                     "严禁调用任何 MCP 工具（如 agy-fast、codegraph、magpie）、执行 shell/git 命令"
                     "或使用写入、计划工具。按给定 JSON Schema 直接输出最终 JSON。")
    settings = _agy_settings(root, str(Path(brief_path).resolve().parent))
    return ["agy", "-p", prompt, *args, "--settings", settings, "--mode", "plan",
            "--output-format", "json", "--json-schema", schema, "--print-timeout", "10m"]


_FIELDS = {
    "candidate_key": {"type": "string"},
    "base_sha": {"type": "string"},
    "head_sha": {"type": "string"},
    "decision": {"type": "string", "enum": ["approve", "changes"]},
    "risk": {"type": "string", "enum": ["low", "medium", "high"]},
    "findings": {"type": "array", "items": {"type": "string", "minLength": 1}},
    "tool_denied": {"type": "boolean"},
    "context_complete": {"type": "boolean"},
}
REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": _FIELDS, "required": list(_FIELDS),
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("审查 JSON 含有重复字段")
        result[key] = value
    return result


def _review_json(raw_text: str):
    if not isinstance(raw_text, str):
        raise ValueError("审查输出必须是 JSON 文本")
    try:
        return json.loads(raw_text, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("审查输出不是有效 JSON") from exc


def unwrap_agy_review(raw_text: str) -> str:
    """Check agy's process-level result before validating the review itself."""
    envelope = _review_json(raw_text)
    if not isinstance(envelope, dict) or envelope.get("status") != "SUCCESS":
        raise ValueError("agy 审查未返回 SUCCESS 状态")
    reason = envelope.get("finished_reason", "")
    if (envelope.get("error") not in (None, "") or not isinstance(reason, str)
            or reason.strip().casefold() in {"error", "print_timeout"}):
        raise ValueError("agy 审查出错或超时")

    # A malformed structured result must never be rescued by a second answer.
    if "structured_output" in envelope:
        review = envelope["structured_output"]
        if not isinstance(review, dict):
            raise ValueError("agy 的 structured_output 必须是 JSON 对象")
        return canonical_json(review)
    response = envelope.get("response")
    if not isinstance(response, str) or not response.strip():
        denied = envelope.get("denied_actions")
        if denied:
            # Only report action identifiers, never echo tool arguments or free-form output.
            actions = denied if isinstance(denied, list) else [denied]
            names = []
            for item in actions:
                name = item.get("action") if isinstance(item, dict) else item
                if isinstance(name, str) and re.fullmatch(r"[\w.:-]{1,96}", name) and name not in names:
                    names.append(name)
                    if len(names) == 5:
                        break
            raise ValueError("agy 审查因无头权限拒绝中止：" + ("、".join(names) or "未知动作"))
        raise ValueError("agy 缺少结构化审查结果或有效的 response")
    return response


def validate_review_output(raw_text: str, expected_candidate_key: str, expected_base_sha: str,
                           expected_head_sha: str, coder_family: str, reviewer_family: str) -> dict:
    """Accept exactly one complete review bound to the candidate, even on exit 0."""
    if _family_label(coder_family) == _family_label(reviewer_family):
        raise ValueError("实现与审查不能使用同一模型家族")
    review = _review_json(raw_text)
    if not isinstance(review, dict) or review.keys() != _FIELDS.keys():
        raise ValueError("审查字段有缺失或多余")
    expected = {"candidate_key": expected_candidate_key, "base_sha": expected_base_sha,
                "head_sha": expected_head_sha}
    for name, value in expected.items():
        if not isinstance(value, str) or not value.strip() or review[name] != value:
            raise ValueError(f"审查引用的 {name} 与候选不匹配")
    if review["tool_denied"] is not False or review["context_complete"] is not True:
        raise ValueError("审查工具受限或上下文不完整")
    for name in ("decision", "risk"):
        if review[name] not in _FIELDS[name]["enum"]:
            raise ValueError(f"无效的审查字段 {name}")
    findings = review["findings"]
    if not isinstance(findings, list) or any(not isinstance(f, str) or not f.strip() for f in findings):
        raise ValueError("findings 须为非空字符串组成的列表")
    if review["decision"] == "changes" and not findings:
        raise ValueError("要求修改时须给出具体问题")
    return review
