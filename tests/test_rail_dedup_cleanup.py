"""Regression contracts for shared Rail helpers and bounded readers."""

from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from contextrail import Scope, Selection, Store, Target
from contextrail import error_history, models, navigation, note_consolidation, personal_profile
from contextrail import read_heat, recovery, source_events, workscene
from contextrail.errors import BudgetExceeded, InvalidRequest


class HelperTests(unittest.TestCase):
    def test_shared_symbols(self):
        self.assertIs(source_events.canonical, models.canonical)
        self.assertIs(note_consolidation._json, models.canonical)
        self.assertIs(error_history.ensure, workscene.ensure)
        self.assertIs(error_history.ErrorHistory.ensure, workscene.WorkScene.ensure)
        self.assertIs(note_consolidation._scope, personal_profile._scope)
        self.assertIs(note_consolidation._bounded_text, personal_profile._bounded_text)
        self.assertIs(navigation.TaskNavigation.__init__, recovery.Recovery.__init__)

    def test_cold_import_orders(self):
        names = "source_events models error_history workscene note_consolidation personal_profile navigation recovery read_heat"
        code = """
from importlib import import_module
import sys
for name in sys.argv[1:]:
    import_module('contextrail.' + name)
from contextrail import source_events, note_consolidation, personal_profile
assert source_events.canonical({'b': 2, 'a': 1}) == '{"a":1,"b":2}'
assert note_consolidation._scope('root/') == personal_profile._scope('root')
"""
        for order in (names.split(), names.split()[::-1]):
            with self.subTest(first=order[0]):
                subprocess.run([sys.executable, "-B", "-c", code, *order],
                               cwd=Path(__file__).resolve().parents[1], check=True, timeout=30)

    def test_note_and_profile_limits(self):
        self.assertEqual(note_consolidation._json({"z": 2, "a": "界"}), '{"a":"界","z":2}')
        self.assertEqual(note_consolidation._scope("root\\dir/"), "root/dir")
        self.assertEqual(note_consolidation._text("界" * 512, "id"), "界" * 512)
        self.assertEqual(personal_profile._text(" 界 ", "id", 5), "界")
        with self.assertRaises(ValueError):
            personal_profile._text("界", "id", 2)
        for module in (note_consolidation, personal_profile):
            with self.assertRaises(ValueError):
                module._text("a\x7fb", "id", 10)
        for dump in (note_consolidation._json, source_events.canonical):
            with self.assertRaises(ValueError):
                dump(float("nan"))

    def test_profile_newest_local_value_and_revocation(self):
        scope = str(Path.cwd())
        notes = []
        memory = SimpleNamespace(notes=lambda: notes, lock=nullcontext())
        runtime = SimpleNamespace(retained_event=lambda note: note["event"], date_value=int)
        for when, workspace, quote in ((2, scope, "local"), (3, "global", "default"), (1, scope, "old")):
            claim = dict(source="user", kind="preference", authority=True, scope=workspace,
                         profile_scope="global" if workspace == "global" else "project",
                         subject="Style", quote=quote)
            notes.append(dict(status="accepted", permalink=quote,
                              event=(quote, dict(claims=[claim], recorded_at=str(when)))))
        with patch.dict(sys.modules, memory_runtime=runtime, capture_sanitizer=source_events):
            entry, = personal_profile.personal_profile(memory, scope=scope)["entries"]
            self.assertEqual((entry["value"], entry["scope"]), ("local", "project"))
            notes[0]["event"][1]["claims"][0]["profile_action"] = "revoke"
            report = personal_profile.personal_profile(memory, scope=scope)
            self.assertEqual(report["entries"], [])
            self.assertEqual(report["withheld"]["revoked"], 1)

    def test_consolidation_keeps_counts_beyond_preview(self):
        notes = [dict(permalink=name, path=name, title=name, status="accepted", version=name,
                      ref={}, relations=[], text="shared\n" + (name + "\n") * 30)
                 for name in ("first", "second")]
        group = note_consolidation._candidate(notes, "project")
        self.assertEqual(group["shared_lines"], 1)
        for member in group["members"]:
            self.assertEqual((member["difference_lines"], member["omitted_difference_lines"]), (30, 6))
            self.assertEqual([row["line"] for row in member["differences"]], list(range(2, 26)))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", clock=lambda: 1700000000)
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "project", "branch", "task")
        self.lease = self.store.create_task(self.scope, Target("owner", "host", "external"),
                                            "Resume work", allowed_providers=("host",))
        self.ref = self.store.put(self.scope, self.lease, "input", b"check", expected_revision=0)

    def test_conflict_page_counts_replays_and_truncation(self):
        db = self.store.db
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, source TEXT, payload TEXT)")
        db.executescript(source_events.SCHEMA)
        event = source_events.source_identity("native", "root", "session", "turn", "file", 0)
        with self.store.transaction():
            for index in [*range(12), 11]:
                source_events.admit_event(db, event, {"final": str(index), "offset": index},
                                          "file", container=True)
        report = source_events.identity_status(db, event_id=event["id"])
        entry, = report["entries"]
        self.assertEqual((report["total"], report["conflicts_total"], entry["conflict_count"]), (1, 11, 11))
        self.assertTrue(entry["conflicts_truncated"])
        self.assertEqual([c["source_offset"] for c in entry["conflicts"]], list(range(11, 1, -1)))
        self.assertEqual(entry["conflicts"][0]["fields"], ["final"])
        with self.assertRaises(ValueError):
            source_events.identity_status(db, offset=-1)

    def test_repair_replay_and_scene_projection(self):
        history = error_history.ErrorHistory(self.store, self.scope, self.lease, Path.cwd())
        for _ in range(2):
            history.observe("session", "build", "exec_command", {"argv": ["build"]},
                            {"output": {"exit_code": 1, "stderr": "SyntaxError"}}, (self.ref,), status="failed")
        case, = error_history.read(self.store, self.scope)["entries"]
        self.assertEqual(case["sources"], [asdict(self.ref)])
        history.attempt(case["id"], "fix", "repair", "edit", "check", self.ref)
        history.observe("session", "check", "exec_command", {}, {"output": {"exit_code": 0}},
                        (self.ref,), status="succeeded")
        verified, = error_history.read(self.store, self.scope)["entries"]
        self.assertEqual(verified["attempts"][0]["status"], "verification_passed")
        scene = history.scene.read(query="FIX", category="repair_verification")
        self.assertEqual(scene["total"], 1)
        self.assertEqual(scene["entries"][0]["payload"]["attempt"], "fix")
        from contextrail.store import CORE_SCHEMA_VERSION
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], CORE_SCHEMA_VERSION)
        for module in (error_history, workscene):
            with self.assertRaises(BudgetExceeded):
                module.read(self.store, self.scope, budget=1)

    def test_heat_counts_once_per_batch_and_bounds_history(self):
        snapshot = self.store.snapshot(self.scope, self.lease, (Selection(self.ref),))
        read = {"ref": asdict(self.ref), "readback_bytes": 5}
        with patch.object(read_heat, "RECEIPT_LIMIT", 2):
            for count in (1, 2, 3):
                self.store._event(self.scope, "telemetry.tool", status="succeeded",
                                  tool="context.batch", delivered_reads=[read, read])
                report = read_heat.read_heat(self.store, self.scope, snapshot)
                self.assertEqual(report["basis"]["older_receipts_omitted"], count > 2)
                self.assertEqual(report["basis"]["receipts_inspected"], min(count, 2))
                entry, = report["entries"]
                self.assertEqual((entry["observed_reads"], entry["score"]), (min(count, 2), min(count, 2)))

    def test_ranked_pages_preserve_totals_and_order(self):
        refs = [self.store.put(self.scope, self.lease, name, b"text", expected_revision=0)
                for name in ("c", "b", "a")]
        snapshot = self.store.snapshot(self.scope, self.lease, tuple(Selection(ref) for ref in refs))
        for offset, name in enumerate(("a", "b", "c")):
            page = read_heat.read_heat(self.store, self.scope, snapshot, offset=offset, limit=1)
            self.assertEqual(page["total"], 3)
            self.assertEqual(page["next_offset"], offset + 1 if offset < 2 else None)
            self.assertEqual(page["entries"][0]["ref"]["name"], name)

    def test_checkpoint_and_candidate_pages(self):
        config = SimpleNamespace(scope=self.scope, workspace=Path.cwd(), store=":memory:",
                                 config=None, defaults=None)
        nav = navigation.TaskNavigation(self.store, config, "owner")
        resume = recovery.Recovery(self.store, config, "owner")
        first, second = (self.store.snapshot(self.scope, self.lease, ()) for _ in range(2))
        page = nav.checkpoints(limit=1)
        self.assertEqual((page["total"], page["entries"][0]["snapshot"], page["next_offset"]), (2, second, 1))
        self.assertEqual(resume.candidates(snapshot=first, limit=1)["status"], "selection_outside_page")
        self.assertEqual(resume.candidates(snapshot=first, offset=1)["selected"]["snapshot"], first)
        identity = dict(client="codex", native_session="native")
        for binding in ("a", "b"):
            resume.bind(first, self.store.task(self.scope)["version"], self.lease, binding_id=binding, **identity)
        matched = resume.candidates(snapshot=first, **identity)
        self.assertEqual(matched["filter_total"], 1)
        self.assertEqual([b["binding_id"] for b in matched["selected"]["native_bindings"]], ["b", "a"])
        missing = resume.candidates(version=999, limit=1, **identity)
        self.assertEqual((missing["status"], missing["filter_total"], missing["total"]), ("not_found", 0, 2))
        self.assertIsNone(missing["selected"])
        self.assertFalse(missing["candidates"][0]["matches_requested_identity"])
        for reader in (nav.checkpoints, resume.candidates):
            with self.assertRaises(InvalidRequest):
                reader(limit=101)
