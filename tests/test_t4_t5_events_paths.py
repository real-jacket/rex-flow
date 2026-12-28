"""Reservations, dependencies, and acceptance gates on isolated local data."""

import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rex_flow import config, gates
from rex_flow.db import Database, wait_events
from rex_flow.git_ops import changed_entries, git


CONFIG = {
    "shared_resources": ["project.yml", "Project.xcodeproj/project.pbxproj", "App/Schema.swift"],
    "ui_watch_paths": ["AIFinanceApp/Features/", "AIFinanceApp/DesignSystem/",
                       "AIFinanceApp/App/ContentView.swift", "web/", "designs/", "DESIGN.md"],
    "design_spec_paths": ["designs/", "DESIGN.md"],
}


class LocalCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()


class EventTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, REX_FLOW_STATE_DIR=str(self.root / "state"),
                                     REX_FLOW_ROLE="human", TMPDIR=str(self.root)))
        os.environ.pop("REX_FLOW_ATTEMPT_TOKEN", None)
        git(self.repo, "init", "-qb", "main")
        config.init_project(self.repo)
        self.db = self.enterContext(Database(self.repo))

    def test_commit_between_initial_query_and_sleep_is_not_lost(self):
        self.db.add("已读")
        after = self.db.wait_events()[-1]["seq"]
        with Database(self.repo) as producer:
            def publish(_seconds):
                producer.add("等待期间")
                producer.add("下一条")
            with patch("rex_flow.db.time.sleep", side_effect=publish) as sleep:
                rows = wait_events(self.db.project_id, after, 3)
                sleep.assert_called_once()
        self.assertEqual([r["payload"]["title"] for r in rows], ["等待期间", "下一条"])
        with patch("rex_flow.db.time.sleep", side_effect=AssertionError("已有事件应立即返回")):
            self.assertEqual(self.db.wait_events(after, 30), rows)
            self.assertEqual(wait_events(self.db.project_id, rows[-1]["seq"], 0), [])

    def test_cursor_replays_unacknowledged_events_across_disconnects(self):
        for title in ("一", "二", "三"):
            self.db.add(title)
        events = self.db.wait_events()
        first, second, third = [row["seq"] for row in events]
        with Database(self.repo) as reader:
            reader.acknowledge("lead", first)
            self.assertEqual(reader.wait_events(reader.cursor("lead")), events[1:])
        with Database(self.repo) as reader:
            self.assertEqual(reader.wait_events(reader.cursor("lead")), events[1:])
            reader.acknowledge("lead", second)
            reader.acknowledge("lead", first)
            with self.assertRaises(ValueError):
                reader.acknowledge("lead", third + 1)
        self.assertEqual(self.db.cursor("lead"), second)
        self.assertEqual(self.db.wait_events(self.db.cursor("lead")), events[2:])
        self.assertEqual(self.db.cursor("independent"), 0)

    def test_event_pages_and_invalid_timeouts(self):
        with self.db.transaction():
            for i in range(503):
                self.db._event(None, "sample", index=i)
        page = self.db.wait_events()
        self.assertEqual(len(page), 500)
        rest = self.db.wait_events(page[-1]["seq"])
        self.assertEqual([r["payload"]["index"] for r in page + rest], list(range(503)))
        for seq, timeout in ((-1, 0), (0, -1), (0, float("inf")), (0, float("nan"))):
            with self.subTest(seq=seq, timeout=timeout), self.assertRaises(ValueError):
                self.db.wait_events(seq, timeout)


class ReservationTests(LocalCase):
    def test_relative_paths_reject_parent_escape_metadata_and_dangling_links(self):
        (self.repo / "inside").symlink_to("src")
        (self.repo / "outside").symlink_to(self.root / "missing")
        (self.repo / "internal").symlink_to(".git")
        for path in ("", ".", "..", "dir/../safe", "/tmp", ".Git/refs", "internal/x", "outside/x"):
            with self.subTest(path=path), self.assertRaises(gates.GateError):
                gates.normalize_path(self.repo, path)
        self.assertEqual(["src/p"], gates.normalize_paths(self.repo, ["src//p", "inside/p", "./src/p"]))

    def test_components_not_string_prefixes_and_undeclared_exclusive(self):
        self.assertFalse(gates.paths_overlap("Budget/", "BudgetEdit/View"))
        self.assertTrue(gates.paths_overlap("Budget/View", "budget/"))
        self.assertTrue(gates.paths_overlap("caf\u00e9", "cafe\u0301/price"))
        self.assertTrue(gates.reservations_conflict([], [], ["App/Model"], []))
        self.assertTrue(gates.reservations_conflict(["App/Model"], [], [], []))
        self.assertFalse(gates.reservations_conflict(["App/Model"], [], ["App/UI"], []))
        self.assertTrue(gates.reservations_conflict(["App"], [], ["App/UI"], []))

    def test_shared_project_resource_contends_across_different_modules(self):
        config = {**CONFIG, "resource_triggers": {"xcode_project": [".swift"], "bundle": [".css"]}}
        locks = gates.shared_resources_for([("M", "project.yml")], config)
        self.assertEqual({"xcode_project"}, locks)
        for status in ("A", "D", "R"):
            added = gates.shared_resources_for([(status, "Other/File.swift")], config)
            self.assertTrue(gates.reservations_conflict(["project.yml"], locks, ["Other"], added))
        self.assertEqual(locks, gates.shared_resources_for([("M", "Project.xcodeproj/project.pbxproj")], config))
        self.assertEqual(set(), gates.shared_resources_for([("M", "App/F.swift")], config))
        self.assertEqual({"App/Schema.swift"}, gates.shared_resources_for([("M", "App/Schema.swift")], config))
        self.assertEqual({"bundle"}, gates.shared_resources_for([("D", "Style/main.css")], config))
        with self.assertRaisesRegex(gates.GateError, "scope_violation"):
            gates.validate_scope(self.repo, [("A", "App/F.swift")], ["App"], [], config)
        gates.validate_scope(self.repo, [("A", "App/F.swift")], ["App"], locks, config)

    def test_real_rename_requires_both_paths_even_with_resource_reserved(self):
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        old, new = "App/A file.swift", "Other/B\nfile.swift"
        (self.repo / "App").mkdir()
        (self.repo / "Other").mkdir()
        (self.repo / old).write_text("let a = 1\n")
        git(self.repo, "add", old)
        git(self.repo, "commit", "-m", "base")
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "mv", old, new)
        git(self.repo, "commit", "-m", "move")
        entries = changed_entries(self.repo, base, git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual([("R", old), ("R", new)], entries)
        for path in ("Other", "App"):
            with self.subTest(path=path), self.assertRaisesRegex(gates.GateError, "scope_violation"):
                gates.validate_scope(self.repo, entries, [path], ["xcode_project"], CONFIG)
        gates.validate_scope(self.repo, entries, ["Other", "App"], ["xcode_project"], CONFIG)

    def test_symlink_cannot_broaden_scope(self):
        (self.repo / "Allowed").mkdir()
        (self.repo / "Allowed/link").symlink_to("../Other")
        with self.assertRaisesRegex(gates.GateError, "scope_violation"):
            gates.validate_scope(self.repo, [("M", "Allowed/link/view")], ["Allowed"], [], CONFIG)


class DependencyTests(unittest.TestCase):
    def test_missing_dependency_self_cycle_and_indirect_cycle(self):
        for graph in ({"a": ["b"]}, {"a": ["a"]}, {"a": ["b"], "b": ["c"], "c": ["a"]}):
            with self.subTest(graph=graph), self.assertRaises(gates.GateError):
                gates.validate_dependencies(graph)

    def test_cancel_propagates_to_all_and_only_downstream_tasks(self):
        graph = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"], "e": [], "f": ["e", "d"]}
        gates.validate_dependencies(graph)
        self.assertEqual({"b", "c", "d", "f"}, gates.cancelled_dependents(graph, "a"))
        self.assertEqual(set(), gates.cancelled_dependents(graph, "f"))


class EvidenceTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.candidate = "b" * 64
        self.scenes = []
        for width in (375, 402, 440):
            for appearance in ("light", "dark"):
                path = f"{width}-{appearance}.png"
                data = path.encode()
                (self.root / path).write_bytes(data)
                self.scenes.append({"platform": "ios", "width": width, "appearance": appearance,
                                    "path": path, "sha256": hashlib.sha256(data).hexdigest()})
        self.manifest = {"candidate_key": self.candidate, "scenes": self.scenes}

    def test_watch_paths_and_design_approval(self):
        for path in ["AIFinanceApp/Features/Test.swift", "AIFinanceApp/DesignSystem/Kit.swift",
                     "AIFinanceApp/App/ContentView.swift"]:
            self.assertEqual({"ios"}, gates.ui_scopes([path], CONFIG))
        self.assertEqual(set(), gates.ui_scopes(["web2/page.ts", "DESIGN.md.bak"], CONFIG))
        scopes = gates.ui_scopes(["web/src/x.ts", "designs/app-v8/styles.css", "DESIGN.md"], CONFIG)
        self.assertEqual({"web", "v8", "design_spec"}, scopes)
        for approval in ("", " ", None):
            with self.assertRaises(gates.GateError):
                gates.require_design_approval(scopes, approval)
        gates.require_design_approval(scopes, "proposal-2")
        gates.require_design_approval({"ios", "web"}, None)

    def test_design_alias_retains_gate_when_only_the_target_is_edited(self):
        (self.repo / "DESIGN.md").symlink_to("docs/spec.md")
        for name in ("DESIGN.md", "docs/spec.md"):
            paths = gates.normalize_paths(self.repo, [name])
            self.assertEqual(gates.ui_scopes(paths, CONFIG, repo=self.repo), {"design_spec"})
        (self.repo / "designs").symlink_to(self.root / "external")
        with self.assertRaises(gates.GateError):
            gates.ui_scopes(["external/page"], CONFIG, repo=self.repo)

    def test_every_artifact_is_reread_and_candidate_is_bound(self):
        digest = gates.validate_evidence(self.manifest, self.candidate, {"ios"}, self.root)
        self.assertEqual(64, len(digest))
        reordered = dict(reversed(self.manifest.items()))
        self.assertEqual(digest, gates.validate_evidence(reordered, self.candidate, {"ios"}, self.root))
        with self.assertRaises(gates.GateError):
            gates.validate_evidence(self.manifest, "a" * 64, {"ios"}, self.root)
        (self.root / self.scenes[0]["path"]).write_bytes(b"changed")
        with self.assertRaises(gates.GateError):
            gates.validate_evidence(self.manifest, self.candidate, {"ios"}, self.root)

    def test_missing_duplicate_reused_and_malformed_scenes(self):
        first = self.scenes[0]
        invalid = [
            self.scenes[:-1], self.scenes + [first],
            [dict(first, width=402), *self.scenes[1:]],
            [dict(first, page="different"), *self.scenes[1:]],
            [dict(first, path="missing"), *self.scenes[1:]],
            [dict(first, path=self.scenes[1]["path"], sha256=self.scenes[1]["sha256"]), *self.scenes[1:]],
        ]
        for scenes in invalid:
            with self.subTest(scenes=scenes), self.assertRaises(gates.GateError):
                gates.validate_evidence(dict(self.manifest, scenes=scenes), self.candidate, {"ios"}, self.root)

    def test_mixed_platforms_and_external_evidence_link(self):
        with self.assertRaises(gates.GateError):
            gates.validate_evidence(self.manifest, self.candidate, {"ios", "web"}, self.root)
        web = self.root / "web.png"
        web.write_bytes(b"web")
        self.scenes.append({"platform": "web", "path": web.name, "sha256": hashlib.sha256(b"web").hexdigest()})
        gates.validate_evidence(self.manifest, self.candidate, {"ios", "web"}, self.root)
        (self.repo / "web.png").symlink_to(web)
        with self.assertRaises(gates.GateError):
            gates.validate_evidence(dict(self.manifest, scenes=self.scenes[-1:]), self.candidate, {"web"}, self.repo)
