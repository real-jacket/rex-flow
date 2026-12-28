"""Rex --shell=none fallback lookup, with no installed Agent or live user data."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import wrapper


class TrustedPathTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".path-")))
        self.home = self.root / "fake home"
        self.home.mkdir()
        self.local = self.home / ".local/bin"
        self.volta = self.home / ".volta/bin"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": "/usr/bin:/bin", "TMPDIR": str(self.root),
            "REX_FLOW_ADMIN_KEY": "admin", "REX_FLOW_ATTEMPT_TOKEN": "old",
            "OPENAI_API_KEY": "upstream", "SSH_AUTH_SOCK": "socket",
        }, clear=True))

    def tool(self, directory, name):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text("#!/bin/sh\nprintf 'fixture'\n")
        path.chmod(0o700)
        return str(path)

    def test_checkout_entrypoint_help_with_minimal_path(self):
        env = {"HOME": str(self.home), "TMPDIR": str(self.root),
               "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([ROOT / "bin/rex-flow", "--help"], cwd=self.root, capture_output=True,
                                text=True, timeout=15, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rex-flow", result.stdout)
        self.assertIn("dispatch", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_minimal_path_locates_user_tools_and_strips_parent_credentials(self):
        codex = self.tool(self.local, "codex")
        agy = self.tool(self.volta, "agy")
        env = wrapper._env("coder", "new", self.root)
        self.assertEqual(env["PATH"].split(":")[:4],
                         ["/usr/bin", "/bin", str(self.local), str(self.volta)])
        self.assertEqual(shutil.which("codex", path=env["PATH"]), codex)
        self.assertEqual(shutil.which("agy", path=env["PATH"]), agy)
        self.assertEqual(env["REX_FLOW_ATTEMPT_TOKEN"], "new")
        self.assertEqual(env["REX_FLOW_ROLE"], "coder")
        for key in ("REX_FLOW_ADMIN_KEY", "OPENAI_API_KEY", "SSH_AUTH_SOCK"):
            self.assertNotIn(key, env)
        with patch.object(wrapper.subprocess, "run") as run:
            wrapper._run(["codex", "brief"], self.root, env, None, interactive=True)
            self.assertEqual(run.call_args.kwargs["executable"], codex)
            self.assertEqual(run.call_args.args[0], ["codex", "brief"])
        self.assertEqual(os.environ["PATH"], "/usr/bin:/bin")

    def test_existing_priority_is_preserved_and_relative_entries_are_excluded(self):
        preferred = self.tool(self.root / "preferred", "codex")
        self.tool(self.local, "codex")
        self.tool(self.volta, "codex")
        os.environ["PATH"] = f":.:{self.root / 'preferred'}:tools:{self.volta}:/usr/bin:/bin:"
        path = wrapper.trusted_path()
        self.assertEqual(shutil.which("codex", path=path), preferred)
        self.assertEqual(path.split(":")[:5],
                         [str(self.root / "preferred"), str(self.volta), "/usr/bin", "/bin", str(self.local)])
        self.assertEqual(path.split(":").count(str(self.volta)), 1)
        self.assertTrue(all(os.path.isabs(item) for item in path.split(":")))

    def test_missing_untrusted_and_redirected_standard_directories_are_not_appended(self):
        self.assertNotIn(str(self.local), wrapper.trusted_path().split(":"))
        self.assertNotIn(str(self.volta), wrapper.trusted_path().split(":"))
        target = self.root / "checkout"
        self.tool(target / "bin", "codex")
        self.local.parent.symlink_to(target)
        self.volta.parent.mkdir()
        self.volta.symlink_to(target / "bin")
        path = wrapper.trusted_path().split(":")
        self.assertNotIn(str(self.local), path)
        self.assertNotIn(str(self.volta), path)
        self.assertNotIn(str(target / "bin"), path)
        self.volta.unlink()
        self.volta.mkdir()
        self.volta.chmod(0o777)
        self.assertNotIn(str(self.volta), wrapper.trusted_path().split(":"))

    def test_preflight_rejects_missing_or_nonexecutable_without_running(self):
        env = wrapper._env("reviewer", "attempt-secret", self.root)
        # A worktree-local program is not a fallback for a missing PATH entry.
        self.tool(self.root, "rex-flow-test-tool")
        (self.root / "not-executable").write_text("no")
        with patch.object(wrapper.subprocess, "run") as run:
            for program in ("rex-flow-test-tool", "./not-executable", "./missing"):
                with self.subTest(program=program), self.assertRaises(wrapper.Blocked) as caught:
                    wrapper._run([program, "argument-secret"], self.root, env, None)
                self.assertNotIn("secret", str(caught.exception))
            run.assert_not_called()

    def test_relative_script_uses_child_working_directory_and_stubs_need_no_binary(self):
        self.tool(self.root / "scripts", "test.sh")
        env = wrapper._env("verifier", "test-token", self.root)
        result = wrapper._run(["./scripts/test.sh"], self.root, env, None)
        self.assertEqual((result.returncode, result.stdout), (0, "fixture"))
        runner = Mock()
        wrapper._run(["absent-test-stub"], self.root, env, runner)
        self.assertEqual(runner.call_args.args[0], ["absent-test-stub"])


if __name__ == "__main__":
    unittest.main()
