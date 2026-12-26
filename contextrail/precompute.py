"""P7: Idle precomputation and zero-token local speculative prefetch.

Design invariants:
1. Zero Token Cost & Zero Prompt Injection:
   - Neither `IdlePrecomputer` nor `SpeculativePrefetcher` ever calls a model.
   - `SpeculativePrefetcher` ONLY pre-warms a local L2 page cache (`warm_cache`);
     it NEVER injects prefetched pages into prompts or snapshots.
2. Immutability & Sidecar Isolation:
   - All precomputed L1 previews and candidate handoff previews live in a
     derived sidecar SQLite database (`precompute-cache.sqlite3`).
   - Immutable evidence, blobs, snapshots, and `tasks.version` in `Store` are
     NEVER mutated.
3. Exact SHA-256 Parity & Clean Revision Invalidation:
   - Every narrow byte/line read served from `warm_cache` verifies live artifact
     metadata + exact SHA-256 parity and invalidates cleanly whenever an
     artifact revision advances, expires, or is invalidated.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import time
import weakref
from typing import Any, Callable, Mapping

from .context import Compiler
from .errors import BudgetExceeded, IntegrityError, InvalidRequest, NotFound, StaleSnapshot, Unavailable
from .models import (
    Artifact,
    CacheLayout,
    IndexPolicy,
    Packet,
    Ref,
    Scope,
    Target,
    canonical,
    digest,
    identifier,
    integer,
)
from .store import Store
from .taint import IntegrityTaint, TaintLabel


PRECOMPUTE_CACHE_FILENAME = "precompute-cache.sqlite3"
_MAX_L1_SOURCE_BYTES = 1024 * 1024

_SIDECAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS l1_preview_cache (
 scope_key TEXT NOT NULL,
 snapshot TEXT NOT NULL,
 ref_name TEXT NOT NULL,
 ref_revision INTEGER NOT NULL,
 ref_start INTEGER NOT NULL,
 ref_end INTEGER NOT NULL,
 ref_sha256 TEXT NOT NULL,
 budget_profile TEXT NOT NULL,
 l0_text TEXT NOT NULL,
 l1_text TEXT NOT NULL,
 media_type TEXT NOT NULL,
 source_bytes INTEGER NOT NULL,
 created_at REAL NOT NULL,
 expires_at REAL,
 PRIMARY KEY(scope_key, snapshot, ref_name, ref_revision, ref_start, ref_end, ref_sha256, budget_profile)
);
CREATE INDEX IF NOT EXISTS l1_preview_created ON l1_preview_cache(created_at);

CREATE TABLE IF NOT EXISTS handoff_preview_cache (
 scope_key TEXT NOT NULL,
 snapshot TEXT NOT NULL,
 session TEXT NOT NULL,
 budget_profile TEXT NOT NULL,
 budget INTEGER NOT NULL,
 unit TEXT NOT NULL,
 task_version INTEGER NOT NULL,
 packet_sha256 TEXT NOT NULL,
 prefix_digest TEXT,
 stable_digest TEXT,
 packet_body TEXT NOT NULL,
 packet_units INTEGER NOT NULL,
 included_json TEXT NOT NULL,
 omitted_json TEXT NOT NULL,
 reserved INTEGER NOT NULL,
 cache_key TEXT,
 target_json TEXT NOT NULL,
 created_at REAL NOT NULL,
 PRIMARY KEY(scope_key, snapshot, session, budget_profile, budget, unit)
);
CREATE INDEX IF NOT EXISTS handoff_preview_created ON handoff_preview_cache(created_at);

CREATE TABLE IF NOT EXISTS fts_maintenance_log (
 scope_key TEXT PRIMARY KEY,
 last_optimized_at REAL NOT NULL,
 duration_ms REAL NOT NULL,
 status TEXT NOT NULL
);
"""


def default_cache_path(store: Store) -> Path | str:
    """Derive the sidecar `precompute-cache.sqlite3` path alongside `store.db`."""
    try:
        rows = store.db.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return ":memory:"
    for row in rows:
        name = row["name"] if isinstance(row, sqlite3.Row) else row[1]
        filename = row["file"] if isinstance(row, sqlite3.Row) else row[2]
        if name == "main" and filename:
            return Path(filename).resolve().parent / PRECOMPUTE_CACHE_FILENAME
    return ":memory:"


# A reopened sidecar can reuse a live in-process Store. Never obtain an
# authoritative database path from the untrusted derived cache itself.
_LIVE_STORES = weakref.WeakValueDictionary()


class PrecomputeCache:
    """Derived sidecar SQLite cache for L1 previews and candidate handoff previews."""

    def __init__(
        self,
        path: str | Path,
        *,
        store: Store | None = None,
        max_l1_entries: int = 2000,
        max_handoff_entries: int = 64,
        clock: Callable[[], float] = time.time,
    ) -> None:
        integer(max_l1_entries, 1)
        integer(max_handoff_entries, 1)
        self.path = str(path) if str(path) == ":memory:" else str(Path(path).resolve())
        self.store = store
        self.max_l1_entries = max_l1_entries
        self.max_handoff_entries = max_handoff_entries
        self.clock = clock
        self._l1_hits = 0
        self._l1_misses = 0
        self._handoff_hits = 0
        self._handoff_misses = 0

        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            if self.path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("PRAGMA temp_store=MEMORY")
            for stmt in _SIDECAR_SCHEMA.split(";"):
                if stmt.strip():
                    self.db.execute(stmt)
            # Legacy rows have no epoch. Leave them NULL so they always miss.
            self.db.execute("BEGIN IMMEDIATE")
            for table in ("l1_preview_cache", "handoff_preview_cache"):
                if not any(r["name"] == "trust_generation" for r in self.db.execute(f"PRAGMA table_info({table})")):
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN trust_generation INTEGER")
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def bind_store(self, store: Store) -> None:
        self.store = store
        if self.path != ":memory:":
            _LIVE_STORES[self.path] = store

    def __enter__(self) -> "PrecomputeCache":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.db.close()

    @staticmethod
    def _end_sentinel(end: int | None) -> int:
        return -1 if end is None else end

    def put_l1_preview(
        self,
        scope: Scope,
        snapshot: str,
        ref: Ref,
        ref_sha256: str,
        *,
        budget_profile: str = "default",
        l0_text: str,
        l1_text: str,
        media_type: str,
        source_bytes: int,
        expires_at: float | None = None,
        trust_generation: int | None = None,
    ) -> None:
        identifier(snapshot)
        identifier(budget_profile)
        now = self.clock()
        self.db.execute(
            "INSERT OR REPLACE INTO l1_preview_cache("
            "scope_key,snapshot,ref_name,ref_revision,ref_start,ref_end,ref_sha256,"
            "budget_profile,l0_text,l1_text,media_type,source_bytes,created_at,expires_at,trust_generation) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope.key,
                snapshot,
                ref.name,
                ref.revision,
                ref.start,
                self._end_sentinel(ref.end),
                ref_sha256,
                budget_profile,
                l0_text,
                l1_text,
                media_type,
                source_bytes,
                now,
                expires_at,
                trust_generation,
            ),
        )
        self._prune_l1()

    def _prune_l1(self) -> None:
        count = self.db.execute("SELECT COUNT(*) FROM l1_preview_cache").fetchone()[0]
        if count > self.max_l1_entries:
            excess = count - self.max_l1_entries
            self.db.execute(
                "DELETE FROM l1_preview_cache WHERE rowid IN ("
                "SELECT rowid FROM l1_preview_cache ORDER BY created_at ASC LIMIT ?)",
                (excess,),
            )

    def get_l1_preview(
        self,
        scope: Scope,
        snapshot: str,
        ref: Ref,
        ref_sha256: str,
        *,
        budget_profile: str = "default",
    ) -> tuple[str, str] | None:
        row = self.db.execute(
            "SELECT l0_text, l1_text, expires_at, trust_generation FROM l1_preview_cache "
            "WHERE scope_key=? AND snapshot=? AND ref_name=? AND ref_revision=? "
            "AND ref_start=? AND ref_end=? AND ref_sha256=? AND budget_profile=?",
            (
                scope.key,
                snapshot,
                ref.name,
                ref.revision,
                ref.start,
                self._end_sentinel(ref.end),
                ref_sha256,
                budget_profile,
            ),
        ).fetchone()
        if row is None:
            self._l1_misses += 1
            return None
        if row["expires_at"] is not None and row["expires_at"] <= self.clock():
            self.db.execute(
                "DELETE FROM l1_preview_cache "
                "WHERE scope_key=? AND snapshot=? AND ref_name=? AND ref_revision=? "
                "AND ref_start=? AND ref_end=? AND ref_sha256=? AND budget_profile=?",
                (
                    scope.key,
                    snapshot,
                    ref.name,
                    ref.revision,
                    ref.start,
                    self._end_sentinel(ref.end),
                    ref_sha256,
                    budget_profile,
                ),
            )
            self._l1_misses += 1
            return None
        store = self.store or _LIVE_STORES.get(self.path)
        try:
            if (store is None or row["trust_generation"] != store.trust_generation
                    or store.is_artifact_quarantined(scope, ref.name, ref.revision)):
                self._l1_misses += 1
                return None
        except (Unavailable, NotFound, IntegrityError, sqlite3.Error):
            self._l1_misses += 1
            return None
        self._l1_hits += 1
        return (row["l0_text"], row["l1_text"])

    def put_handoff_preview(
        self,
        scope: Scope,
        snapshot: str,
        session: str,
        packet: Packet,
        *,
        task_version: int,
        trust_generation: int | None = None,
        budget_profile: str = "default",
    ) -> None:
        identifier(snapshot)
        identifier(session)
        identifier(budget_profile)
        integer(task_version, 0)
        now = self.clock()
        self.db.execute(
            "INSERT OR REPLACE INTO handoff_preview_cache("
            "scope_key,snapshot,session,budget_profile,budget,unit,task_version,"
            "packet_sha256,prefix_digest,stable_digest,packet_body,packet_units,"
            "included_json,omitted_json,reserved,cache_key,target_json,created_at,trust_generation) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope.key,
                snapshot,
                session,
                budget_profile,
                packet.budget,
                packet.unit,
                task_version,
                packet.sha256,
                packet.prefix_digest,
                packet.stable_digest,
                packet.body,
                packet.units,
                canonical([asdict(r) for r in packet.included]),
                canonical([asdict(r) for r in packet.omitted]),
                packet.reserved,
                packet.cache_key,
                canonical(asdict(packet.target)),
                now,
                trust_generation,
            ),
        )
        count = self.db.execute("SELECT COUNT(*) FROM handoff_preview_cache").fetchone()[0]
        if count > self.max_handoff_entries:
            self.db.execute(
                "DELETE FROM handoff_preview_cache WHERE rowid IN ("
                "SELECT rowid FROM handoff_preview_cache ORDER BY created_at ASC LIMIT ?)",
                (count - self.max_handoff_entries,),
            )

    def get_handoff_preview(
        self,
        store: Store,
        scope: Scope,
        snapshot: str,
        session: str,
        *,
        budget: int,
        unit: str = "utf8_bytes",
        budget_profile: str = "default",
    ) -> Packet | None:
        row = self.db.execute(
            "SELECT * FROM handoff_preview_cache "
            "WHERE scope_key=? AND snapshot=? AND session=? AND budget_profile=? AND budget=? AND unit=?",
            (scope.key, snapshot, session, budget_profile, budget, unit),
        ).fetchone()
        if row is None:
            self._handoff_misses += 1
            return None
        # Verify snapshot currency & integrity against authoritative Store before serving!
        try:
            with store.read_transaction():
                if row["trust_generation"] != store.trust_generation:
                    raise StaleSnapshot("Trust changed since handoff preview was cached.")
                included = tuple(Ref(**r) for r in json.loads(row["included_json"]))
                if any(store.is_artifact_quarantined(scope, r.name, r.revision) for r in included):
                    raise StaleSnapshot("Handoff preview contains quarantined evidence.")
                task = store.task(scope)
                if task["version"] != row["task_version"]:
                    raise StaleSnapshot("Task version advanced since handoff preview was cached.")
                store.load_snapshot(scope, snapshot, require_current=True)
        except (StaleSnapshot, Unavailable, NotFound, IntegrityError):
            self.db.execute(
                "DELETE FROM handoff_preview_cache WHERE scope_key=? AND snapshot=?",
                (scope.key, snapshot),
            )
            self._handoff_misses += 1
            return None
        body = row["packet_body"]
        if digest(body.encode("utf-8")) != row["packet_sha256"]:
            self.db.execute(
                "DELETE FROM handoff_preview_cache WHERE scope_key=? AND snapshot=?",
                (scope.key, snapshot),
            )
            self._handoff_misses += 1
            return None
        self._handoff_hits += 1
        target = Target(**json.loads(row["target_json"]))
        omitted = tuple(Ref(**r) for r in json.loads(row["omitted_json"]))
        return Packet(
            snapshot=snapshot,
            target=target,
            body=body,
            sha256=row["packet_sha256"],
            units=row["packet_units"],
            budget=row["budget"],
            unit=row["unit"],
            included=included,
            omitted=omitted,
            reserved=row["reserved"],
            cache_key=row["cache_key"],
            stable_digest=row["stable_digest"],
            prefix_digest=row["prefix_digest"],
        )

    def record_fts_optimize(self, scope: Scope, *, duration_ms: float, status: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO fts_maintenance_log(scope_key, last_optimized_at, duration_ms, status) "
            "VALUES(?,?,?,?)",
            (scope.key, self.clock(), float(duration_ms), status),
        )

    def invalidate_snapshot(self, scope: Scope, snapshot: str) -> None:
        self.db.execute(
            "DELETE FROM l1_preview_cache WHERE scope_key=? AND snapshot=?",
            (scope.key, snapshot),
        )
        self.db.execute(
            "DELETE FROM handoff_preview_cache WHERE scope_key=? AND snapshot=?",
            (scope.key, snapshot),
        )

    def stats(self) -> dict[str, int]:
        l1_rows = self.db.execute("SELECT COUNT(*) FROM l1_preview_cache").fetchone()[0]
        handoff_rows = self.db.execute("SELECT COUNT(*) FROM handoff_preview_cache").fetchone()[0]
        return {
            "l1_hits": self._l1_hits,
            "l1_misses": self._l1_misses,
            "handoff_hits": self._handoff_hits,
            "handoff_misses": self._handoff_misses,
            "l1_rows": l1_rows,
            "handoff_rows": handoff_rows,
        }


@dataclass(frozen=True)
class IdlePrecomputeReport:
    """Bounded summary of one idle/stop precomputation pass (zero model calls)."""

    snapshot: str
    budget_profile: str
    l1_computed: int
    l1_cache_hits: int
    l1_skipped: int
    handoff_precompiled: bool
    handoff_packet_sha256: str | None
    handoff_status: str
    fts_optimized: bool
    fts_reason: str
    elapsed_ms: float
    budget_exhausted: bool
    task_version_unchanged: bool
    model_calls: int = 0
    tokens_spent: int = 0


class IdlePrecomputer:
    """Bounded idle/Stop-hook precomputer writing only to derived sidecar caches."""

    def __init__(
        self,
        store: Store,
        scope: Scope,
        session: str,
        snapshot: str,
        *,
        cache: PrecomputeCache | None = None,
        cache_path: str | Path | None = None,
        compiler: Compiler | None = None,
        budget_profile: str = "default",
        handoff_budget: int = 16_384,
        idle_budget_ms: float = 250.0,
    ) -> None:
        if not isinstance(store, Store) or not isinstance(scope, Scope):
            raise InvalidRequest("IdlePrecomputer requires a Store and Scope.")
        identifier(session)
        identifier(snapshot)
        identifier(budget_profile)
        integer(handoff_budget, 1)
        if type(idle_budget_ms) not in (int, float) or idle_budget_ms <= 0:
            raise InvalidRequest("idle_budget_ms must be positive.")
        self.store = store
        self.scope = scope
        self.session = session
        self.snapshot = snapshot
        self.compiler = compiler if compiler is not None else Compiler(store)
        self.budget_profile = budget_profile
        self.handoff_budget = handoff_budget
        self.idle_budget_ms = float(idle_budget_ms)
        if cache is not None:
            self.cache = cache
            self._owns_cache = False
        else:
            resolved = cache_path if cache_path is not None else default_cache_path(store)
            self.cache = PrecomputeCache(resolved, clock=store.clock)
            self._owns_cache = True
        self.cache.bind_store(store)

    def __enter__(self) -> "IdlePrecomputer":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_cache:
            self.cache.close()

    def _within_budget(self, started: float) -> bool:
        return (time.perf_counter() - started) * 1000.0 < self.idle_budget_ms

    def run(
        self,
        *,
        prebuild_l1: bool = True,
        precompile_handoff: bool = True,
        optimize_fts: bool = True,
        max_refs: int = 100,
        layout: CacheLayout | None = None,
        index: IndexPolicy | None = None,
        prefer_frequent_reads: bool = True,
    ) -> IdlePrecomputeReport:
        """Execute bounded L1 preview warm-up, handoff preview compile, and FTS optimize."""
        integer(max_refs, 1)
        started = time.perf_counter()
        l1_computed = 0
        l1_cache_hits = 0
        l1_skipped = 0
        handoff_precompiled = False
        handoff_sha: str | None = None
        handoff_status = "skipped"
        fts_optimized = False
        fts_reason = "skipped"
        budget_exhausted = False

        from .layered import extract_layered_excerpts
        from .read_heat import ReadHeat

        with self.store.read_transaction():
            self.store.session(self.scope, self.session)
            generation = self.store.trust_generation
            task_version_before = self.store.task(self.scope)["version"]
            state = self.store.load_snapshot(self.scope, self.snapshot, require_current=True)
            entries = list(state["evidence"])
            if prefer_frequent_reads:
                heat = ReadHeat(self.store, self.scope)
                entries.sort(key=heat.entry_key)

            # 1. Pre-build L1 previews into sidecar SQLite cache.
            if prebuild_l1:
                for entry in entries[:max_refs]:
                    if not self._within_budget(started):
                        budget_exhausted = True
                        break
                    ref = Ref(**entry["ref"])
                    try:
                        artifact = self.store.get(self.scope, ref)
                    except (Unavailable, NotFound, IntegrityError):
                        l1_skipped += 1
                        continue
                    if artifact.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
                        l1_skipped += 1
                        continue
                    if len(artifact.content) > _MAX_L1_SOURCE_BYTES:
                        l1_skipped += 1
                        continue
                    existing = self.cache.get_l1_preview(
                        self.scope,
                        self.snapshot,
                        ref,
                        artifact.sha256,
                        budget_profile=self.budget_profile,
                    )
                    if existing is not None:
                        l1_cache_hits += 1
                        continue
                    try:
                        l0, l1 = extract_layered_excerpts(artifact.content, artifact.media_type)
                    except UnicodeError:
                        l1_skipped += 1
                        continue
                    self.cache.put_l1_preview(
                        self.scope,
                        self.snapshot,
                        ref,
                        artifact.sha256,
                        budget_profile=self.budget_profile,
                        l0_text=l0,
                        l1_text=l1,
                        media_type=artifact.media_type,
                        source_bytes=len(artifact.content),
                        trust_generation=generation,
                    )
                    l1_computed += 1

        # 2. Pre-compile candidate handoff packet preview for fast resume TTFT.
        if precompile_handoff:
            if not self._within_budget(started):
                budget_exhausted = True
                handoff_status = "idle_budget_exhausted"
            else:
                try:
                    pkt = self.compiler.compile(
                        self.scope,
                        self.snapshot,
                        self.session,
                        budget=self.handoff_budget,
                        layout=layout,
                        index=index,
                        prefer_frequent_reads=prefer_frequent_reads,
                        structured_channels=True,
                    )
                    self.cache.put_handoff_preview(
                        self.scope,
                        self.snapshot,
                        self.session,
                        pkt,
                        task_version=task_version_before,
                        trust_generation=generation,
                        budget_profile=self.budget_profile,
                    )
                    handoff_precompiled = True
                    handoff_sha = pkt.sha256
                    handoff_status = "compiled"
                except BudgetExceeded:
                    handoff_status = "budget_exceeded"

        # 3. Non-blocking FTS5 optimize if index exists and idle budget allows.
        if optimize_fts:
            if not self._within_budget(started):
                budget_exhausted = True
                fts_reason = "idle_budget_exhausted"
            elif not getattr(self.store, "fts_available", False):
                fts_reason = "fts5_unavailable"
            else:
                fts_optimized, fts_reason = self._try_optimize_fts()

        task_version_after = self.store.task(self.scope)["version"]
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return IdlePrecomputeReport(
            snapshot=self.snapshot,
            budget_profile=self.budget_profile,
            l1_computed=l1_computed,
            l1_cache_hits=l1_cache_hits,
            l1_skipped=l1_skipped,
            handoff_precompiled=handoff_precompiled,
            handoff_packet_sha256=handoff_sha,
            handoff_status=handoff_status,
            fts_optimized=fts_optimized,
            fts_reason=fts_reason,
            elapsed_ms=elapsed_ms,
            budget_exhausted=budget_exhausted,
            task_version_unchanged=(task_version_after == task_version_before),
            model_calls=0,
            tokens_spent=0,
        )

    def _try_optimize_fts(self) -> tuple[bool, str]:
        db = self.store.db
        try:
            if db.execute("PRAGMA query_only").fetchone()[0]:
                return False, "store_readonly"
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_fts'"
            ).fetchone()
            if exists is None:
                return False, "fts_table_missing"
            if db.in_transaction:
                return False, "transaction_active"
            old_timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            t0 = time.perf_counter()
            try:
                # Non-blocking: busy_timeout=0 ensures idle optimization never stalls foreground writers.
                db.execute("PRAGMA busy_timeout=0")
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO evidence_fts(evidence_fts) VALUES('optimize')")
                db.commit()
            except sqlite3.OperationalError:
                if db.in_transaction:
                    db.rollback()
                return False, "db_busy"
            finally:
                db.execute(f"PRAGMA busy_timeout={int(old_timeout)}")
            dur_ms = (time.perf_counter() - t0) * 1000.0
            self.cache.record_fts_optimize(self.scope, duration_ms=dur_ms, status="optimized")
            return True, "optimized"
        except sqlite3.Error:
            return False, "sqlite_error"

    def get_handoff_preview(
        self,
        *,
        budget: int | None = None,
        budget_profile: str | None = None,
    ) -> Packet | None:
        return self.cache.get_handoff_preview(
            self.store,
            self.scope,
            self.snapshot,
            self.session,
            budget=self.handoff_budget if budget is None else budget,
            unit=self.compiler.unit,
            budget_profile=self.budget_profile if budget_profile is None else budget_profile,
        )


# =============================================================================
# Stack-Trace Speculative Prefetch (Zero Token Cost, Local Warm Cache ONLY)
# =============================================================================

_PYTHON_FILE_RE = re.compile(r'File\s+"([^"\r\n]+)",\s+line\s+(\d+)')
_RUST_ARROW_RE = re.compile(
    r"(?:-->|panicked at|at)\s+([^\s:\(\)\"']+\.rs):(\d+)(?::(\d+))?"
)
_JS_AT_PAREN_RE = re.compile(
    r"\bat\s+(?:[^\(\r\n]+\s+)?\(?((?:file:///|[A-Za-z]:[/\\]|/)?[^\s:\(\)\"']+\.(?:[cm]?[jt]sx?|vue|svelte)):(\d+)(?::(\d+))?\)?"
)
_GO_STACK_RE = re.compile(
    r"(?:^|[\s\t])((?:[A-Za-z]:[/\\]|/)?[^\s:\(\)\"']+\.go):(\d+)(?::(\d+))?(?:\s+\+0x[0-9a-fA-F]+|:|\s|$)",
    re.MULTILINE,
)
_GENERIC_RANGE_RE = re.compile(
    r"(?:^|[\s(\"'\[])((?:[A-Za-z]:[/\\]|/)?(?:[A-Za-z0-9_.\\/-]+/)?[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8})"
    r"(?::(\d+)(?:-(\d+))?(?::(\d+))?|\((\d+),(\d+)\))"
)

_IGNORED_PREFIXES = ("http://", "https://", "node:", "internal/", "<")


@dataclass(frozen=True)
class TraceLocation:
    """Parsed file path and line/range coordinate from a failed command/test output."""

    path: str
    line: int
    end_line: int | None = None
    column: int | None = None
    language: str = "generic"


def _normalize_trace_path(raw: str) -> str | None:
    cleaned = raw.strip().strip("\"'")
    if not cleaned:
        return None
    if cleaned.startswith(_IGNORED_PREFIXES) or (cleaned.startswith("<") and cleaned.endswith(">")):
        return None
    if cleaned.startswith("file:///"):
        rest = cleaned[8:]
        # file:///C:/repo/... -> C:/repo/...; file:///home/... -> /home/...
        if len(rest) >= 2 and rest[1] == ":":
            cleaned = rest
        else:
            cleaned = "/" + rest
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("node:") or "://" in cleaned:
        return None
    return cleaned


def parse_traceback_locations(output: str, *, max_locations: int = 64) -> tuple[TraceLocation, ...]:
    """Parse Python, JS/TS, Go, Rust, and generic path:line[-end] traceback coordinates."""
    if not isinstance(output, str) or not output:
        return ()
    integer(max_locations, 1)

    hits: list[tuple[int, TraceLocation]] = []
    seen_keys: set[tuple[str, int, int | None]] = set()

    def add(pos: int, raw_path: str, line_s: str, end_s: str | None, col_s: str | None, lang: str) -> None:
        norm = _normalize_trace_path(raw_path)
        if norm is None:
            return
        line = int(line_s)
        if line < 1:
            return
        end_line = int(end_s) if end_s is not None else None
        if end_line is not None and end_line < line:
            end_line = line
        col = int(col_s) if col_s is not None else None
        key = (norm, line, end_line)
        if key in seen_keys:
            return
        seen_keys.add(key)
        hits.append((pos, TraceLocation(norm, line, end_line, col, lang)))

    for m in _PYTHON_FILE_RE.finditer(output):
        add(m.start(), m.group(1), m.group(2), None, None, "python")
    for m in _RUST_ARROW_RE.finditer(output):
        add(m.start(), m.group(1), m.group(2), None, m.group(3), "rust")
    for m in _JS_AT_PAREN_RE.finditer(output):
        add(m.start(), m.group(1), m.group(2), None, m.group(3), "javascript")
    for m in _GO_STACK_RE.finditer(output):
        add(m.start(), m.group(1), m.group(2), None, m.group(3), "go")
    for m in _GENERIC_RANGE_RE.finditer(output):
        raw_p = m.group(1)
        if m.group(2) is not None:
            lang = (
                "python"
                if raw_p.endswith(".py")
                else "javascript"
                if raw_p.endswith((".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs"))
                else "go"
                if raw_p.endswith(".go")
                else "rust"
                if raw_p.endswith(".rs")
                else "generic"
            )
            add(m.start(), raw_p, m.group(2), m.group(3), m.group(4), lang)
        elif m.group(5) is not None:
            add(m.start(), raw_p, m.group(5), None, m.group(6), "generic")

    hits.sort(key=lambda item: item[0])
    return tuple(loc for _, loc in hits[:max_locations])


def _compute_line_offsets(content: bytes) -> tuple[int, ...]:
    """Return byte start offset of every 1-indexed line, terminated by len(content)."""
    offsets = [0]
    pos = 0
    size = len(content)
    while pos < size:
        nl = content.find(b"\n", pos)
        if nl < 0:
            break
        pos = nl + 1
        offsets.append(pos)
    if offsets[-1] != size:
        offsets.append(size)
    return tuple(offsets)


@dataclass(frozen=True)
class WarmedPage:
    """One verified full-revision artifact page held in the local L2 warm cache."""

    scope_key: str
    ref: Ref
    sha256: str
    size: int
    media_type: str
    content: bytes
    line_offsets: tuple[int, ...]
    taint: TaintLabel
    expires_at: float | None
    warmed_at: float
    locations: tuple[TraceLocation, ...] = ()
    trust_generation: int | None = None
    store_ref: weakref.ReferenceType[Store] | None = field(default=None, compare=False, repr=False)
    scope: Scope | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class PrefetchReport:
    """Report of one speculative prefetch pass (0 tokens, never injected into prompts)."""

    locations_parsed: tuple[TraceLocation, ...]
    resolved_refs: tuple[Ref, ...]
    warmed_refs: tuple[Ref, ...]
    already_warm_refs: tuple[Ref, ...]
    unresolved_paths: tuple[str, ...]
    skipped_unavailable: tuple[Ref, ...]
    injected_into_prompt: bool = False
    tokens_spent: int = 0
    model_calls: int = 0


class WarmPageCache:
    """Bounded LRU in-memory L2 page cache keyed by (scope_key, name, revision)."""

    def __init__(self, *, max_entries: int = 64, max_bytes: int = 16 * 1024 * 1024) -> None:
        integer(max_entries, 1)
        integer(max_bytes, 1)
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries: OrderedDict[tuple[str, str, int], WarmedPage] = OrderedDict()
        self._bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    def put(self, page: WarmedPage) -> bool:
        if page.size > self.max_bytes:
            return False
        key = (page.scope_key, page.ref.name, page.ref.revision)
        existing = self._entries.pop(key, None)
        if existing is not None:
            self._bytes -= existing.size
        while self._entries and (len(self._entries) >= self.max_entries or self._bytes + page.size > self.max_bytes):
            _, evicted = self._entries.popitem(last=False)
            self._bytes -= evicted.size
        self._entries[key] = page
        self._bytes += page.size
        return True

    def get(self, scope_key: str, name: str, revision: int, *, store: Store | None = None) -> WarmedPage | None:
        key = (scope_key, name, revision)
        page = self._entries.get(key)
        if page is None:
            return None
        owner = page.store_ref() if page.store_ref is not None else None
        if store is not None and store is not owner:
            return None
        if page.store_ref is not None:
            try:
                valid = (owner is not None and page.scope is not None
                         and page.trust_generation == owner.trust_generation
                         and not owner.is_artifact_quarantined(page.scope, name, revision))
            except (Unavailable, NotFound, IntegrityError, sqlite3.Error):
                valid = False
            if not valid:
                self.invalidate(*key)
                return None
        self._entries.move_to_end(key)
        return page

    def contains(self, scope_key: str, ref: Ref) -> bool:
        return self.get(scope_key, ref.name, ref.revision) is not None

    def invalidate(self, scope_key: str, name: str, revision: int | None = None) -> int:
        removed = 0
        for key in list(self._entries.keys()):
            if key[0] == scope_key and key[1] == name and (revision is None or key[2] == revision):
                evicted = self._entries.pop(key)
                self._bytes -= evicted.size
                removed += 1
        return removed

    def invalidate_other_revisions(self, scope_key: str, name: str, keep_revision: int) -> int:
        removed = 0
        for key in list(self._entries.keys()):
            if key[0] == scope_key and key[1] == name and key[2] != keep_revision:
                evicted = self._entries.pop(key)
                self._bytes -= evicted.size
                removed += 1
        return removed

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0


class SpeculativePrefetcher:
    """Stack-trace-driven local L2 page prefetcher (0 tokens, never injects into prompts)."""

    def __init__(
        self,
        store: Store,
        scope: Scope,
        *,
        warm_cache: WarmPageCache | None = None,
        workspace_root: str | Path | None = None,
        revision_pointers: Mapping[str, Ref] | None = None,
        max_file_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        if not isinstance(store, Store) or not isinstance(scope, Scope):
            raise InvalidRequest("SpeculativePrefetcher requires a Store and Scope.")
        integer(max_file_bytes, 1)
        self.store = store
        self.scope = scope
        self.warm_cache = warm_cache if warm_cache is not None else WarmPageCache()
        self.workspace_root = (
            Path(workspace_root).resolve().as_posix().rstrip("/")
            if workspace_root is not None
            else None
        )
        self._revision_pointers: dict[str, Ref] = {}
        if revision_pointers:
            for k, v in revision_pointers.items():
                norm = _normalize_trace_path(k)
                if norm and isinstance(v, Ref):
                    self._revision_pointers[norm] = v
        self.max_file_bytes = max_file_bytes
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._hit_bytes = 0

    def _relative_candidates(self, trace_path: str) -> list[str]:
        candidates = [trace_path]
        if self.workspace_root:
            ws_low = self.workspace_root.lower()
            tp_low = trace_path.lower()
            if tp_low.startswith(ws_low + "/"):
                rel = trace_path[len(self.workspace_root) + 1 :]
                if rel and rel not in candidates:
                    candidates.append(rel)
        return candidates

    def _resolve_trace_path(
        self,
        trace_path: str,
        heads: dict[str, int],
        dir_paths: dict[str, tuple[str, int]],
        extra_pointers: Mapping[str, Ref] | None = None,
    ) -> Ref | None:
        pointers = {**self._revision_pointers}
        if extra_pointers:
            for k, v in extra_pointers.items():
                norm = _normalize_trace_path(k)
                if norm and isinstance(v, Ref):
                    pointers[norm] = v

        candidates = self._relative_candidates(trace_path)
        for cand in candidates:
            if cand in pointers:
                ptr = pointers[cand]
                return Ref(ptr.name, ptr.revision)
            if cand in heads:
                return Ref(cand, heads[cand])
            if cand in dir_paths:
                name, rev = dir_paths[cand]
                return Ref(name, rev)

        # Unambiguous path-suffix fallback (e.g. /ci/workspace/src/app.py -> src/app.py).
        suffix_matches: set[Ref] = set()
        for cand in candidates:
            slash_cand = "/" + cand.lstrip("/")
            for head_name, rev in heads.items():
                norm_head = head_name.replace("\\", "/").lstrip("./")
                if slash_cand.endswith("/" + norm_head) or ("/" + norm_head).endswith(slash_cand):
                    suffix_matches.add(Ref(head_name, rev))
            for d_path, (name, rev) in dir_paths.items():
                norm_d = d_path.replace("\\", "/").lstrip("./")
                if slash_cand.endswith("/" + norm_d) or ("/" + norm_d).endswith(slash_cand):
                    suffix_matches.add(Ref(name, rev))
        if len(suffix_matches) == 1:
            return next(iter(suffix_matches))
        return None

    def prefetch_from_output(
        self,
        output: str,
        *,
        revision_pointers: Mapping[str, Ref] | None = None,
    ) -> PrefetchReport:
        """Parse traceback paths from failed output and warm local L2 cache ONLY (0 tokens)."""
        locations = parse_traceback_locations(output)
        if not locations:
            return PrefetchReport((), (), (), (), (), (), injected_into_prompt=False, tokens_spent=0, model_calls=0)

        by_ref_locations: dict[Ref, list[TraceLocation]] = {}
        unresolved: list[str] = []
        resolved_order: list[Ref] = []

        with self.store.read_transaction():
            self.store._task(self.scope)
            generation = self.store.trust_generation
            heads = {
                row["name"]: int(row["revision"])
                for row in self.store.db.execute(
                    "SELECT name, revision FROM heads WHERE scope=?", (self.scope.key,)
                )
            }
            dir_paths: dict[str, tuple[str, int]] = {}
            try:
                for row in self.store.db.execute(
                    "SELECT path, name, revision FROM directory_files WHERE scope=? AND active=1",
                    (self.scope.key,),
                ):
                    dir_paths[row["path"].replace("\\", "/").lstrip("./")] = (row["name"], int(row["revision"]))
            except sqlite3.OperationalError:
                pass

            for loc in locations:
                ref = self._resolve_trace_path(loc.path, heads, dir_paths, extra_pointers=revision_pointers)
                if ref is None:
                    if loc.path not in unresolved:
                        unresolved.append(loc.path)
                    continue
                if ref not in by_ref_locations:
                    by_ref_locations[ref] = []
                    resolved_order.append(ref)
                by_ref_locations[ref].append(loc)

            warmed: list[Ref] = []
            already_warm: list[Ref] = []
            skipped: list[Ref] = []

            for ref in resolved_order:
                meta = self._fetch_artifact_meta(ref)
                if meta is None or meta["invalidated"] or (
                    meta["expires"] is not None and meta["expires"] <= self.store.clock()
                ):
                    skipped.append(ref)
                    continue
                if meta["size"] > self.max_file_bytes:
                    skipped.append(ref)
                    continue
                existing = self.warm_cache.get(self.scope.key, ref.name, ref.revision, store=self.store)
                if (existing is not None and existing.trust_generation == generation
                        and existing.sha256 == meta["sha256"]):
                    already_warm.append(ref)
                    continue
                try:
                    artifact = self.store.get(self.scope, Ref(ref.name, ref.revision))
                except (Unavailable, NotFound, IntegrityError):
                    skipped.append(ref)
                    continue
                if artifact.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
                    skipped.append(ref)
                    continue
                # Drop older cached revisions for this artifact name when warming a newer revision.
                self._invalidations += self.warm_cache.invalidate_other_revisions(
                    self.scope.key, ref.name, ref.revision
                )
                page = WarmedPage(
                    scope_key=self.scope.key,
                    ref=Ref(ref.name, ref.revision),
                    sha256=artifact.sha256,
                    size=artifact.size,
                    media_type=artifact.media_type,
                    content=artifact.content,
                    line_offsets=_compute_line_offsets(artifact.content),
                    taint=artifact.taint,
                    expires_at=meta["expires"],
                    warmed_at=self.store.clock(),
                    store_ref=weakref.ref(self.store),
                    scope=self.scope,
                    trust_generation=generation,
                    locations=tuple(by_ref_locations[ref]),
                )
                if self.warm_cache.put(page):
                    warmed.append(ref)

        return PrefetchReport(
            locations_parsed=locations,
            resolved_refs=tuple(resolved_order),
            warmed_refs=tuple(warmed),
            already_warm_refs=tuple(already_warm),
            unresolved_paths=tuple(unresolved),
            skipped_unavailable=tuple(skipped),
            injected_into_prompt=False,
            tokens_spent=0,
            model_calls=0,
        )

    def _fetch_artifact_meta(self, ref: Ref) -> sqlite3.Row | None:
        return self.store.db.execute(
            "SELECT a.sha256, a.size, a.media_type, a.invalidated, a.expires, h.revision AS head_revision "
            "FROM artifacts a "
            "LEFT JOIN heads h ON h.scope=a.scope AND h.name=a.name "
            "WHERE a.scope=? AND a.name=? AND a.revision=?",
            (self.scope.key, ref.name, ref.revision),
        ).fetchone()

    def _verify_warm_page(self, ref: Ref, *, require_current_head: bool = False) -> WarmedPage | None:
        page = self.warm_cache.get(self.scope.key, ref.name, ref.revision, store=self.store)
        if page is None:
            return None
        meta = self._fetch_artifact_meta(ref)
        if meta is None:
            self._invalidations += self.warm_cache.invalidate(self.scope.key, ref.name, ref.revision)
            return None
        if meta["invalidated"] or (meta["expires"] is not None and meta["expires"] <= self.store.clock()):
            self._invalidations += self.warm_cache.invalidate(self.scope.key, ref.name, ref.revision)
            return None
        if require_current_head and meta["head_revision"] != ref.revision:
            self._invalidations += self.warm_cache.invalidate(self.scope.key, ref.name, ref.revision)
            return None
        if page.sha256 != meta["sha256"] or page.size != meta["size"]:
            self._invalidations += self.warm_cache.invalidate(self.scope.key, ref.name, ref.revision)
            return None
        # Verify exact SHA-256 parity before serving cached bytes.
        if digest(page.content) != page.sha256:
            self._invalidations += self.warm_cache.invalidate(self.scope.key, ref.name, ref.revision)
            return None
        return page

    def read_bytes(self, ref: Ref, *, require_current_head: bool = False) -> tuple[Artifact, bool]:
        """Serve exact narrow byte reads from the warmed full-page cache when valid.

        Returns `(artifact, cache_hit)`. On any miss, revision advance, expiry, or
        invalidation, cleanly evicts stale cache entries and delegates to `Store.get`.
        """
        if not isinstance(ref, Ref):
            raise InvalidRequest("Expected a Ref for read_bytes.")
        page = self._verify_warm_page(ref, require_current_head=require_current_head)
        if page is not None:
            if ref.start > page.size or (ref.end is not None and ref.end > page.size):
                raise InvalidRequest("Evidence byte range is outside the artifact.")
            sliced = page.content[ref.start : ref.end]
            self._hits += 1
            self._hit_bytes += len(sliced)
            return (
                Artifact(
                    ref=ref,
                    sha256=page.sha256,
                    size=page.size,
                    media_type=page.media_type,
                    content=sliced,
                    taint=page.taint,
                ),
                True,
            )
        self._misses += 1
        return self.store.get(self.scope, ref), False

    def read_lines(
        self,
        name_or_ref: str | Ref,
        start_line: int,
        end_line: int | None = None,
        *,
        revision: int | None = None,
    ) -> dict[str, Any]:
        """Serve exact 1-indexed inclusive line slices from the warmed full-page cache."""
        integer(start_line, 1)
        if end_line is not None:
            integer(end_line, start_line)
        if isinstance(name_or_ref, Ref):
            name = name_or_ref.name
            rev = name_or_ref.revision if revision is None else revision
            require_head = False
        elif isinstance(name_or_ref, str) and name_or_ref.strip():
            name = name_or_ref
            if revision is not None:
                integer(revision, 1)
                rev = revision
                require_head = False
            else:
                row = self.store.db.execute(
                    "SELECT revision FROM heads WHERE scope=? AND name=?",
                    (self.scope.key, name),
                ).fetchone()
                if row is None:
                    raise NotFound("Artifact not found in this scope.")
                rev = int(row["revision"])
                self._invalidations += self.warm_cache.invalidate_other_revisions(self.scope.key, name, rev)
                require_head = True
        else:
            raise InvalidRequest("read_lines requires an artifact name or Ref.")

        full_ref = Ref(name, rev)
        page = self._verify_warm_page(full_ref, require_current_head=require_head)
        if page is not None:
            offsets = page.line_offsets
            content = page.content
            art_sha = page.sha256
            cache_hit = True
            self._hits += 1
        else:
            self._misses += 1
            artifact = self.store.get(self.scope, full_ref)
            content = artifact.content
            offsets = _compute_line_offsets(content)
            art_sha = artifact.sha256
            cache_hit = False

        total_lines = max(0, len(offsets) - 1)
        if total_lines == 0:
            byte_start, byte_end = 0, 0
            actual_end_line = 0
        else:
            if start_line > total_lines:
                raise InvalidRequest("Requested start_line exceeds artifact line count.")
            actual_end_line = total_lines if end_line is None else min(end_line, total_lines)
            byte_start = offsets[start_line - 1]
            byte_end = offsets[actual_end_line]

        raw_slice = content[byte_start:byte_end]
        if cache_hit:
            self._hit_bytes += len(raw_slice)
        try:
            text = raw_slice.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidRequest("Requested line slice is not valid UTF-8 text.") from None
        slice_ref = Ref(name, rev, byte_start, byte_end)
        return {
            "ref": asdict(slice_ref),
            "content": text,
            "sha256": digest(raw_slice),
            "artifact_sha256": art_sha,
            "start_line": start_line,
            "end_line": actual_end_line,
            "total_lines": total_lines,
            "cache_hit": cache_hit,
            "tokens_spent": 0,
        }

    def is_warm(self, ref: Ref) -> bool:
        return self.warm_cache.get(self.scope.key, ref.name, ref.revision, store=self.store) is not None

    def stats(self) -> dict[str, Any]:
        return {
            "hits": self._hits,
            "misses": self._misses,
            "invalidations": self._invalidations,
            "hit_bytes": self._hit_bytes,
            "warm_entries": len(self.warm_cache),
            "warm_bytes": self.warm_cache.total_bytes,
            "tokens_spent": 0,
            "injected_into_prompt": False,
        }
