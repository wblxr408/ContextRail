"""Consumer contracts and work bounds for the context hot paths."""

from dataclasses import asdict, replace
import hashlib
import json
import time
import tracemalloc
import unittest

from contextrail import Compiler, Ref, Scope, Selection, Store, Target
from contextrail.errors import BudgetExceeded, IntegrityError, InvalidRequest, NotFound, Unavailable
from contextrail.federation import QueryState
from contextrail.host import ContextTools
from contextrail.models import IndexPolicy, canonical
from contextrail.retrieval import ChunkedEvidenceSelector, LexicalEvidenceSelector


def wire(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class RailPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:", clock=lambda: 100)
        self.addCleanup(self.store.close)
        self.scope = Scope("tenant", "工程", "branch", "task")
        self.target = Target("reader", "local", "test")
        self.lease = self.store.create_task(self.scope, self.target, "collect", allowed_providers=("local",))

    def put(self, name, data, **options):
        return self.store.put(self.scope, self.lease, name, data, expected_revision=0, **options)

    def test_wire_and_scope_identity(self):
        fields = dict(tenant="tenant", project="工程", branch="branch", task="task")
        other = Scope(**fields)
        before = repr(self.scope), hash(self.scope)
        for value in (fields, {"z": ['"\\\n', "源🙂", 1.2, None], "a": True}, "text", -0.0):
            self.assertEqual(canonical(value).encode(), wire(value).encode())
        with self.assertRaises(ValueError):
            canonical(float("nan"))
        self.assertEqual(self.scope.key, hashlib.sha256(wire(fields).encode()).hexdigest())
        self.assertEqual(asdict(self.scope), fields)
        self.assertEqual(self.scope, other)
        self.assertEqual((repr(self.scope), hash(self.scope)), before)
        self.assertEqual(hash(self.scope), hash(other))
        self.assertNotEqual(self.scope.key, replace(other, task="other").key)

    def test_exact_packets_and_non_additive_budget(self):
        texts = ['rule "一"\n', "optional\\🙂", "last" * 50]
        refs = tuple(self.put(str(i), text.encode()) for i, text in enumerate(texts))
        choices = tuple(Selection(ref, required=i == 0) for i, ref in enumerate(refs))
        sid = self.store.snapshot(self.scope, self.lease, choices)
        entries = [{**asdict(choice), "sha256": hashlib.sha256(text.encode()).hexdigest()}
                   for choice, text in zip(choices, texts)]
        pages = [dict(entry, media_type="text/plain; charset=utf-8", trust="untrusted_evidence", text=text)
                 for entry, text in zip(entries, texts)]
        envelope = dict(schema="contextrail.context/v1", snapshot=sid, scope=asdict(self.scope),
                        target=asdict(self.target), range_unit="bytes", read_tool="context.get",
                        task=dict(schema="contextrail.snapshot/v1", scope=asdict(self.scope), version=3,
                                  objective="collect", constraints=[], acceptance=[], task_state=[]))
        minimum = wire(dict(envelope, evidence=pages[:1], available=entries[1:]))
        expected = wire(dict(envelope, evidence=pages[:2], available=entries[2:]))

        def nonlinear(body):
            return len(body) + 33 * body.count("untrusted_evidence") ** 2

        for compiler, measure in ((Compiler(self.store), lambda body: len(body.encode())),
                                  (Compiler(self.store, measure=nonlinear, unit="custom"), nonlinear)):
            with self.subTest(unit=compiler.unit):
                packet = compiler.compile(self.scope, sid, "reader", budget=measure(expected))
                self.assertEqual(packet.body.encode(), expected.encode())
                self.assertEqual(packet.sha256, hashlib.sha256(expected.encode()).hexdigest())
                self.assertEqual(packet.units, measure(expected))
                self.assertEqual((packet.included, packet.omitted), (refs[:2], refs[2:]))
                tight = compiler.compile(self.scope, sid, "reader", budget=measure(expected) - 1)
                self.assertEqual(tight.body, minimum)
                with self.assertRaises(BudgetExceeded):
                    compiler.compile(self.scope, sid, "reader", budget=measure(minimum) - 1)

    def test_literal_search_scope_ranges_and_integrity(self):
        ref = self.put("a", "前Straße🙂".encode())
        named = self.put("b-strasse", b"\xff")
        old = self.put("c", b"STRASSE")
        self.store.put(self.scope, self.lease, old.name, b"replacement", expected_revision=1)
        self.store.invalidate(self.scope, self.lease, self.put("d", b"STRASSE"))
        other = replace(self.scope, task="other")
        owner = self.store.create_task(other, self.target, "other", allowed_providers=("local",))
        self.store.put(other, owner, "a", b"another", expected_revision=0)
        tools = ContextTools(self.store, self.scope, "reader")
        self.assertEqual(tools.call("context.search", {"query": "STRASSE"}),
                         {"refs": [asdict(ref), asdict(named)], "match": "literal_substring", "range_unit": "bytes"})
        self.assertEqual(self.store.search(other, "strasse"), [])
        self.assertEqual(tools.call("context.get", dict(asdict(ref), start=3, end=10))["content"], "Straße")
        sid = self.store.snapshot(self.scope, self.lease, (Selection(named),))
        self.store.db.execute("UPDATE blobs SET content=? WHERE scope=? AND content=?", (b"x", self.scope.key, b"\xff"))
        self.assertEqual(self.store.search(self.scope, "strasse", limit=1), [ref])
        with self.assertRaises(IntegrityError):
            self.store.search(self.scope, "strasse")
        with self.assertRaises(IntegrityError):
            Compiler(self.store).compile(self.scope, sid, "reader", budget=9999, cold=(named,))

    def test_batch_order_ranges_and_expiry(self):
        a = self.put("source", "é🙂".encode(), expires_at=120)
        b = self.put("next", b"bytes")
        part = replace(a, start=2, end=6)
        refs = (part, b, a, part)
        expected = tuple(self.store.get(self.scope, ref) for ref in refs)
        with self.store.read_transaction():
            self.assertEqual(tuple(self.store.get_many(self.scope, refs)), expected)
            with self.assertRaises(InvalidRequest):
                self.store.get_many(self.scope, [replace(a, end=7)])
            with self.assertRaises(NotFound):
                self.store.get_many(self.scope, [Ref("absent", 1)])
            self.store.clock = lambda: 120
            with self.assertRaises(Unavailable):
                self.store.get_many(self.scope, [part])

    def test_lexical_and_structural_ranges(self):
        prefix = "🙂\n".encode()
        first = "# 标题\r\nStraße\r\n".encode()
        ref = self.put("notes.md", prefix + first + b"# Next\ntext")
        self.put("binary", b"\xff")
        plan = LexicalEvidenceSelector(self.store).select(self.scope, "STRASSE absent")
        self.assertEqual([item.ref for item in plan.ranked], [ref])
        self.assertEqual(plan.unmatched_terms, ("absent",))
        view = replace(ref, start=len(prefix))
        chunked = ChunkedEvidenceSelector(self.store).select(self.scope, "STRASSE", candidate_refs=(view,))
        self.assertEqual([item.chunk.ref for item in chunked.ranked], [replace(view, end=len(prefix + first))])

    def test_query_reuses_ranges_across_batches(self):
        refs = self.store.put_many(self.scope, self.lease, [
            dict(name=f"doc-{i:03}.md", expected_revision=0,
                 content=f"# First\ncontent {i}\n# Second\n".encode() + (b"needle" if i == 400 else b"other"))
            for i in range(401)])
        sid = self.store.snapshot(self.scope, self.lease, tuple(Selection(ref) for ref in refs))
        statements = []
        self.store.db.set_trace_callback(statements.append)
        try:
            packet = Compiler(self.store).compile(self.scope, sid, "reader", budget=3000,
                                                  index=IndexPolicy(1), query="needle")
        finally:
            self.store.db.set_trace_callback(None)
        page, = json.loads(packet.body)["evidence"]
        self.assertEqual(page["text"], "# Second\nneedle")
        self.assertEqual(page["ref"]["name"], refs[-1].name)
        self.assertEqual(len(packet.omitted), 401)
        self.assertLessEqual(len(statements), 12)

    def test_cache_isolation_lru_and_exact_bytes(self):
        state = QueryState()
        value = {"hits": [{"text": "源🙂"}], "cache_hit": False}
        state.put("读", value)
        self.assertEqual(state.bytes, len(repr("读").encode()) + len(wire(value).encode()))
        value["hits"].clear()
        read = state.get("读")
        self.assertTrue(read["cache_hit"])
        read["hits"][0]["text"] = "changed"
        self.assertEqual(state.get("读")["hits"][0]["text"], "源🙂")
        for key in range(63):
            state.put(key, value)
        state.get("读")
        state.put(63, value)
        self.assertIsNone(state.get(0))
        self.assertIsNotNone(state.get("读"))
        state = QueryState()
        for key in range(5):
            state.put(key, {"text": "x" * (262144 - len(wire({"text": ""})) - 1)})
        self.assertEqual(state.bytes, 1048576)
        self.assertIsNone(state.get(0))
        state.put(4, {})
        self.assertEqual(state.bytes, 3 * 262144 + 3)
        state.put(4, {"text": "x" * 262144})
        self.assertEqual(state.get(4), {"cache_hit": True})

    def test_oversized_cold_pages_do_not_accumulate_in_memory(self):
        refs = self.store.put_many(self.scope, self.lease, [
            dict(name=f"large-{i}", expected_revision=0, content=b"x" * 200000 + bytes([i]))
            for i in range(30)])
        sid = self.store.snapshot(self.scope, self.lease, tuple(Selection(ref) for ref in refs))
        compiler = Compiler(self.store)
        tracemalloc.start()
        try:
            packet = compiler.compile(self.scope, sid, "reader", budget=3000, index=IndexPolicy(2))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(set(packet.omitted), set(refs))
        self.assertLess(peak, 2 * 1024 * 1024)
        window = replace(refs[-1], start=5, end=9)
        packet = compiler.compile(self.scope, sid, "reader", budget=3000, index=IndexPolicy(2),
                                  requested=(window,))
        self.assertEqual(packet.included, (window,))
        self.assertEqual(json.loads(packet.body)["evidence"][0]["text"], "xxxx")

    def test_sixty_artifact_work_and_memory_bounds(self):
        refs = self.store.put_many(self.scope, self.lease, [
            dict(name=f"page-{i:02}.md", expected_revision=0,
                 content=(f'# Topic {i}\n' + 'evidence source 源 "line"\n' * 20 + ('needle' if i == 59 else '')).encode())
            for i in range(60)])
        sid = self.store.snapshot(self.scope, self.lease, tuple(Selection(r, required=i == 0) for i, r in enumerate(refs)))
        tools = ContextTools(self.store, self.scope, "reader")
        compiler = Compiler(self.store)
        statements = []
        self.store.db.set_trace_callback(statements.append)
        tracemalloc.start()
        try:
            start = time.perf_counter()
            packet = compiler.compile(self.scope, sid, "reader", budget=100000)
            compile_count = len(statements)
            statements.clear()
            result = tools.call("context.search", {"query": "needle"})
            elapsed = time.perf_counter() - start
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
            self.store.db.set_trace_callback(None)
        self.assertEqual(packet.included, refs)
        self.assertEqual(result["refs"], [asdict(refs[-1])])
        from contextrail.store import CORE_SCHEMA_VERSION
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], CORE_SCHEMA_VERSION)
        # Generous timing guard for loaded CI. Statement counts catch N+1 independent of CPU speed.
        self.assertLess(elapsed, 2.0)
        self.assertLess(peak, 4 * 1024 * 1024)
        self.assertLessEqual(compile_count, 10)
        self.assertLessEqual(len(statements), 5)
        self.assertEqual(self.store.db.execute("PRAGMA temp_store").fetchone()[0], 2)
        self.assertEqual(self.store.db.execute("PRAGMA cache_size").fetchone()[0], -8000)
