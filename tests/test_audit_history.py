"""Projection of repeated exact reads within one assistant tool exchange."""

from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from contextrail import Compiler, ContextController, ContextTools, RequestBudget, Scope, Selection, Store, Target
from contextrail.models import canonical


class SameExchange(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name)/"history.sqlite")
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "history", "sdk", "review")
        self.lease = self.store.create_task(self.scope, Target("owner", "host", "local"),
                                            "Review", allowed_providers=("host",))
        body = ("记录 42\n" * 250).encode()
        self.ref = self.store.put(self.scope, self.lease, "log", body, expected_revision=0)
        self.other = self.store.put(self.scope, self.lease, "copy", body, expected_revision=0)
        snapshot = self.store.snapshot(self.scope, self.lease, (Selection(self.ref),))
        self.tools = ContextTools(self.store, self.scope, "owner")
        self.controller = ContextController(Compiler(self.store), self.scope, snapshot, "owner",
                                             budget=RequestBudget(20000))

    def exchange(self, group, refs):
        calls, replies = [], []
        for i, ref in enumerate(refs):
            key = f"{group}-{i}"
            calls.append({"id":key, "type":"function",
                          "function":{"name":"context.get", "arguments":canonical(ref)}})
            replies.append({"role":"tool", "tool_call_id":key,
                            "content":canonical(self.tools.call("context.get", ref))})
        return [{"role":"assistant", "tool_calls":calls}, *replies]

    def project(self, messages, recent=1):
        return self.controller.mask_history(messages, recent_tool_exchanges=recent, deduplicate_reads=True)

    def test_latest_retains_one_body_per_exact_window_and_recoverable_pairs(self):
        window = {**asdict(self.ref), "end":100}
        full = asdict(self.ref)
        messages = self.exchange("read", [full, window, full, window, full])
        projected = self.project(messages)
        self.assertLess(len(canonical(projected).encode()), len(canonical(messages).encode()))
        self.assertEqual([m["tool_call_id"] for m in projected[1:]], [c["id"] for c in messages[0]["tool_calls"]])
        for i in (1, 2):
            self.assertEqual(json.loads(projected[i]["content"])["content"],
                             json.loads(messages[i]["content"])["content"])
        for i in (3, 4, 5):
            item = json.loads(projected[i]["content"])
            self.assertNotIn("content", item)
            original = json.loads(messages[i]["content"])
            self.assertEqual(self.tools.call(item["reader"], item["ref"])["content"], original["content"])

    def test_recent_generations_are_independent_and_defaults_preserve_full_body(self):
        refs = [asdict(self.ref)]*2
        messages = self.exchange("old", refs)+self.exchange("a",refs)+self.exchange("b",refs)
        projected = self.project(messages, recent=2)
        for index in (1,2,5,8):
            self.assertEqual(json.loads(projected[index]["content"])["reader"], "context.get")
        for index in (4,7):
            self.assertIn("content", json.loads(projected[index]["content"]))
        standard = self.controller.mask_history(messages, recent_tool_exchanges=2)
        self.assertTrue(all("content" in json.loads(standard[i]["content"]) for i in (4,5,7,8)))

    def test_keep_unproven_conflicting_and_invalidated_outputs(self):
        refs = [asdict(self.ref)]*4 + [asdict(self.other)]*2
        messages = self.exchange("check", refs)
        item = json.loads(messages[2]["content"])
        messages[2]["content"] = canonical({**item, "content":"new correction"})
        messages[3]["content"] = canonical({k:v for k,v in item.items() if k!="scope_key"})
        messages[0]["tool_calls"][3]["function"]["arguments"] = canonical(asdict(self.other))
        projected = self.project(messages)
        self.assertEqual([json.loads(r["content"])["content"] for r in projected[1:]],
                         [json.loads(r["content"])["content"] for r in messages[1:]])
        original = self.exchange("retired", refs[:2])
        self.store.invalidate(self.scope, self.lease, self.ref)
        self.assertTrue(all("content" in json.loads(row["content"]) for row in self.project(original)[1:]))
