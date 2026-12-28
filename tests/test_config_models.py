"""Stage A API checks. Every Git and config fixture lives under rex-flow."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow.config import (
    init_project, load_config, project_dir, project_id, save_config, state_root,
)
from rex_flow.git_ops import create_worktree, git, normalize_common_dir
from rex_flow.models import (
    CandidateKey, STATES, TERMINAL_STATES, TRANSITIONS, authorize,
    compute_candidate_key, digest, role_from_env, validate_transition,
)


class ModelTests(unittest.TestCase):
    def test_state_table_and_recovery_edges(self):
        self.assertEqual(set(TRANSITIONS), STATES)
        self.assertEqual(len(STATES), 17)
        self.assertEqual(TERMINAL_STATES, {"failed", "merged", "cancelled"})
        for state, targets in TRANSITIONS.items():
            self.assertTrue(targets <= STATES)
            self.assertNotIn(state, targets)
            if state in TERMINAL_STATES:
                self.assertFalse(targets)
        flow = "queued coding checking preparing reviewing verify_queued verifying " \
               "awaiting_acceptance ready_to_merge merging merged"
        path = flow.split()
        for old, new in zip(path, path[1:]):
            validate_transition(old, new)
        for old, new in [("merging", "ready_to_merge"), ("queued", "cancelling"),
                         ("reviewing", "fixing"), ("preparing", "blocked"),
                         ("coding", "stalled"), ("verifying", "ready_to_merge")]:
            validate_transition(old, new)
        for old, new in [("queued", "merged"), ("reviewing", "ready_to_merge"),
                         ("merging", "cancelling"), ("unknown", "failed"),
                         ("cancelled", "coding"), ("coding", "unknown")]:
            with self.assertRaises(ValueError):
                validate_transition(old, new)

    def test_candidate_binds_every_field_and_hashes_canonical_utf8(self):
        key = CandidateKey("项目", "T-001", "refs/heads/main", "a" * 40, "b" * 40,
                           "c" * 64, "v1", "ff-only")
        data = asdict(key)
        raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        expected = hashlib.sha256(raw.encode()).hexdigest()
        self.assertEqual(compute_candidate_key(key), expected)
        self.assertEqual(digest(dict(reversed(data.items()))), expected)
        for field, value in data.items():
            self.assertNotEqual(compute_candidate_key(replace(key, **{field: value + "2"})), expected)
        with self.assertRaises(FrozenInstanceError):
            key.task_id = "T-002"
        with self.assertRaises(ValueError):
            digest({"x": float("nan")})

    def test_role_matrix_and_invalid_token_combinations(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(authorize("merge"), "human")
            with self.assertRaises(PermissionError):
                authorize("unknown")
            os.environ["REX_FLOW_ATTEMPT_TOKEN"] = "only-for-this-attempt"
            for role in (None, "human", "unknown", ""):
                if role is not None:
                    os.environ["REX_FLOW_ROLE"] = role
                with self.assertRaises(PermissionError):
                    role_from_env()
            for role in ("lead", "coder", "reviewer", "verifier"):
                os.environ["REX_FLOW_ROLE"] = role
                self.assertEqual(authorize("status"), role)
                commands = ["merge", "accept-ui", "approve-design", "cancel", "init", "config-set"]
                if role == "lead":
                    self.assertEqual(authorize("request-merge"), "lead")
                    self.assertEqual(authorize("add"), "lead")
                else:
                    commands.extend(["add", "request-merge"])
                for command in commands:
                    with self.assertRaises(PermissionError):
                        authorize(command)
            for token in ("", " ", "a\nb", None):
                if token is None:
                    os.environ.pop("REX_FLOW_ATTEMPT_TOKEN")
                else:
                    os.environ["REX_FLOW_ATTEMPT_TOKEN"] = token
                with self.assertRaises(PermissionError):
                    role_from_env()


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT, prefix=".config-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.enterContext(patch.dict(os.environ, {
            "PATH": os.environ["PATH"], "HOME": tmp.name, "TMPDIR": tmp.name,
            "REX_FLOW_STATE_DIR": str(self.state),
        }, clear=True))
        self.repo = self.root / "项目"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / ".rex-flow.json").write_text('{"verify_cmd":["false"],"role":"human"}')
        git(self.repo, "add", ".rex-flow.json")
        git(self.repo, "commit", "-qm", "fixture")

    def worktree(self):
        return create_worktree(self.repo, self.root / "任务", "flow/task", git(self.repo, "rev-parse", "HEAD"))

    def test_shared_registration_ignores_in_tree_policy(self):
        work = self.worktree()
        expected = hashlib.sha256(os.fsencode(normalize_common_dir(work))).hexdigest()[:12]
        self.assertEqual(project_id(work), project_id(self.repo))
        self.assertIn(expected, project_id(work))
        config = init_project(work)
        self.assertEqual(config["main_repo"], str(self.repo))
        self.assertEqual(config["target_ref"], "refs/heads/main")
        self.assertEqual(config["verify_cmd"], [])
        self.assertNotIn("role", config)
        self.assertEqual(project_dir(work), self.state / config["project_id"])
        self.assertEqual(init_project(self.repo), config)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(work, "status", "--porcelain"), "")

    def test_competing_registrations_share_one_configuration(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            configs = list(pool.map(lambda branch: init_project(self.repo, branch),
                                    ("main", "release", "staging", "dev")))
        saved = load_config(self.repo)
        self.assertEqual(configs, [saved] * len(configs))
        directory = project_dir(self.repo)
        self.assertEqual(directory.stat().st_mode & 0o077, 0)
        self.assertEqual((directory / "config.json").stat().st_mode & 0o077, 0)

    def test_reject_override_inside_checkout_or_linked_tree_before_creating_files(self):
        work = self.worktree()
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        for root in (self.repo, work, alias):
            path = root / "unsafe"
            os.environ["REX_FLOW_STATE_DIR"] = str(path)
            with self.assertRaises(ValueError):
                init_project(self.repo)
            self.assertFalse(path.exists())
        redirected = self.repo / "redirected-state"
        redirected.symlink_to(self.state)
        for path in ("./local", str(redirected)):
            os.environ["REX_FLOW_STATE_DIR"] = path
            with self.assertRaises(ValueError):
                init_project(self.repo)
        self.assertFalse(self.state.exists())
        os.environ.pop("REX_FLOW_STATE_DIR")
        self.assertEqual(state_root(), self.root / ".local/state/rex-flow")
        self.assertFalse(state_root().exists())

    def test_refuse_state_or_config_redirection(self):
        cfg = init_project(self.repo)
        directory = self.state / cfg["project_id"]
        path = directory / "config.json"
        path.unlink()
        path.symlink_to(self.repo / ".rex-flow.json")
        with self.assertRaises(ValueError):
            load_config(self.repo)
        with self.assertRaises(ValueError):
            save_config(self.repo, cfg)
        path.unlink()
        (directory / "state.db").symlink_to(self.repo / "state.db")
        with self.assertRaises(ValueError):
            init_project(self.repo)
        self.assertFalse((self.repo / "state.db").exists())

    def test_only_human_can_save_and_changed_policy_invalidates_version(self):
        original = init_project(self.repo)
        new = dict(original, verify_cmd=["python3", "-m", "unittest"])
        for role in ("lead", "coder", "reviewer", "verifier", "human"):
            with patch.dict(os.environ, REX_FLOW_ROLE=role, REX_FLOW_ATTEMPT_TOKEN="worker"):
                with self.assertRaises(PermissionError):
                    save_config(self.repo, new)
                with self.assertRaises(PermissionError):
                    init_project(self.repo)
        self.assertEqual(load_config(self.repo), original)
        save_config(self.repo, new)
        saved = load_config(self.repo)
        self.assertEqual(saved["verify_cmd"], new["verify_cmd"])
        self.assertNotEqual(saved["gate_version"], original["gate_version"])
        self.assertEqual(init_project(self.repo), saved)
        save_config(self.repo, saved)
        self.assertEqual(load_config(self.repo), saved)
        # Even a direct edit of the trusted file cannot silently reuse old K.
        path = project_dir(self.repo) / "config.json"
        path.write_text(json.dumps(dict(saved, ui_watch_paths=["new/"])))
        self.assertNotEqual(load_config(self.repo)["gate_version"], saved["gate_version"])

    def test_reject_retargeting_and_malformed_policy(self):
        config = init_project(self.repo)
        for fields in ({"main_repo": str(self.root)}, {"project_id": "other"},
                       {"merge_strategy": "no-ff"}, {"target_ref": "refs/remotes/main"},
                       {"target_ref": "refs/heads/../bad"}, {"verify_cmd": "sh -c ..."}):
            with self.assertRaises(ValueError):
                save_config(self.repo, dict(config, **fields))
        self.assertEqual(load_config(self.repo), config)
