"""Storage regressions for history, handle lifetime, read receipts and trust."""

from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contextrail import Lease, Ref, Scope, Selection, Store, Target
from contextrail import indexing, taint
from contextrail.compaction import CompactionLifecycle, SummaryDraft, validate_summary_draft
from contextrail.derivation import taint_for_spans
from contextrail.errors import AccessDenied, Conflict, InvalidRequest, Unavailable
from contextrail.models import canonical, digest
from contextrail.taint import IntegrityTaint, default_artifact_taint, host_attested_taint, user_direct_taint
from tests import test_s1_taint_lattice as s1


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.db"
        self.index = self.path.with_name("store.db.derived_idx.sqlite3")

    def test_init_failure_releases_both_files_even_with_live_traceback(self):
        retained = []

        def fail(store):
            retained.extend((store.db, store._derived_index_conn))
            raise RuntimeError("timeline initialization")

        with patch("contextrail.timeline.initialize", fail):
            try:
                Store(self.path)
            except RuntimeError:
                # Keep strong references until after the real Windows rename and delete.
                try:
                    for path in (self.path, self.index):
                        path.rename(path.with_suffix(".moved")).unlink()
                    for db in retained:
                        with self.assertRaises(sqlite3.ProgrammingError):
                            db.execute("PRAGMA user_version")
                finally:
                    for db in retained:
                        db.close()
            else:
                self.fail("Initialization failure did not propagate")

    def test_writable_primary_overrides_lower_synchronous_default(self):
        connect = sqlite3.connect

        def lower_default(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA synchronous=OFF")
            return db

        with patch("sqlite3.connect", lower_default), Store(self.path) as store:
            self.assertEqual(store.db.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertFalse(store.readonly)

    def test_reader_search_works_without_creating_missing_index(self):
        scope = Scope("t", "p", "b", "read")
        with Store(self.path) as store:
            lease = store.create_task(scope, Target("host", "local", "m"), "search", allowed_providers=("local",))
            store.put(scope, lease, "notes", b"windmill", expected_revision=0)
        self.index.unlink()
        with Store.open_readonly(self.path) as reader:
            self.assertTrue(reader.search_indexed(scope, "windmill")["hits"])
            self.assertFalse(reader.search_indexed(scope, "unmatched")["hits"])
            self.assertTrue(reader.readonly)
            self.assertIsNone(reader.readonly_sidecar())
        self.assertFalse(self.index.exists())

    def test_existing_index_is_read_only_and_closed_with_store(self):
        with Store(self.path):
            pass
        with Store.open_readonly(self.path) as reader:
            sc = reader.readonly_sidecar()
            self.assertTrue(indexing.derived_index_info(reader)["trigram_available"])
            with self.assertRaises(sqlite3.OperationalError):
                sc.execute("CREATE TABLE forbidden(x)")
        self.index.rename(self.index.with_suffix(".moved")).unlink()
        with self.assertRaises(sqlite3.ProgrammingError):
            sc.execute("PRAGMA user_version")

    def test_v11_upgrade_preserves_evidence_and_supports_corrections_after_reopen(self):
        scope, snapshot, summary = s1.SchemaV12MigrationTests()._create_real_v11_db(self.path)
        owner = Lease("owner", 0)
        with Store(self.path, clock=lambda: 10) as store:
            self.assertEqual(store.load_snapshot(scope, snapshot)["objective"], "Legacy v11 goal")
            self.assertEqual(store.summary(scope, summary).text, "Keep legacy summary text")
            store.record_bitemporal_item(scope, owner, item_key="spec", item_id="old",
                                         kind="fact", text="old", valid_from=1)
        with Store(self.path, clock=lambda: 30) as store:
            store.supersede_item(scope, owner, "old", "new", valid_from=15)
        with Store.open_readonly(self.path) as reader:
            self.assertEqual(reader.db.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertEqual(reader.get(scope, Ref("tool.txt", 1)).content, b"legacy external tool payload")
            self.assertEqual([r["text"] for r in reader.active_bitemporal_items(
                scope, as_of=20, recorded_as_of=20)], ["old"])


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.db"
        self.now = 10
        self.store = self.enterContext(Store(self.path, clock=lambda: self.now))
        self.scope = Scope("tenant", "project", "branch", "task")
        self.lease = self.store.create_task(self.scope, Target("owner", "local", "m"),
                                            "review", allowed_providers=("local",))

    def put(self, name, label=None, revision=0):
        return self.store.put(self.scope, self.lease, name, ("source " + name).encode(),
                              expected_revision=revision, taint=label)


class HistoryTests(StoreCase):
    def record(self, name, start=1, end=None):
        return self.store.record_bitemporal_item(self.scope, self.lease, item_key="rule", kind="fact",
                                                 text=name, item_id=name, valid_from=start, valid_to=end)

    def replace(self, old, new, start):
        self.store.supersede_item(self.scope, self.lease, old, new, new_item_id=new, valid_from=start)

    def at(self, valid=None, tx=None):
        return [r["id"] for r in self.store.active_bitemporal_items(
            self.scope, valid, item_key="rule", kind="fact", recorded_as_of=tx)]

    def test_two_time_axes_42_reconstructions_at_exact_boundaries(self):
        self.record("v1")
        self.now = 30
        self.replace("v1", "v2", 15)
        self.now = 50
        self.replace("v2", "v3", 25)
        self.now = 60
        self.store.invalidate_item(self.scope, self.lease, "v3", invalidated_by="human", valid_to=35)
        # Each row states what was known at that transaction time.
        for tx, expected in (
            (9,  (None, None, None, None, None, None)),
            (10, (None, "v1", "v1", "v1", "v1", "v1")),
            (20, (None, "v1", "v1", "v1", "v1", "v1")),
            (30, (None, "v1", "v2", "v2", "v2", "v2")),
            (35, (None, "v1", "v2", "v2", "v2", "v2")),
            (50, (None, "v1", "v2", "v2", "v3", "v3")),
            (60, (None, "v1", "v2", "v2", "v3", None)),
        ):
            for valid, item in zip((0, 10, 15, 20, 25, 35), expected, strict=True):
                with self.subTest(valid=valid, tx=tx):
                    self.assertEqual(self.at(valid, tx), [item] if item else [])
        then = self.store.active_bitemporal_items(self.scope, 10, recorded_as_of=20)[0]
        self.assertEqual((then["status"], then["valid_to"], then["superseded_by"]), ("active", None, None))
        self.assertEqual([r["id"] for r in self.store.bitemporal_history(self.scope)], ["v1", "v2", "v3"])
        self.assertEqual(self.store.bitemporal_item(self.scope, "v1")["valid_to"], 15)

    def test_future_replacement_and_invalidation_apply_only_on_valid_boundary(self):
        self.record("now")
        self.now = 30
        self.replace("now", "later", 40)
        self.assertEqual(self.at(), self.at(30))
        self.assertEqual(self.at(), ["now"])
        self.now = 40
        self.assertEqual(self.at(), ["later"])
        self.store.invalidate_item(self.scope, self.lease, "later", invalidated_by="human", valid_to=45)
        self.assertEqual(self.at(), ["later"])
        self.now = 45
        self.assertEqual(self.at(), [])
        self.assertEqual(self.at(45, 39), ["later"])

    def test_overlapping_bounded_facts_are_independent_and_never_extended(self):
        self.record("short", 1, 12)
        self.record("parallel", 5, 40)
        self.now = 30
        self.replace("short", "other", 15)
        self.assertEqual(self.at(5), ["short", "parallel"])
        self.assertEqual(self.at(12), ["parallel"])
        self.assertEqual(self.at(15), ["parallel", "other"])
        self.assertEqual(self.at(20, 20), ["parallel"])
        self.assertEqual(self.at(40), ["other"])

    def test_original_v13_migrates_once_with_audited_prior_interval(self):
        self.record("old", 1, 80)
        self.now = 30
        self.replace("old", "new", 15)
        self.store.close()
        # Reproduce pre-fix v13 storage: one mutable row per ID, events retained.
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                UPDATE events SET at=31 WHERE kind='bitemporal.superseded';
                CREATE TABLE legacy AS SELECT id,scope,item_key,kind,text,valid_from,valid_to,
                  recorded_at,invalidated_by,superseded_by,source_ref_json,status
                  FROM requirement_versions WHERE status='superseded' OR id='new';
                DROP TABLE requirement_versions;
                ALTER TABLE legacy RENAME TO requirement_versions;
            """)
        with Store.open_readonly(self.path) as legacy:
            self.assertEqual(legacy.active_bitemporal_items(self.scope, 20)[0]["id"], "new")
        for _ in range(2):
            with Store(self.path) as store:
                old = store.active_bitemporal_items(self.scope, 20, recorded_as_of=20)
                self.assertEqual([(r["id"], r["valid_to"]) for r in old], [("old", 80)])
                at_change = store.active_bitemporal_items(self.scope, 20, recorded_as_of=30)
                self.assertEqual([r["id"] for r in at_change], ["new"])
                self.assertEqual(len(store.bitemporal_history(self.scope)), 2)
                self.assertEqual(store.bitemporal_item(self.scope, "old")["recorded_at"], 10)

    def test_failed_replacement_rolls_back_both_axes_then_retry_commits_once(self):
        self.record("old")
        self.now = 30
        with patch.object(self.store, "_event", side_effect=RuntimeError("event write")):
            with self.assertRaises(RuntimeError):
                self.replace("old", "new", 15)
        self.assertEqual(self.at(20), ["old"])
        self.assertEqual(self.at(20, 30), ["old"])
        self.replace("old", "new", 15)
        self.assertEqual(self.at(20, 30), ["new"])
        before = self.store.active_bitemporal_items(self.scope, 20, recorded_as_of=20)[0]
        after = self.store.bitemporal_item(self.scope, "old")
        self.assertEqual((before["recorded_from"], before["recorded_to"], before["valid_to"]), (10, 30, None))
        self.assertEqual((after["recorded_from"], after["recorded_to"], after["valid_to"]), (30, None, 15))


class CompletedReadTests(StoreCase):
    def test_replay_and_conflicting_payloads_have_one_durable_effect(self):
        original = self.put("one")
        self.put("two")
        payload = dict(tool="read", args={"b": 2, "a": 1}, ref=Ref("one", 1, 1, 4), read_id="r")

        def record(**changes):
            return self.store.record_completed_read(self.scope, self.lease, **(payload | changes))

        first = record()
        self.now += 1
        self.assertEqual(first, record(args={"a": 1, "b": 2}))
        self.assertEqual([e["at"] for e in self.store.events(self.scope) if e["kind"] == "read.recorded"], [10])
        ledger = self.store.completed_reads(self.scope)
        self.put("one", revision=1)
        for change in (dict(tool="lookup"), dict(args={"a": 1}), dict(ref=Ref("two", 1, 1, 4)),
                       dict(ref=Ref("one", 2, 1, 4)), dict(ref=Ref("one", 1, 0, 4)),
                       dict(ref=Ref("one", 1, 1, None))):
            with self.subTest(change=change), self.assertRaises(Conflict):
                record(**change)
        self.store.invalidate(self.scope, self.lease, original)
        self.assertEqual(record(), first)
        self.assertEqual(self.store.completed_reads(self.scope), [ledger[0] | {"current": False}])
        self.assertEqual([e["at"] for e in self.store.events(self.scope) if e["kind"] == "read.recorded"], [10])


class TrustTests(StoreCase):
    def grant(self, ref, target, expiry=None):
        return self.store.declassify(self.scope, self.lease, ref, to_taint=target,
                                     actor="human", reason="reviewed", expires_at=expiry)

    def test_chained_same_tick_grants_preserve_tags_and_expire_in_order(self):
        ref = self.put("a", default_artifact_taint(confidentiality=frozenset({"base"}), lineage=("root",)))
        first = self.grant(ref, user_direct_taint(confidentiality=frozenset({"user"}), lineage=("turn",)), 40)
        last = self.grant(ref, host_attested_taint(confidentiality=frozenset({"host"})), 25)
        label = self.store.get(self.scope, ref).taint
        self.assertEqual(label.integrity, IntegrityTaint.HOST_ATTESTED)
        self.assertEqual(label.declassified_by, "human:" + last.id)
        self.assertEqual(label.confidentiality, {"base", "user", "host"})
        self.assertEqual(set(label.lineage), {"root", "turn"})
        self.now = 25
        self.assertEqual(self.store.get(self.scope, ref).taint.declassified_by, "human:" + first.id)
        self.now = 40
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)

    def test_expired_first_grant_cannot_be_replaced_to_reactivate_old_second_hop(self):
        ref = self.put("a")
        self.grant(ref, user_direct_taint(), 15)
        self.now = 11
        self.grant(ref, host_attested_taint())
        self.now = 15
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)
        self.grant(ref, user_direct_taint())
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.USER_DIRECT)

    def test_future_or_unauthorized_first_hop_cannot_authorize_the_second(self):
        ref = self.put("a")
        grant = self.grant(ref, user_direct_taint())
        self.grant(ref, host_attested_taint())
        self.now = 9
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)
        with self.assertRaises(Unavailable):
            self.store.verify_declassification(self.scope, grant.id)
        self.now = 11
        self.store.db.execute("UPDATE declassifications SET actor='model' WHERE id=?", (grant.id,))
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)
        with self.assertRaises(AccessDenied):
            self.store.verify_declassification(self.scope, grant.id)

    def test_overflow_cannot_drop_lineage_or_commit_an_unreadable_grant(self):
        full = default_artifact_taint(lineage=tuple(str(i) for i in range(32)))
        ref = self.put("a", full)
        with self.assertRaises(InvalidRequest):
            self.compact(ref)
        with self.assertRaises(InvalidRequest):
            self.grant(ref, user_direct_taint(lineage=("extra",)))
        self.assertEqual(self.store.get(self.scope, ref).taint, full)

    def test_new_source_lineage_cannot_be_silently_truncated_when_reloading(self):
        ref = self.put("a", default_artifact_taint(lineage=tuple(str(i) for i in range(31))))
        summary = self.compact(ref)
        self.grant(ref, user_direct_taint(lineage=("new-review",)))
        with self.assertRaises(Unavailable):
            self.store.summary(self.scope, summary.id)

    def test_generated_draft_cannot_hide_a_declared_taint_downgrade(self):
        ref = self.put("a")
        snapshot = self.store.snapshot(self.scope, self.lease, (Selection(ref),))
        lifecycle = CompactionLifecycle(self.store, validate=lambda draft: None)
        proposal = dict(action="compaction", trigger="budget_pressure", unit="tokens",
                        before_input=1000, after_input=100, future_turns=10, generation_cost=20,
                        validation_cost=0, expected_recovery_cost=0, cache_loss_cost=0, cache_write_cost=0)
        draft = SummaryDraft(self.scope, snapshot, "draft", "source", (ref,), taint=user_direct_taint())
        with self.assertRaises(AccessDenied):
            lifecycle.generate_if_efficient(self.scope, self.lease, snapshot, proposal, lambda: draft)
        self.assertEqual(self.store.snapshot_summaries(self.scope, snapshot), ())

    def test_generation_tracks_committed_changes_and_expiry_across_readers(self):
        ref = self.put("a")
        with Store.open_readonly(self.path, clock=lambda: self.now) as reader:
            start = reader.trust_generation
            self.grant(ref, user_direct_taint(), 15)
            granted = reader.trust_generation
            self.assertGreater(granted, start)
            self.assertEqual(reader.effective_taint_for_artifact(self.scope, "a", 1).integrity,
                             IntegrityTaint.USER_DIRECT)
            self.now = 15
            expired = reader.trust_generation
            self.assertGreater(expired, granted)
            self.store.quarantine(self.scope, self.lease, ref, reason="unsafe")
            self.assertGreater(reader.trust_generation, expired)
            self.assertEqual(reader.trust_generation, self.store.trust_generation)
            self.assertTrue(reader.is_artifact_quarantined(self.scope, "a", 1))
            self.assertFalse(taint.is_eligible_for_normal_retrieval(reader.get(self.scope, ref).taint))

    def test_quarantine_excludes_normal_retrieval_and_derivation_not_audit(self):
        ref = self.put("a")
        clean = self.put("b")
        self.store.quarantine(self.scope, self.lease, ref, reason="unsafe")
        self.assertEqual(self.store.search(self.scope, "source", limit=1), [clean])
        self.assertEqual(self.store.current_refs(self.scope, limit=1), [clean])
        self.assertEqual(self.store.current_ref_count(self.scope), 1)
        self.assertEqual(self.store.get(self.scope, ref).taint.integrity, IntegrityTaint.QUARANTINED_INJECTION)
        with self.assertRaises(Unavailable):
            taint_for_spans(self.store, self.scope, (ref,))

    def compact(self, ref, parents=()):
        snapshot = self.store.snapshot(self.scope, self.lease, (Selection(ref),))
        life = CompactionLifecycle(self.store)
        job = life.begin(self.scope, self.lease, snapshot, reason="compact")
        return life.complete(self.scope, self.lease, job.id, title="summary", text="source",
                             spans=(ref,), parent_summaries=parents)

    def test_transitive_summary_sources_rechecked_after_quarantine_and_reopen(self):
        first = self.put("a", default_artifact_taint(confidentiality=frozenset({"private"}), lineage=("a",)))
        other = self.put("b", user_direct_taint(confidentiality=frozenset({"internal"}), lineage=("b",)))
        parent = self.compact(first)
        child = self.compact(other, (parent.id,))
        last = self.compact(other, (child.id,))
        self.assertEqual(last.taint.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)
        self.assertEqual(last.taint.confidentiality, {"private", "internal"})
        self.assertTrue(set(parent.taint.lineage).union(child.taint.lineage) <= set(last.taint.lineage))
        self.store.quarantine(self.scope, self.lease, first, reason="unsafe")
        with Store.open_readonly(self.path) as reader:
            with self.assertRaises(Unavailable):
                reader.summary_evidence(self.scope, last.id)
            self.assertEqual(reader.search_summaries(self.scope, "source"), [])
        with self.assertRaises(Unavailable):
            self.compact(other, (last.id,))

    def test_legacy_parent_locator_cannot_bypass_live_quarantine(self):
        first, second = self.put("a"), self.put("b")
        parent = self.compact(first)
        child = self.compact(second, (parent.id,))
        # Original v13 stored the parent locator in lineage only.
        body = dict(snapshot=child.snapshot, title=child.title, text=child.text, spans=[asdict(second)])
        self.store.db.execute("UPDATE summaries SET parent_ids_json=NULL,sha256=? WHERE id=?",
                              (digest(canonical(body).encode()), child.id))
        self.assertEqual(self.store.summary(self.scope, child.id).text, child.text)
        self.store.quarantine(self.scope, self.lease, first, reason="unsafe")
        with self.assertRaises(Unavailable):
            self.store.summary(self.scope, child.id)

    def test_expired_cached_summary_cannot_authorize_control_state(self):
        summary = self.compact(self.put("a"))
        self.grant(summary.id, user_direct_taint(), 20)
        approved = self.store.summary(self.scope, summary.id)
        self.now = 20
        with self.assertRaises(AccessDenied):
            self.store.update_task(self.scope, self.lease, expected_version=self.store.task(self.scope)["version"],
                                   objective="expired", constraints=(), acceptance=(), source_summary=approved)

    def test_stricter_draft_label_reaches_validator_and_persisted_summary(self):
        ref = self.put("a", user_direct_taint(confidentiality=frozenset({"source"}), lineage=("root",)))
        draft_label = default_artifact_taint(confidentiality=frozenset({"draft"}), lineage=("review",))
        snapshot = self.store.snapshot(self.scope, self.lease, (Selection(ref),))
        draft = SummaryDraft(self.scope, snapshot, "draft", "source", (ref,), taint=draft_label)
        label = validate_summary_draft(self.store, draft)
        self.assertEqual(label.confidentiality, {"source", "draft"})
        self.assertEqual(label.integrity, IntegrityTaint.EXTERNAL_UNTRUSTED)
        self.assertTrue({"root", "review"} <= set(label.lineage))
        seen = []
        life = CompactionLifecycle(self.store, validate=lambda d: seen.append(d.taint))
        job = life.begin(self.scope, self.lease, snapshot, reason="compact")
        result = life.complete(self.scope, self.lease, job.id, title="draft", text="source",
                               spans=(ref,), taint=draft_label)
        self.assertEqual(seen, [label])
        self.assertEqual(self.store.summary(self.scope, result.id).taint, label)
        self.assertEqual(self.store.summary_evidence(self.scope, result.id)["taint"], label.to_dict())

    def test_expired_source_grant_cannot_leave_summary_or_material_elevated(self):
        ref = self.put("a")
        self.grant(ref, user_direct_taint(), 20)
        summary = self.compact(ref)
        self.assertEqual(summary.taint.integrity, IntegrityTaint.DERIVED_MIXED)
        self.now = 20
        self.assertEqual(self.store.summary(self.scope, summary.id).taint.integrity,
                         IntegrityTaint.EXTERNAL_UNTRUSTED)
        self.assertEqual(self.store.summary_evidence(self.scope, summary.id)["taint"]["integrity"],
                         "external_untrusted")


if __name__ == "__main__":
    unittest.main()
