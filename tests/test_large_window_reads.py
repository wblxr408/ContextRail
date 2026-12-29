"""Contracts for exact and focused reads of large evidence windows."""

from dataclasses import asdict, replace
import tracemalloc

from contextrail import ContextTools, Ref, Store
from contextrail.errors import AccessDenied, IntegrityError, InvalidRequest, NotFound, Unavailable
from contextrail.taint import IntegrityTaint, TaintLabel, user_direct_taint

from .common import RailTest


class LargeWindowReads(RailTest):
    # Binary prefix bypasses optional text indexing. Newlines deliberately
    # straddle common I/O boundaries and include CR-only and LF-only lines.
    marker = "origin 🙂 证据\r\nticket9012 已确认\r\n".encode()

    def setUp(self):
        super().setUp()
        self.prefix = b"\xff" + b"x" * (131072 - 2) + b"\r\n" + b"y" * (8 << 20) + b"\rline\n"
        self.tools = ContextTools(self.store, self.scope, self.a.session)

    def test_exact_bytes_across_scopes_versions_and_readonly_sessions(self):
        label = TaintLabel(IntegrityTaint.EXTERNAL_UNTRUSTED, frozenset({"internal"}),
                           "host_executed_tool", ("source:1",))
        raw = self.prefix + self.marker
        ref = self.put(content=raw, taint=label)
        updated = self.put(content=b"new", expected_revision=1)
        other = replace(self.scope, task="different")
        self.store.create_task(other, self.a, "Isolated", allowed_providers=("provider-a",))
        with Store.open_readonly(self.path) as reader, reader.read_transaction():
            for start, end in ((0, 1), (131071, 131074), (len(self.prefix) + 8, None),
                               (len(raw), len(raw)), (len(raw), None), (0, len(raw))):
                window = replace(ref, start=start, end=end)
                value = reader.get(self.scope, window)
                self.assertEqual(value.content, raw[start:end])
                self.assertEqual((value.size, value.ref, value.taint), (len(raw), window, label))
            self.assertEqual(reader.get(self.scope, updated).content, b"new")
            with self.assertRaises(NotFound):
                reader.get(other, window)
            for invalid in (replace(ref, start=len(raw) + 1), replace(ref, end=len(raw) + 1)):
                with self.assertRaises(InvalidRequest):
                    reader.get(self.scope, invalid)

    def test_expiry_quarantine_and_revocation_after_window_read(self):
        ref = self.put(content=self.prefix + self.marker, expires_at=self.now + 1)
        window = replace(ref, start=len(self.prefix))
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, window).content, self.marker)
            self.now += 1
            with self.assertRaises(Unavailable):
                self.store.get(self.scope, window)
        other = self.put("copy", self.prefix + self.marker)
        args = dict(asdict(other), start=len(self.prefix), focus="ticket9012")
        self.assertTrue(self.tools.call("context.get", args)["matched"])
        self.store.quarantine(self.scope, self.lease, other, reason="review")
        with self.assertRaises(AccessDenied):
            self.tools.call("context.get", args)
        self.store.invalidate(self.scope, self.lease, other)
        with self.assertRaises(Unavailable):
            self.store.get(self.scope, replace(other, start=len(self.prefix)))

    def test_damage_outside_requested_window_is_rejected_even_for_empty_reads(self):
        ref = self.put(content=self.prefix + self.marker)
        window = replace(ref, start=len(self.prefix))
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, window).content, self.marker)
            self.store.db.execute("UPDATE blobs SET content=?", (b"!" + self.prefix[1:] + self.marker,))
            with self.assertRaises(IntegrityError):
                self.store.get(self.scope, window)
        for args in (asdict(window), dict(asdict(window), focus="ticket9012"),
                     dict(asdict(window), end=window.start)):
            with self.assertRaises(IntegrityError):
                self.tools.call("context.get", args)
        self.store.db.execute("DELETE FROM blobs")
        with self.assertRaises(IntegrityError):
            self.store.get(self.scope, window)

    def test_incremental_blob_write_cannot_expose_unverified_bytes(self):
        ref = self.put(content=self.prefix + self.marker)
        window = replace(ref, start=len(self.prefix))
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, window).content, self.marker)
            rowid = self.store.db.execute("SELECT rowid FROM blobs").fetchone()[0]
            with self.store.db.blobopen("blobs", "content", rowid) as writer:
                writer.seek(len(self.prefix))
                writer.write(b"edited")
            with self.assertRaises(IntegrityError):
                self.store.get(self.scope, window)

    def test_rolled_back_visibility_change_cannot_revive_a_withdrawn_window(self):
        ref = self.put(content=self.prefix + self.marker)
        window = replace(ref, start=len(self.prefix))
        self.store.invalidate(self.scope, self.lease, ref)
        with self.store.read_transaction():
            self.store.db.execute("SAVEPOINT provisional")
            self.store.db.execute("UPDATE artifacts SET invalidated=0")
            self.assertEqual(self.store.get(self.scope, window).content, self.marker)
            self.store.db.execute("ROLLBACK TO provisional")
            self.store.db.execute("RELEASE provisional")
            with self.assertRaises(Unavailable):
                self.store.get(self.scope, window)

    def test_same_transaction_human_grant_expiry(self):
        ref = self.put(content=self.prefix + self.marker)
        self.store.declassify(self.scope, self.lease, ref, actor="human", reason="reviewed",
                              to_taint=user_direct_taint(), expires_at=self.now + 30)
        window = replace(ref, start=len(self.prefix))
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, window).taint.integrity, IntegrityTaint.USER_DIRECT)
            self.now += 31
            self.assertEqual(self.store.get(self.scope, window).taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)

    def test_oversized_tool_reads_are_rejected_with_bounded_memory(self):
        data = self.prefix * 2 + self.marker
        ref = self.put(content=data)
        for extra in ({}, {"start": 1, "end": len(data)}, {"focus": "ticket9012"},
                      {"start": 1, "focus": "ticket9012"}):
            with self.subTest(**extra):
                tracemalloc.start()
                try:
                    with self.assertRaises(InvalidRequest):
                        self.tools.call("context.get", {"name": ref.name, "revision": 1, **extra})
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 512 << 10)
        exact = self.tools.call("context.get", dict(asdict(ref), start=len(data) - len(self.marker)))
        self.assertEqual(exact["content"].encode(), self.marker)
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, ref).content, data)
            with self.assertRaises(InvalidRequest):
                self.tools.call("context.get", asdict(ref))

    def test_rejection_preserves_damage_withdrawal_and_access_checks(self):
        ref = self.put(content=self.prefix + self.marker)
        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", dict(asdict(ref), end=len(self.prefix) * 2))
        self.store.db.execute("UPDATE blobs SET content=?", (self.prefix + b"!" + self.marker[1:],))
        with self.assertRaises(IntegrityError):
            self.tools.call("context.get", asdict(ref))
        self.store.db.execute("UPDATE blobs SET content=?", (self.prefix + self.marker,))
        self.store.quarantine(self.scope, self.lease, ref, reason="review")
        with self.assertRaises(AccessDenied):
            self.tools.call("context.get", asdict(ref))
        self.store.invalidate(self.scope, self.lease, ref)
        with self.assertRaises(Unavailable):
            self.tools.call("context.get", asdict(ref))

    def test_exact_limit_applies_to_slices_of_cached_and_uncached_sources(self):
        data = b"\xff" + b"x" * (2 << 20)
        ref = self.put(content=data)
        size = 65536
        for cached in (False, True):
            with self.subTest(cached=cached), self.store.read_transaction():
                if cached:
                    self.assertEqual(self.store.get(self.scope, ref).content, data)
                with self.assertRaises(InvalidRequest):
                    self.tools.call("context.get", dict(asdict(ref), start=len(data) - size - 1))
                exact = self.tools.call("context.get", dict(asdict(ref), start=len(data) - size))
                self.assertEqual(exact["content"].encode(), data[-size:])
                with self.assertRaises(InvalidRequest):
                    self.tools.call("context.get", dict(asdict(ref), start=1, end=2 + size))

    def test_focus_preserves_absolute_lines_and_exact_subranges(self):
        ref = self.put(content=self.prefix + self.marker)
        with self.store.read_transaction():
            for start in (len(self.prefix), len(self.prefix) + self.marker.index(b"ticket9012")):
                answer = self.tools.call("context.get", dict(
                    asdict(ref), start=start, focus="ticket9012", context_lines=0))
                item, = answer["excerpts"]
                self.assertEqual((item["line_start"], item["line_end"]), (5, 5))
                expected = "ticket9012 已确认\r\n".encode()
                self.assertEqual(item["text"].encode(), expected)
                self.assertEqual(self.store.get(self.scope, Ref(**item["ref"])).content, expected)

    def test_focus_at_lf_in_crlf_counts_one_line_break(self):
        for name, prefix in (("small", b"first\r"), ("large", self.prefix + b"first\r")):
            with self.subTest(name=name):
                ref = self.put(name, prefix + b"\nticket9012\n")
                answer = self.tools.call("context.get", dict(
                    asdict(ref), start=len(prefix), focus="ticket9012", context_lines=0))
                item, = answer["excerpts"]
                line = 2 if name == "small" else 5
                self.assertEqual((item["line_start"], item["line_end"]), (line, line))
                self.assertEqual(item["text"], "ticket9012\n")
