"""Inquiry deadlines and maximum response size over a real task database."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from contextrail import Scope, Store, Target
from contextrail.host import ContextTools
from contextrail.models import canonical


class InquiryLimits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "task.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "project", "main", "audit")
        self.lease = self.store.create_task(self.scope, Target("reader", "host", "local"),
                                            "Trace decisions", allowed_providers=("host",))
        self.tools = ContextTools(self.store, self.scope, "reader")

    def ask(self, **options):
        return self.tools.call("context.query", {"question":"Which proposal?", **options})

    def test_locked_index_and_locked_cost_receipt_respect_the_request_deadline(self):
        self.store.db.execute("PRAGMA busy_timeout=600")
        self.tools.inquiry_model = lambda stage, data: {"queries": []}
        for source, attempts in (("task", 0), ("events", 1)):
            with self.subTest(source=source), closing(sqlite3.connect(self.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                start = time.monotonic()
                try:
                    result = self.ask(sources=[source], deadline_ms=20)
                except sqlite3.Error as exc:
                    self.fail(f"Reader lost its bounded response under contention: {exc}")
                self.assertLess(time.monotonic() - start, 0.35)
                self.assertEqual(result["status"], "insufficient")
                self.assertTrue(result["storage_busy"])
                self.assertEqual(result["model_calls"], attempts)
                self.assertEqual(result.get("unrecorded_model_calls", 0), attempts)
                self.assertEqual(self.store.db.execute("PRAGMA busy_timeout").fetchone()[0], 600)
        self.assertEqual(self.ask(sources=["task"])["model_calls"], 1)

    def test_failed_next_reflection_cannot_enlarge_a_previous_verdict(self):
        self.store.put(self.scope, self.lease, "minutes", b"Council chose cedar.", expected_revision=0)
        original = "2025-01-01"
        def decide(stage, data):
            if stage == "expand":
                return {"events":[{"description":"charter","date":original}] + [
                    {"description":"motion","date":f"2025-03-{day:02}T00:00:00+00:00"}
                    for day in range(1,32)]}
            if stage == "plan":
                return {"queries":["charter" if data["round"] == 0 else "motion"]}
            if stage == "reflect":
                return {"keep":[0]} if len(data["evidence"][0]["time"]["dates"]) == 1 else {"keep":False}
            return {"sufficient":False}
        self.tools.inquiry_model = decide
        result = self.ask(sources=["task"], rounds=2, budget=2048)
        self.assertEqual(result["rounds"], 2)
        self.assertLessEqual(len(canonical(result).encode()), 2048)
        self.assertEqual(result["evidence"][0]["time"]["dates"], [original])

    def test_json_escape_expansion_cannot_displace_reviewed_evidence(self):
        self.store.put(self.scope, self.lease, "minutes", b"Council chose cedar.", expected_revision=0)
        replies = {"expand":{"facts":["proposal"]},"plan":{"queries":["proposal"]},
                   "reflect":{"keep":[0]},"judge":{"sufficient":False, "gap":"\x01" * 256}}
        self.tools.inquiry_model = lambda stage, data: replies[stage]
        result = self.ask(sources=["task"], rounds=1, budget=2048)
        self.assertLessEqual(len(canonical(result).encode()), 2048)
        self.assertEqual(result["evidence"][0]["ref"]["name"], "minutes")
        self.assertTrue(result["gap_truncated"])
