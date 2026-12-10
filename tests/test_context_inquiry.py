import tempfile
import unittest
from pathlib import Path

from contextrail import Scope, Store, Target
from contextrail.host import ContextTools


class HistoricalDecision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "rail.sqlite")
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "project", "workspace", "task")
        self.lease = self.store.create_task(
            self.scope,
            Target("reader", "host", "external"),
            "recover decisions",
            allowed_providers=("host",),
        )
        self.tools = ContextTools(self.store, self.scope, "reader")
        self.put("readme", "Rail currently retrieves context.")
        self.put("decision", "The founders selected Bridge for organization rules.")

    def put(self, name, value, rev=0):
        self.store.put(
            self.scope, self.lease, name, value.encode(), expected_revision=rev
        )

    def run_question(self):
        def decide(stage, data):
            if stage == "expand":
                return {
                    "facts": ["founding charter"] if "founders" in data["text"] else [],
                    "phrases": [],
                    "summary": "",
                    "events": [],
                }
            if stage == "plan":
                return {
                    "queries": ["Rail"] if not data["round"] else ["founding charter"]
                }
            keep = [
                i
                for i, item in enumerate(data["evidence"])
                if "founders" in item["preview"]
            ]
            if stage == "reflect":
                return {"keep": keep, "gap": "original decision"}
            return {
                "sufficient": bool(keep),
                "gap": "original decision" if not keep else "",
            }

        self.tools.inquiry_model = decide
        return self.tools.call(
            "context.query",
            {
                "question": "Which project was originally intended for organizational rules?"
            },
        )

    def test_historical_intent_needs_original_decision(self):
        packet = self.run_question()
        self.assertEqual(packet["status"], "sufficient")
        self.assertEqual(packet["rounds"], 2)
        self.assertEqual(
            [hit["ref"]["name"] for hit in packet["evidence"]], ["decision"]
        )
        self.put("decision", "Purpose remains undecided.", 1)
        packet = self.run_question()
        self.assertEqual(packet["status"], "insufficient")
        self.assertEqual(packet["evidence"], [])

    def test_source_replaced_while_judging_is_not_delivered(self):
        changed = False

        def decide(stage, data):
            nonlocal changed
            if stage == "expand":
                return {"facts": [], "events": []}
            if stage == "plan":
                return {"queries": ["founders"]}
            if stage == "reflect":
                return {"keep": list(range(len(data["evidence"]))), "gap": ""}
            if not changed:
                changed = True
                self.put("decision", "Withdrawn.", 1)
            return {"sufficient": True}

        self.tools.inquiry_model = decide
        packet = self.tools.call("context.query", {"question": "Who selected Bridge?"})
        self.assertEqual(packet["status"], "insufficient")
        self.assertEqual(packet["evidence"], [])

    def test_expanded_key_returns_the_supporting_passage_at_its_byte_offset(self):
        fact = "The March council selected Bridge as its charter keeper."
        prefix = "工程资料。" * 180
        self.put("minutes", prefix + fact)

        def decide(stage, data):
            if stage == "expand":
                return {"facts": ["founding mandate"] if fact in data["text"] else []}
            if stage == "excerpt":
                return {"quote": fact}
            if stage == "plan":
                return {"queries": ["founding mandate"]}
            selected = [
                i for i, h in enumerate(data["evidence"]) if fact in h["preview"]
            ]
            if stage == "reflect":
                return {"keep": selected}
            return {"sufficient": bool(selected)}

        self.tools.inquiry_model = decide
        packet = self.tools.call(
            "context.query", {"question": "What was the founding mandate?"}
        )
        self.assertEqual(packet["status"], "sufficient")
        hit = packet["evidence"][0]
        self.assertEqual(hit["ref"]["start"], len(prefix.encode()))
        self.assertEqual(hit["preview"], fact)
