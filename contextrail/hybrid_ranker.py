"""Opt-in local retrieval over candidates already authorized by the caller."""
from __future__ import annotations

from array import array
from collections import OrderedDict
from contextlib import contextmanager
from itertools import islice
import math
import os
from pathlib import Path
import sqlite3
import sys
import threading

from .errors import InvalidRequest, Unavailable
from .models import digest, identifier, integer
from .semantic import RankedCandidate, RankingResult, _terms

EMBEDDING = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
RERANKER = "BAAI/bge-reranker-base"
DEFAULT_MAX_CHARS = 4000
DEFAULT_CACHE_MAX_ENTRIES = 10_000
EMBEDDING_CACHE_FILENAME = "embedding-cache.sqlite3"
_HOST_SETTING = object()
_SQLITE_KEY_CHUNK = 250

_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS embedding_cache (
    content_sha256 TEXT NOT NULL,
    model_id TEXT NOT NULL,
    max_chars INTEGER NOT NULL,
    dims INTEGER NOT NULL,
    vector BLOB NOT NULL,
    last_used_seq INTEGER NOT NULL,
    PRIMARY KEY (content_sha256, model_id, max_chars)
);
CREATE INDEX IF NOT EXISTS embedding_cache_lru ON embedding_cache (last_used_seq ASC);
"""


def _pack_float32(vector) -> tuple[int, bytes]:
    arr = array("f", (float(x) for x in vector))
    if not arr or not all(math.isfinite(x) for x in arr):
        raise Unavailable("Encoder returned empty or non-finite vector.")
    if sys.byteorder == "big":
        arr.byteswap()
    return len(arr), arr.tobytes()


def _unpack_float32(raw: bytes, dims: int) -> tuple[float, ...] | None:
    if type(dims) is not int or dims < 1 or not isinstance(raw, (bytes, bytearray, memoryview)):
        return None
    if len(raw) != dims * 4:
        return None
    arr = array("f")
    arr.frombytes(raw)
    if sys.byteorder == "big":
        arr.byteswap()
    if len(arr) != dims or not all(math.isfinite(x) for x in arr):
        return None
    return tuple(arr)


def _validate_sha256(value: str) -> None:
    if not isinstance(value, str) or len(value) != 64:
        raise InvalidRequest("Expected a SHA-256 hex digest.")
    try:
        int(value, 16)
    except ValueError:
        raise InvalidRequest("Expected a SHA-256 hex digest.") from None


class EmbeddingCache:
    """Content-addressed persistent SQLite cache storing compact float32 embeddings.

    Stored exclusively in a derived sidecar database — never mutates immutable
    evidence blobs or alters task versions. Entries are keyed by
    ``(content_sha256, model_id, max_chars)`` with deterministic LRU eviction
    bounded by ``max_entries``.
    """

    def __init__(self, path: str | Path, *, max_entries: int = DEFAULT_CACHE_MAX_ENTRIES):
        integer(max_entries, 1)
        self.path = str(path)
        self.max_entries = max_entries
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._touches = OrderedDict()
        if self.path != ":memory:":
            target = Path(self.path).resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            self.path = str(target)
        with self._connect():
            pass

    @staticmethod
    def content_key(text: str) -> str:
        return digest(text.encode("utf-8"))

    @contextmanager
    def _connect(self):
        # A fork must not reuse the parent's SQLite handle or a locked mutex.
        if self._pid != os.getpid():
            self._pid = os.getpid()
            self._lock = threading.RLock()
            self._db = None
            self._touches.clear()
        with self._lock:
            if self._db is None:
                db = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
                try:
                    if self.path != ":memory:":
                        db.execute("PRAGMA journal_mode=WAL")
                        db.execute("PRAGMA synchronous=NORMAL")
                    db.executescript(_CACHE_SCHEMA)
                except BaseException:
                    db.close()
                    raise
                self._db = db
            yield self._db

    def _flush_touches(self, db):
        seq = db.execute("SELECT coalesce(max(last_used_seq), 0) FROM embedding_cache").fetchone()[0]
        if self._touches:
            db.executemany(
                "UPDATE embedding_cache SET last_used_seq=? WHERE content_sha256=? AND model_id=? AND max_chars=?",
                ((seq + i, *key) for i, key in enumerate(self._touches, 1)),
            )
        return seq + len(self._touches)

    def close(self) -> None:
        if self._pid != os.getpid():
            return
        with self._lock:
            db = self._db
            if db is None:
                return
            try:
                if self._touches and self.path != ":memory:":
                    # Best effort only. Reader shutdown must not wait behind a writer.
                    db.execute("PRAGMA busy_timeout=0")
                    db.execute("BEGIN IMMEDIATE")
                    self._flush_touches(db)
                    db.commit()
            except sqlite3.Error:
                db.rollback()
            finally:
                self._touches.clear()
                db.close()
                self._db = None

    def __del__(self):
        # Release the file handle promptly for callers that do not use 'with'.
        if getattr(self, "_db", None) is not None:
            self.close()

    def __enter__(self) -> "EmbeddingCache":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_many(self, keys) -> dict[tuple[str, str, int], tuple[float, ...]]:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        for sha, model_id, max_chars in unique:
            _validate_sha256(sha)
            identifier(model_id)
            integer(max_chars, 1)
        hits: dict[tuple[str, str, int], tuple[float, ...]] = {}
        with self._connect() as conn:
            iterator = iter(unique)
            while chunk := list(islice(iterator, _SQLITE_KEY_CHUNK)):
                placeholders = ",".join(["(?,?,?)"] * len(chunk))
                params = [item for triple in chunk for item in triple]
                rows = conn.execute(
                    f"SELECT content_sha256, model_id, max_chars, dims, vector "
                    f"FROM embedding_cache WHERE (content_sha256, model_id, max_chars) IN (VALUES {placeholders})",
                    params,
                ).fetchall()
                for sha, model_id, max_chars, dims, blob in rows:
                    vec = _unpack_float32(blob, dims)
                    if vec is not None:
                        hits[(sha, model_id, max_chars)] = vec
            # Pure reads, even when another process owns the write lock.
            # Coalesce repeated hits and apply recency before the next eviction.
            for key in unique:
                if key in hits:
                    self._touches[key] = None
                    self._touches.move_to_end(key)
                    if len(self._touches) > self.max_entries:
                        self._touches.popitem(last=False)
        return hits

    def get(self, content_sha256: str, model_id: str, max_chars: int) -> tuple[float, ...] | None:
        return self.get_many([(content_sha256, model_id, max_chars)]).get((content_sha256, model_id, max_chars))

    def put_many(self, items) -> int:
        prepared = []
        for sha, model_id, max_chars, vector in items:
            _validate_sha256(sha)
            identifier(model_id)
            integer(max_chars, 1)
            dims, blob = _pack_float32(vector)
            prepared.append((sha, model_id, max_chars, dims, blob))
        if not prepared:
            return 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                seq = self._flush_touches(conn)
                rows = []
                for sha, model_id, max_chars, dims, blob in prepared:
                    seq += 1
                    rows.append((sha, model_id, max_chars, dims, blob, seq))
                conn.executemany(
                    "INSERT INTO embedding_cache(content_sha256, model_id, max_chars, dims, vector, last_used_seq) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(content_sha256, model_id, max_chars) DO UPDATE SET "
                    "dims=excluded.dims, vector=excluded.vector, last_used_seq=excluded.last_used_seq",
                    rows,
                )
                total = conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]
                excess = total - self.max_entries
                if excess > 0:
                    conn.execute(
                        "DELETE FROM embedding_cache WHERE rowid IN ("
                        "SELECT rowid FROM embedding_cache ORDER BY last_used_seq ASC LIMIT ?)",
                        (excess,),
                    )
                conn.commit()
                self._touches.clear()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        return len(prepared)

    def put(self, content_sha256: str, model_id: str, max_chars: int, vector) -> None:
        self.put_many([(content_sha256, model_id, max_chars, vector)])

    def count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0])

    def clear(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM embedding_cache")
                conn.commit()
                self._touches.clear()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise


def _cosine_similarities(query_vec, doc_vecs) -> list[float]:
    try:
        import numpy as np

        q = np.asarray(query_vec, dtype=np.float32)
        d = np.asarray(doc_vecs, dtype=np.float32)
        if q.ndim != 1 or d.ndim != 2 or d.shape[1] != q.shape[0] or not np.isfinite(q).all() or not np.isfinite(d).all():
            raise Unavailable("Encoder returned incomplete or non-finite vectors.")
        q_norm = float(np.linalg.norm(q))
        d_norm = np.linalg.norm(d, axis=1)
        denom = np.maximum(d_norm * q_norm, 1e-12)
        return [float(x) for x in (d @ q) / denom]
    except ImportError:
        q = [float(x) for x in query_vec]
        if not q or not all(math.isfinite(x) for x in q):
            raise Unavailable("Encoder returned incomplete or non-finite vectors.")
        q_norm = math.sqrt(sum(x * x for x in q))
        scores = []
        for row in doc_vecs:
            d = [float(x) for x in row]
            if len(d) != len(q) or not all(math.isfinite(x) for x in d):
                raise Unavailable("Encoder returned incomplete or non-finite vectors.")
            d_norm = math.sqrt(sum(x * x for x in d))
            denom = max(d_norm * q_norm, 1e-12)
            scores.append(sum(a * b for a, b in zip(d, q)) / denom)
        return scores


class LocalHybridRanker:
    """Retrieve by lexical and multilingual similarity, then cross-encode the shortlist.

    One instance reuses model sessions and a content-addressed persistent SQLite
    embedding cache in a derived sidecar DB keyed by ``(content_sha256, model_id,
    max_chars)``. Identifiers always originate in the given mapping. Scores exposed
    to the planner encode rank order only. The planner retains responsibility for
    mandatory material.
    """

    def __init__(
        self,
        cache_dir,
        *,
        min_rerank_score=_HOST_SETTING,
        embedding_cache: EmbeddingCache | bool | None = None,
        embedding_cache_path: str | Path | None = None,
        embedding_cache_max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        max_chars: int = DEFAULT_MAX_CHARS,
        model_id: str = EMBEDDING,
        reranker_id: str = RERANKER,
        encoder=None,
        cross=None,
        fallback_to_lexical: bool = True,
    ):
        self.cache_dir = str(Path(cache_dir).expanduser())
        integer(max_chars, 1)
        identifier(model_id)
        identifier(reranker_id)
        if type(fallback_to_lexical) is not bool:
            raise InvalidRequest("fallback_to_lexical must be a boolean.")
        self.max_chars = max_chars
        self.model_id = model_id
        self.reranker_id = reranker_id
        self.encoder = encoder
        self.cross = cross
        self.fallback_to_lexical = fallback_to_lexical
        self.last_stats: dict = {}
        self._owns_cache = False
        if embedding_cache is False:
            self.embedding_cache: EmbeddingCache | None = None
        elif isinstance(embedding_cache, EmbeddingCache):
            self.embedding_cache = embedding_cache
        elif embedding_cache is None:
            sidecar = Path(embedding_cache_path) if embedding_cache_path is not None else Path(self.cache_dir) / EMBEDDING_CACHE_FILENAME
            try:
                self.embedding_cache = EmbeddingCache(sidecar, max_entries=embedding_cache_max_entries)
                self._owns_cache = True
            except (sqlite3.Error, OSError):
                # Read-only or unavailable sidecar path degrades cleanly to uncached embedding.
                self.embedding_cache = None
        else:
            raise InvalidRequest("embedding_cache must be an EmbeddingCache instance, False, or None.")

        # This is the deployed cross-encoder's raw score, not a probability.
        # An explicit None disables even an inherited host threshold.
        if min_rerank_score is _HOST_SETTING:
            min_rerank_score = os.environ.get("RAIL_MIN_RERANK_SCORE", "").strip() or None
        self.min_rerank_score = None
        if min_rerank_score is not None:
            if isinstance(min_rerank_score, bool):
                raise InvalidRequest("The minimum rerank score must be a finite number.")
            try:
                value = float(min_rerank_score)
            except (TypeError, ValueError, OverflowError):
                raise InvalidRequest("The minimum rerank score must be a finite number.") from None
            if not math.isfinite(value):
                raise InvalidRequest("The minimum rerank score must be a finite number.")
            self.min_rerank_score = value

    def close(self) -> None:
        if self._owns_cache and self.embedding_cache is not None:
            self.embedding_cache.close()

    def __enter__(self) -> "LocalHybridRanker":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _model_options(self) -> dict:
        return dict(
            cache_dir=self.cache_dir,
            threads=2,
            providers=["CPUExecutionProvider"],
            local_files_only=True,
            enable_cpu_mem_arena=False,
        )

    def _load_encoder(self) -> None:
        if self.encoder is not None:
            return
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise Unavailable("Install fastembed==0.8.1 in the Rail interpreter to use local semantic ranking.") from exc
        try:
            self.encoder = TextEmbedding(
                self.model_id,
                specific_model_path=os.environ.get("RAIL_DENSE_PATH"),
                **self._model_options(),
            )
        except (ValueError, OSError, RuntimeError) as exc:
            raise Unavailable("Cannot load the local multilingual encoder. Check the selected model cache.") from exc

    def _load_cross(self) -> None:
        if self.cross is not None:
            return
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder
        except ImportError as exc:
            raise Unavailable("Install fastembed==0.8.1 in the Rail interpreter to use local semantic ranking.") from exc
        try:
            self.cross = TextCrossEncoder(
                self.reranker_id,
                specific_model_path=os.environ.get("RAIL_CROSS_PATH"),
                **self._model_options(),
            )
        except (ValueError, OSError, RuntimeError) as exc:
            raise Unavailable("Cannot load the local multilingual reranker. Check the selected model cache.") from exc

    def _load(self) -> None:
        self._load_encoder()
        self._load_cross()

    def _embed_with_cache(self, query: str, ids: list[str], passages: dict[str, str], previews: dict[str, str]):
        query_preview = query[: self.max_chars]
        q_key = (EmbeddingCache.content_key(query), self.model_id, self.max_chars)
        p_keys = {k: (EmbeddingCache.content_key(passages[k]), self.model_id, self.max_chars) for k in ids}
        all_keys = [q_key, *(p_keys[k] for k in ids)]

        cached: dict[tuple[str, str, int], tuple[float, ...]] = {}
        cache_errors = 0
        if self.embedding_cache is not None:
            try:
                cached = self.embedding_cache.get_many(all_keys)
            except (sqlite3.Error, OSError):
                cache_errors += 1
                cached = {}

        cache_hits = sum(1 for key in all_keys if key in cached)
        cache_misses = len(all_keys) - cache_hits

        # Deduplicate missing texts by content key so identical passage bodies encode once.
        missing_ordered: list[tuple[tuple[str, str, int], str]] = []
        seen_missing: set[tuple[str, str, int]] = set()
        if q_key not in cached:
            missing_ordered.append((q_key, query_preview))
            seen_missing.add(q_key)
        for k in ids:
            key = p_keys[k]
            if key not in cached and key not in seen_missing:
                missing_ordered.append((key, previews[k]))
                seen_missing.add(key)

        encoded_texts = 0
        if missing_ordered:
            self._load_encoder()
            texts_to_encode = [text for _, text in missing_ordered]
            raw_vectors = list(self.encoder.embed(texts_to_encode, batch_size=8))
            if len(raw_vectors) != len(missing_ordered):
                raise Unavailable("Encoder returned incomplete or non-finite vectors.")
            encoded_texts = len(raw_vectors)
            new_entries = []
            expected_dims = None
            for (key, _), raw_vec in zip(missing_ordered, raw_vectors):
                dims, blob = _pack_float32(raw_vec)
                if expected_dims is None:
                    expected_dims = dims
                elif dims != expected_dims:
                    raise Unavailable("Encoder returned vectors with inconsistent dimensions.")
                vec = _unpack_float32(blob, dims)
                if vec is None:
                    raise Unavailable("Encoder returned incomplete or non-finite vectors.")
                cached[key] = vec
                new_entries.append((key[0], key[1], key[2], vec))
            if self.embedding_cache is not None and new_entries:
                try:
                    self.embedding_cache.put_many(new_entries)
                except (sqlite3.Error, OSError):
                    cache_errors += 1
                finally:
                    # A one-shot Windows ranker may outlive its temporary model
                    # directory. Drop the writer handle after filling the cache.
                    # Hot reads and caller-managed caches retain their connection.
                    if os.name == "nt" and self._owns_cache and self.embedding_cache.path != ":memory:":
                        self.embedding_cache.close()

        query_vec = cached[q_key]
        doc_vecs = [cached[p_keys[k]] for k in ids]
        stats = {
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "encoded_texts": encoded_texts,
            "cache_errors": cache_errors,
        }
        return query_vec, doc_vecs, stats

    def _diagnostics(self, mode, *, reason=None, **stats):
        backend = {"lexical_fallback": "lexical", "dense_lexical_fallback": "dense_lexical"}.get(mode, mode)
        dense = backend in ("dense_lexical", "hybrid")
        self.last_stats = {
            "mode": mode, "degraded": reason is not None, "effective_backend": backend,
            "model_available": self.encoder is not None,
            "cache_eligible": dense and self.embedding_cache is not None,
            "fallback_reason": reason, "cache_hits": 0, "cache_misses": 0, "encoded_texts": 0,
            **stats,
        }
        if reason is not None:
            self.last_stats["reason"] = reason

    def rank_passages(self, query, passages, *, limit=8):
        if not isinstance(query, str) or len(query) > 4096 or not isinstance(passages, dict):
            raise InvalidRequest("Provide a bounded query and a mapping of scoped passages.")
        if type(limit) is not int or limit < 1 or len(passages) > 512:
            raise InvalidRequest("Ranking requires a positive limit and at most 512 eligible passages.")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in passages.items()):
            raise InvalidRequest("Passage IDs and content must be strings.")
        query = query.strip()
        if not query or not passages:
            self._diagnostics("empty")
            return []
        # A model sees a bounded preview. References in the returned packet still point
        # to the complete original range. Do not score an empty body as semantic evidence.
        ids = sorted(k for k in passages if passages[k].strip())
        if not ids:
            self._diagnostics("empty")
            return []
        previews = {k: passages[k][: self.max_chars] for k in ids}
        terms = set(_terms(query))
        lex = {}
        for term in terms:
            matching = [k for k in ids if term in previews[k].casefold()]
            if not matching:
                continue
            idf = math.log1p((len(ids) - len(matching) + 0.5) / (len(matching) + 0.5))
            for k in matching:
                lex[k] = lex.get(k, 0.0) + idf
        sparse = sorted(lex, key=lambda k: (-lex[k], k))
        limit = min(limit, 32)

        try:
            query_vec, doc_vecs, cache_stats = self._embed_with_cache(query, ids, passages, previews)
        except Unavailable as exc:
            if self.fallback_to_lexical and self.encoder is None:
                self._diagnostics("lexical_fallback", reason=str(exc))
                return sparse[:limit]
            raise

        cos = _cosine_similarities(query_vec, doc_vecs)
        dense = sorted(
            (k for k, s in zip(ids, cos) if s >= 0.20),
            key=dict(zip(ids, (-s for s in cos))).__getitem__,
        )
        # Reciprocal rank fusion bounds the expensive cross-encoder calls. The
        # exact lexical path can nominate symbols even if the encoder missed them.
        shortlist_size = min(32, max(8, 2 * limit))
        fused = {}
        for ordered in (sparse, dense):
            for rank, key in enumerate(ordered[:shortlist_size], 1):
                fused[key] = fused.get(key, 0.0) + 1 / (60 + rank)
        pool = sorted(fused, key=lambda k: (-fused[k], k))[:shortlist_size]
        if not pool:
            self._diagnostics("hybrid", **cache_stats)
            return []

        try:
            self._load_cross()
        except Unavailable as exc:
            if self.fallback_to_lexical and self.cross is None:
                self._diagnostics("dense_lexical_fallback", reason=str(exc), **cache_stats)
                return pool[:limit]
            raise

        scores = [float(s) for s in self.cross.rerank(query[: self.max_chars], [previews[k] for k in pool], batch_size=2)]
        if len(scores) != len(pool) or not all(map(math.isfinite, scores)):
            raise Unavailable("Reranker returned incomplete or non-finite scores.")
        self._diagnostics("hybrid", **cache_stats)
        eligible_scores = (
            (k, s) for k, s in zip(pool, scores) if self.min_rerank_score is None or s >= self.min_rerank_score
        )
        return [k for k, _ in sorted(eligible_scores, key=lambda x: (-x[1], -fused[x[0]], x[0]))[:limit]]

    def rank(self, query, index, texts, *, config=None):
        # Use only index membership. Host-supplied extra texts must never join a pool.
        eligible = {n.id: f"{n.label}\n{texts[n.id]}" for n in index.nodes if texts.get(n.id)}
        ordered = self.rank_passages(query, eligible, limit=(config or {}).get("limit", 8))
        words = _terms(query)
        ranked = tuple(
            RankedCandidate(k, float(len(ordered) - i), tuple(t for t in words if t in eligible[k].casefold()))
            for i, k in enumerate(ordered)
        )
        seen = {t for c in ranked for t in c.matched_terms}
        return RankingResult(ranked, tuple(t for t in words if t not in seen))
