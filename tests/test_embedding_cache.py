"""Consumer-boundary TDD tests for P4: Content-Addressed Persistent Embedding Cache."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contextrail import Scope, Store, Target
from contextrail.errors import Unavailable
from contextrail.evidence_memory import consolidate, preload
from contextrail.hybrid_ranker import EMBEDDING, EmbeddingCache, LocalHybridRanker
from contextrail.models import digest


class CountingEncoder:
    """Deterministic stub embedder that counts every actual text encoding call."""

    def __init__(self, dims: int = 8):
        self.dims = dims
        self.calls: list[list[str]] = []
        self.encoded_texts: list[str] = []

    def embed(self, texts, batch_size=8):
        batch = list(texts)
        self.calls.append(batch)
        self.encoded_texts.extend(batch)
        for text in batch:
            h = digest(text.encode("utf-8"))
            # Deterministic unit-ish float vector derived from tokens + hash
            vec = [0.0] * self.dims
            lower = text.casefold()
            keywords = ("rollback", "invoice", "badge", "seedling", "refund", "queue", "backup", "tax")
            for idx, kw in enumerate(keywords[: self.dims]):
                if kw in lower:
                    vec[idx] += 3.0
            for idx in range(self.dims):
                vec[idx] += ((int(h[idx * 2 : idx * 2 + 2], 16) / 255.0) - 0.5) * 0.1
            yield vec


class CountingCrossEncoder:
    """Deterministic stub cross-encoder that scores lexical overlap without downloading models."""

    def __init__(self):
        self.calls = 0

    def rerank(self, query, documents, batch_size=2):
        self.calls += 1
        q_words = set(query.casefold().split())
        for doc in documents:
            d_words = set(doc.casefold().split())
            yield float(len(q_words & d_words)) + 0.1


class EmbeddingCacheUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-p4-embed-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "embedding-cache.sqlite3"

    def test_content_addressed_persistence_float32_storage_and_key_isolation(self):
        cache = EmbeddingCache(self.db_path, max_entries=100)
        sha = digest(b"rollback backup procedure")
        vec = [0.25, -0.5, 1.0, 0.125]
        cache.put(sha, EMBEDDING, 4000, vec)
        cache.close()

        # Verify raw SQLite blob is compact float32 bytes (4 bytes per dimension)
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT dims, length(vector) FROM embedding_cache WHERE content_sha256=? AND model_id=? AND max_chars=?",
                (sha, EMBEDDING, 4000),
            ).fetchone()
            self.assertEqual(row, (4, 16))
        finally:
            conn.close()

        # Re-open from disk: exact key hits, different model_id or max_chars misses
        reopened = EmbeddingCache(self.db_path, max_entries=100)
        self.addCleanup(reopened.close)
        hit = reopened.get(sha, EMBEDDING, 4000)
        self.assertIsNotNone(hit)
        self.assertEqual(len(hit), 4)
        for a, b in zip(hit, vec):
            self.assertAlmostEqual(a, b, places=6)
        self.assertIsNone(reopened.get(sha, "other-model", 4000))
        self.assertIsNone(reopened.get(sha, EMBEDDING, 2000))

    def test_deterministic_lru_eviction_bounds_cache_size(self):
        cache = EmbeddingCache(self.db_path, max_entries=3)
        self.addCleanup(cache.close)
        k1 = digest(b"doc-1")
        k2 = digest(b"doc-2")
        k3 = digest(b"doc-3")
        k4 = digest(b"doc-4")
        cache.put(k1, EMBEDDING, 4000, [1.0, 0.0])
        cache.put(k2, EMBEDDING, 4000, [0.0, 1.0])
        cache.put(k3, EMBEDDING, 4000, [1.0, 1.0])
        # Touch k1 so k2 becomes the least recently used entry
        self.assertIsNotNone(cache.get(k1, EMBEDDING, 4000))
        # Inserting k4 must evict k2 and keep count bounded at 3
        cache.put(k4, EMBEDDING, 4000, [0.5, 0.5])
        self.assertEqual(cache.count(), 3)
        self.assertIsNone(cache.get(k2, EMBEDDING, 4000))
        self.assertIsNotNone(cache.get(k1, EMBEDDING, 4000))
        self.assertIsNotNone(cache.get(k3, EMBEDDING, 4000))
        self.assertIsNotNone(cache.get(k4, EMBEDDING, 4000))


class LocalHybridRankerCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-p4-ranker-")
        self.addCleanup(self.temp.cleanup)
        self.cache_dir = Path(self.temp.name) / "models"
        self.cache_dir.mkdir()
        self.passages = {
            "a": "rollback release by restoring backup snapshot",
            "b": "request reception badge for new employee",
            "c": "customer invoice specifies tax rate and deadline",
            "d": "water seedling only when soil is dry",
            "e": "audit queue capacity limit",
        }

    def test_cache_hits_avoid_reencoding_across_queries_and_restarted_ranker_instances(self):
        encoder1 = CountingEncoder()
        cross1 = CountingCrossEncoder()
        ranker1 = LocalHybridRanker(self.cache_dir, encoder=encoder1, cross=cross1)

        # Call 1 (cold): 1 query + 5 passages = 6 texts encoded
        res1 = ranker1.rank_passages("rollback backup", self.passages, limit=2)
        self.assertEqual(res1[0], "a")
        self.assertEqual(len(encoder1.encoded_texts), 6)
        self.assertEqual(ranker1.last_stats["cache_hits"], 0)
        self.assertEqual(ranker1.last_stats["cache_misses"], 6)

        # Call 2 (same query + same passages): 100% cache hit -> 0 new encodings!
        res2 = ranker1.rank_passages("rollback backup", self.passages, limit=2)
        self.assertEqual(res2, res1)
        self.assertEqual(len(encoder1.encoded_texts), 6)
        self.assertEqual(ranker1.last_stats["cache_hits"], 6)
        self.assertEqual(ranker1.last_stats["cache_misses"], 0)

        # Call 3 (new query + same 5 passages on a NEW ranker instance): only 1 query encoded!
        encoder2 = CountingEncoder()
        cross2 = CountingCrossEncoder()
        ranker2 = LocalHybridRanker(self.cache_dir, encoder=encoder2, cross=cross2)
        res3 = ranker2.rank_passages("invoice tax", self.passages, limit=2)
        self.assertEqual(res3[0], "c")
        self.assertEqual(encoder2.encoded_texts, ["invoice tax"])
        self.assertEqual(ranker2.last_stats["cache_hits"], 5)
        self.assertEqual(ranker2.last_stats["cache_misses"], 1)

        # Call 4 (duplicate passage bodies within one call encode only once)
        encoder3 = CountingEncoder()
        ranker3 = LocalHybridRanker(self.cache_dir, encoder=encoder3, cross=CountingCrossEncoder())
        dup_passages = {**self.passages, "f": "brand new refund policy", "g": "brand new refund policy"}
        res4 = ranker3.rank_passages("refund policy", dup_passages, limit=3)
        self.assertIn("f", res4)
        # Only "refund policy" + 1 copy of "brand new refund policy" should be encoded
        self.assertEqual(len(encoder3.encoded_texts), 2)

    def test_graceful_degradation_when_fastembed_unavailable(self):
        # Force fastembed import failure even if installed in another environment.
        with patch.dict("sys.modules", {"fastembed": None, "fastembed.rerank.cross_encoder": None}):
            ranker = LocalHybridRanker(self.cache_dir)
            ordered = ranker.rank_passages("invoice tax", self.passages, limit=2)
            self.assertEqual(ordered[0], "c")
            self.assertTrue(ranker.last_stats["degraded"])
            self.assertEqual(ranker.last_stats["mode"], "lexical_fallback")

            # Explicit strict mode raises Unavailable instead of falling back.
            strict = LocalHybridRanker(self.cache_dir, fallback_to_lexical=False)
            with self.assertRaises(Unavailable):
                strict.rank_passages("invoice tax", self.passages, limit=2)

            # When dense encoder is available (or cache populated) and only cross-encoder is missing:
            dense_only = LocalHybridRanker(self.cache_dir, encoder=CountingEncoder())
            ordered2 = dense_only.rank_passages("invoice tax", self.passages, limit=2)
            self.assertEqual(ordered2[0], "c")
            self.assertTrue(dense_only.last_stats["degraded"])
            self.assertEqual(dense_only.last_stats["mode"], "dense_lexical_fallback")

    def test_corrupt_cache_blob_is_ignored_as_miss_and_recomputed(self):
        encoder = CountingEncoder()
        ranker = LocalHybridRanker(self.cache_dir, encoder=encoder, cross=CountingCrossEncoder())
        ranker.rank_passages("rollback backup", self.passages, limit=2)
        self.assertEqual(len(encoder.encoded_texts), 6)

        # Corrupt one cached blob in the sidecar SQLite DB
        db_path = self.cache_dir / "embedding-cache.sqlite3"
        target_sha = digest(self.passages["a"].encode("utf-8"))
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE embedding_cache SET vector=? WHERE content_sha256=?",
                (b"\x00\x01", target_sha),
            )
            conn.commit()
        finally:
            conn.close()

        # Next call treats only the corrupted row as a miss and recomputes cleanly
        res = ranker.rank_passages("rollback backup", self.passages, limit=2)
        self.assertEqual(res[0], "a")
        self.assertEqual(ranker.last_stats["cache_hits"], 5)
        self.assertEqual(ranker.last_stats["cache_misses"], 1)
        self.assertEqual(len(encoder.encoded_texts), 7)

    def test_rank_protocol_and_max_chars_key_isolation(self):
        from contextrail.models import Ref
        from contextrail.semantic import SemanticIndex, SemanticNode

        nodes = tuple(SemanticNode(k, Ref(k, 1), digest(v.encode("utf-8")), "paragraph", k) for k, v in self.passages.items())
        index = SemanticIndex("p4-scope", (), nodes, ())
        enc_a = CountingEncoder()
        ranker_a = LocalHybridRanker(self.cache_dir, max_chars=2000, encoder=enc_a, cross=CountingCrossEncoder())
        out_a = ranker_a.rank("rollback backup", index, self.passages, config={"limit": 2})
        self.assertEqual(out_a.ranked[0].node_id, "a")
        self.assertEqual(len(enc_a.encoded_texts), 6)

        # Repeat with same max_chars=2000 -> 0 encodings
        out_a2 = ranker_a.rank("rollback backup", index, self.passages, config={"limit": 2})
        self.assertEqual([c.node_id for c in out_a2.ranked], [c.node_id for c in out_a.ranked])
        self.assertEqual(len(enc_a.encoded_texts), 6)

        # Different max_chars=4000 must miss cache (key includes max_chars!)
        enc_b = CountingEncoder()
        ranker_b = LocalHybridRanker(self.cache_dir, max_chars=4000, encoder=enc_b, cross=CountingCrossEncoder())
        ranker_b.rank("rollback backup", index, self.passages, config={"limit": 2})
        self.assertEqual(len(enc_b.encoded_texts), 6)

    def test_embedding_cache_never_mutates_evidence_store_blobs_or_task_version(self):
        store = Store(Path(self.temp.name) / "rail.sqlite3")
        self.addCleanup(store.close)
        scope = Scope("tenant", "proj", "main", "p4-immutable")
        lease = store.create_task(scope, Target("owner", "host", "model"), "Check immutability", allowed_providers=("host",))
        ref = store.put(scope, lease, "policy", b"rollback release by restoring backup snapshot", expected_revision=0)
        store.add_task_state(
            scope,
            lease,
            kind="decision",
            text="rollback release by restoring backup snapshot",
            sources=(ref,),
        )
        consolidate(store, scope, lease)
        version_before = store.task(scope)["version"]
        blob_before = store.get(scope, ref).content
        tables_before = {
            r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        encoder = CountingEncoder()
        ranker = LocalHybridRanker(self.cache_dir, encoder=encoder, cross=CountingCrossEncoder())
        out1 = preload(store, scope, "owner", "rollback backup", ranker=ranker)
        out2 = preload(store, scope, "owner", "rollback backup", ranker=ranker)
        self.assertEqual([e["text"] for e in out1["entries"]], ["rollback release by restoring backup snapshot"])
        self.assertEqual(out1, out2)
        self.assertEqual(len(encoder.encoded_texts), 2)  # 1 query + 1 passage on first call, 0 on second!
        # Store task version, blob bytes, and schema tables must remain completely untouched!
        self.assertEqual(store.task(scope)["version"], version_before)
        self.assertEqual(store.get(scope, ref).content, blob_before)
        tables_after = {
            r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertEqual(tables_before, tables_after)


if __name__ == "__main__":
    unittest.main()
