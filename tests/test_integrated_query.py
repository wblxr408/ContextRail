"""Use scoped search, historical inquiry and task memory in the same task."""
import tempfile
import unittest
from pathlib import Path

from contextrail import Ref, Scope, Store, Target
from contextrail.evidence_memory import consolidate
from contextrail.host import ContextTools


class IntegratedQuery(unittest.TestCase):
    def test_original_evidence_across_reader_modes(self):
        with tempfile.TemporaryDirectory() as directory, Store(Path(directory) / "rail.db") as store:
            scope = Scope("local", "project", "branch", "task")
            owner = store.create_task(scope, Target("reader", "host", "external"), "recover decision", allowed_providers=("host",))
            quote = "The council selected Cedar as its archive."
            store.put(scope, owner, "minutes", quote.encode(), expected_revision=0)
            store.add_task_state(scope, owner, kind="decision", text=quote, sources=(Ref("minutes", 1),))
            consolidate(store, scope, owner)
            tools = ContextTools(store, scope, "reader")
            def decide(stage, data):
                if stage == "expand":
                    return {"facts": [], "events": []}
                if stage == "plan":
                    return {"queries": ["Cedar"]}
                if stage == "reflect":
                    return {"keep": list(range(len(data["evidence"])))}
                return {"sufficient": True}
            tools.inquiry_model = decide
            hit = tools.call("context.query", {"queries": ["Cedar"], "sources": ["task"], "text_bytes": 512})
            self.assertIn(quote, [h["preview"] for h in hit["queries"][0]["hits"]])
            try:
                answer = tools.call("context.query", {"question": "Who selected Cedar?"})
                memory = tools.call("context.memory_preload", {"query": "Cedar", "policy": "outcome"})
            except Exception as exc:
                self.fail(f"Both retrieval modes must work for this reader: {exc}")
            self.assertEqual(answer["status"], "sufficient")
            self.assertIn(quote, [h["preview"] for h in answer["evidence"]])
            self.assertEqual([item["text"] for item in memory["entries"]], [quote])
