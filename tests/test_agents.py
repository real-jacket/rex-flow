"""Offline tests of Agent invocation and the T2 structured review gate."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow.agents import (
    AgentSpec, REVIEW_SCHEMA, assert_cross_family, build_coder_command, build_reviewer_command,
    family_of, unwrap_agy_review, validate_review_output,
)


class FamilyTests(unittest.TestCase):
    def test_defaults_and_aliases(self):
        agy, codex = AgentSpec("agy"), {"cli": "codex"}
        assert_cross_family(agy, codex)
        assert_cross_family(codex, agy)
        for cli, model, default in (("agy", "OpenAI/GPT-6.3-astra", codex),
                                    ("codex", "google/gemini-3-pro", agy)):
            spec = AgentSpec(cli, model)
            with self.subTest(model=model):
                self.assertEqual(family_of(default), family_of(spec))
                with self.assertRaises(ValueError):
                    assert_cross_family(spec, default)

    def test_model_overrides_cli_but_cannot_be_relabelled(self):
        coder = AgentSpec("codex", "proxy/claude-sonnet", family="Anthropic")
        reviewer = {"cli": "agy", "model": "claude-opus"}
        with self.assertRaises(ValueError):
            assert_cross_family(coder, reviewer)
        with self.assertRaises(ValueError):
            family_of({**reviewer, "family": "OpenAI"})
        with self.assertRaises(ValueError):
            family_of(AgentSpec("agy", "custom-model"))
        self.assertEqual("custom", family_of(AgentSpec("agy", "custom-model", family="Custom")))
        with self.assertRaises(ValueError):
            assert_cross_family(AgentSpec("codex"), coder)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tree = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".agent test-")))
        self.brief = self.tree / "brief $(example); #1.txt"
        self.brief.write_text("不可内联的长任务" * 1000)
        self.schema = self.tree / "review schema.json"

    def test_coders_receive_only_the_brief_path_and_one_trusted_workspace(self):
        codex = build_coder_command(AgentSpec("codex", "gpt-6.3-astra", "ultra"),
                                    self.tree, self.brief)
        self.assertEqual(codex[:-1], ["codex", "-m", "gpt-6.3-astra", "-c",
                                      "model_reasoning_effort=ultra", "-C", str(self.tree)])
        agy = build_coder_command({"cli": "agy", "model": "Gemini 3 Pro"}, self.tree, self.brief)
        self.assertEqual(agy[:4], ["agy", "--model", "Gemini 3 Pro", "--settings"])
        self.assertEqual(json.loads(agy[4]), {"trustedWorkspaces": [str(self.tree)],
                                              "showFeedbackSurvey": False})
        for argv in (codex, agy):
            self.assertIn(str(self.brief), argv[-1])
            self.assertNotIn("不可内联", " ".join(argv))
            self.assertNotIn("--yolo", argv)
            self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_skip_requires_explicit_true_and_never_reaches_reviewer(self):
        for cli, flag in (("codex", "--yolo"), ("agy", "--dangerously-skip-permissions")):
            spec = AgentSpec(cli, allow_unsafe_skip=True)
            self.assertIn(flag, build_coder_command(spec, self.tree, self.brief))
            review = build_reviewer_command(spec, self.tree, self.brief, self.schema)
            self.assertNotIn(flag, review)
        for overrides in ({"allow_unsafe_skip": "false"}, {"allow_unsafe_skip": 1},
                          {"model": "--yolo"}, {"cli": "other"}, {"extra_args": ["--yolo"]},
                          {"effort": "high\nother=1"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                build_coder_command({"cli": "codex", **overrides}, self.tree, self.brief)

    def test_reviewers_are_headless_and_schema_bound(self):
        codex = build_reviewer_command(AgentSpec("codex", "gpt-6.3-astra", "ultra"), self.tree,
                                       self.brief, self.schema)
        self.assertEqual(codex, ["codex", "exec", "-m", "gpt-6.3-astra", "-c",
                                 "model_reasoning_effort=ultra", "--sandbox", "read-only",
                                 "--output-schema", str(self.schema), "-C", str(self.tree), "-"])
        agy = build_reviewer_command({"cli": "agy"}, self.tree, self.brief, self.schema)
        self.assertEqual(agy[:2], ["agy", "-p"])
        self.assertIn(str(self.brief), agy[2])
        self.assertIn("只读", agy[2])
        self.assertEqual(agy[3], "--settings")
        self.assertEqual(json.loads(agy[4]), {"trustedWorkspaces": [str(self.tree)],
                                              "showFeedbackSurvey": False})
        self.assertNotIn("--disable-slash-commands", agy)
        self.assertEqual(agy[5:], ["--mode", "plan", "--output-format", "json",
                                   "--json-schema", str(self.schema), "--print-timeout", "10m"])

    def test_agy_prompt_limits_headless_review_to_builtin_paged_reads(self):
        argv = build_reviewer_command(AgentSpec("agy"), self.tree, self.brief, self.schema)
        prompt = argv[argv.index("-p") + 1]
        self.assertRegex(prompt, r"仅.*内置.*read_file")
        self.assertRegex(prompt, r"(严禁|禁止).*MCP")
        for term in ("分页", "简报", "diff.patch", "快照", "agy-fast", "codegraph", "magpie",
                     "shell", "写入", "计划", "JSON Schema", "最终 JSON"):
            self.assertIn(term, prompt)

    def test_agy_reviewer_trusts_only_snapshot_and_this_brief_directory_in_plan_mode(self):
        snapshot = self.tree / "snapshot"
        brief = self.tree / "artifacts" / "this attempt" / "review.md"
        snapshot.mkdir()
        brief.parent.mkdir(parents=True)
        brief.write_text("只读审查")
        argv = build_reviewer_command(AgentSpec("agy"), snapshot, brief, self.schema)
        self.assertEqual(argv.count("--settings"), 1)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["trustedWorkspaces"], [str(snapshot), str(brief.parent)])
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.review = dict(candidate_key="c" * 64, base_sha="b" * 40, head_sha="a" * 40,
                           decision="approve", risk="low", findings=[],
                           tool_denied=False, context_complete=True)

    def validate(self, raw, coder="agy", reviewer="codex"):
        return validate_review_output(raw, self.review["candidate_key"], self.review["base_sha"],
                                      self.review["head_sha"], coder, reviewer)

    def test_agy_empty_response_reports_denied_actions_without_arguments(self):
        denied = [{"action": "mcp", "arguments": "private-query"}, {"action": "shell"}]
        for response in ("", "  "):
            envelope = dict(status="SUCCESS", response=response, denied_actions=denied)
            with self.assertRaises(ValueError) as caught:
                unwrap_agy_review(json.dumps(envelope))
            message = str(caught.exception)
            for term in ("无头权限拒绝", "mcp", "shell"):
                self.assertIn(term, message)
            self.assertNotIn("private-query", message)

    def test_schema_and_valid_decisions(self):
        self.assertEqual(set(self.review), set(REVIEW_SCHEMA["required"]))
        self.assertEqual(set(self.review), set(REVIEW_SCHEMA["properties"]))
        self.assertIs(REVIEW_SCHEMA["additionalProperties"], False)
        for result in (self.review, dict(self.review, decision="changes", findings=["缺少越权用例"],
                                         risk="high")):
            self.assertEqual(self.validate(json.dumps(result)), result)

    def test_malformed_or_ambiguous_json_and_missing_fields(self):
        raw = json.dumps(self.review)
        invalid = ["[]", "null", "1", raw + raw, raw + "\n完成", "..." + raw,
                   '{"tool_denied":true,' + raw[1:], json.dumps(dict(self.review, unexpected=True))]
        for field in self.review:
            invalid.append(json.dumps({k: v for k, v in self.review.items() if k != field}))
        for text in invalid:
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.validate(text)

    def test_types_evidence_and_findings_fail_closed(self):
        for updates in ({"tool_denied": True}, {"tool_denied": 0}, {"context_complete": False},
                        {"context_complete": 1}, {"risk": "none"}, {"decision": "ok"},
                        {"candidate_key": "stale"}, {"base_sha": "wrong"}, {"head_sha": "wrong"},
                        {"decision": "changes"}, {"findings": [" "]}, {"findings": [1]},
                        {"findings": "a"}, {"findings": [None]}, {"findings": None}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.validate(json.dumps(dict(self.review, **updates)))

    def test_output_cannot_bypass_cross_family_check(self):
        for coder, reviewer in (("AGY", "gemini"), ("GPT", "openai"), ("claude", "Anthropic"),
                                ("", "codex"), ("custom", "CUSTOM")):
            with self.subTest(coder=coder, reviewer=reviewer), self.assertRaises(ValueError):
                self.validate(json.dumps(self.review), coder, reviewer)


if __name__ == "__main__":
    unittest.main()
