"""Local SQLite evidence store and transactional ownership boundary.

Authentication and authorization are enforced by the authenticated host boundary;
the Store exposes the durable membership data used by that boundary. It is not an
identity provider, encrypted secrets vault, or OS sandbox.
"""

from contextlib import contextmanager
from dataclasses import asdict
import hashlib
from itertools import chain, islice
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Iterator
import uuid

from .errors import AccessDenied, Conflict, IntegrityError, InvalidRequest, NotFound, StaleSnapshot, Unavailable
from .injection_detector import DEFAULT_DOWNRANK_FACTOR, DetectionResult, InjectionDetector, score_bytes
from .models import (Artifact, Compaction, Handoff, Lease, Ref, RequestUsage, Scope, Selection, SelectionGroup,
                     Summary, Target, TaskStateItem, UsageRecord, canonical, digest, identifier, integer, unicode_text)
from .taint import (DEFAULT_SUMMARY_TAINT, DEFAULT_UNTRUSTED_TAINT, DeclassificationRecord, IntegrityTaint,
                    TaintLabel, is_eligible_for_normal_retrieval, join, sanitize_compaction_text)


SCHEMA_V1 = """
CREATE TABLE tasks (
 scope TEXT PRIMARY KEY, identity TEXT NOT NULL, objective TEXT NOT NULL,
 constraints_json TEXT NOT NULL, acceptance_json TEXT NOT NULL, providers_json TEXT NOT NULL,
 version INTEGER NOT NULL, owner TEXT NOT NULL, epoch INTEGER NOT NULL, handoff TEXT
);
CREATE TABLE sessions (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, provider TEXT NOT NULL,
 model TEXT NOT NULL, PRIMARY KEY(scope,id)
);
CREATE TABLE blobs (
 scope TEXT NOT NULL REFERENCES tasks(scope), sha256 TEXT NOT NULL, content BLOB NOT NULL,
 PRIMARY KEY(scope,sha256)
);
CREATE TABLE artifacts (
 scope TEXT NOT NULL REFERENCES tasks(scope), name TEXT NOT NULL, revision INTEGER NOT NULL,
 sha256 TEXT NOT NULL, size INTEGER NOT NULL, media_type TEXT NOT NULL,
 expires REAL, invalidated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,name,revision)
);
CREATE TABLE heads (
 scope TEXT NOT NULL REFERENCES tasks(scope), name TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(scope,name)
);
CREATE TABLE snapshots (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, version INTEGER NOT NULL,
 body TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(scope,id)
);
CREATE TABLE handoffs (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, snapshot TEXT NOT NULL,
 source TEXT NOT NULL, epoch INTEGER NOT NULL, target TEXT NOT NULL, phase TEXT NOT NULL,
 packet_sha256 TEXT, receipt_sha256 TEXT, PRIMARY KEY(scope,id)
);
CREATE TABLE actions (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, state TEXT NOT NULL,
 PRIMARY KEY(scope,id)
);
CREATE TABLE events (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL REFERENCES tasks(scope),
 kind TEXT NOT NULL, at REAL NOT NULL, metadata TEXT NOT NULL
);
"""
SCHEMA_V2 = """
CREATE TABLE identities (
 id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
 email TEXT, display_name TEXT, created_at REAL NOT NULL,
 UNIQUE(issuer,subject)
);
CREATE TABLE tenants (
 id TEXT PRIMARY KEY, created_at REAL NOT NULL
);
CREATE TABLE projects (
 tenant_id TEXT NOT NULL REFERENCES tenants(id), id TEXT NOT NULL,
 created_at REAL NOT NULL, PRIMARY KEY(tenant_id,id)
);
CREATE TABLE tenant_memberships (
 tenant_id TEXT NOT NULL REFERENCES tenants(id), identity_id TEXT NOT NULL REFERENCES identities(id),
 role TEXT NOT NULL CHECK(role IN ('owner','admin','member')), created_at REAL NOT NULL,
 PRIMARY KEY(tenant_id,identity_id)
);
CREATE TABLE project_memberships (
 tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, identity_id TEXT NOT NULL REFERENCES identities(id),
 role TEXT NOT NULL CHECK(role IN ('admin','editor','viewer')), created_at REAL NOT NULL,
 PRIMARY KEY(tenant_id,project_id,identity_id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES projects(tenant_id,id)
);
CREATE TABLE authorization_events (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT, principal_digest TEXT NOT NULL,
 tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, action TEXT NOT NULL,
 decision TEXT NOT NULL CHECK(decision IN ('allow','deny')), at REAL NOT NULL
);
"""
SCHEMA_V3 = """
CREATE TABLE usage_records (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, session TEXT NOT NULL,
 provider TEXT NOT NULL, model TEXT NOT NULL, packet_sha256 TEXT NOT NULL, unit TEXT NOT NULL,
 input_units INTEGER NOT NULL, cached_input_units INTEGER NOT NULL, cache_write_units INTEGER NOT NULL,
 output_units INTEGER NOT NULL, latency_ms INTEGER NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(scope,id), FOREIGN KEY(scope,session) REFERENCES sessions(scope,id)
);
CREATE TABLE compactions (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, snapshot TEXT NOT NULL,
 session TEXT NOT NULL, reason TEXT NOT NULL, phase TEXT NOT NULL, summary_id TEXT,
 PRIMARY KEY(scope,id), FOREIGN KEY(scope,snapshot) REFERENCES snapshots(scope,id),
 FOREIGN KEY(scope,session) REFERENCES sessions(scope,id)
);
CREATE TABLE summaries (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, snapshot TEXT NOT NULL,
 title TEXT NOT NULL, text TEXT NOT NULL, spans_json TEXT NOT NULL, sha256 TEXT NOT NULL,
 created_at REAL NOT NULL, PRIMARY KEY(scope,id), FOREIGN KEY(scope,snapshot) REFERENCES snapshots(scope,id)
);
CREATE INDEX summaries_scope_snapshot ON summaries(scope,snapshot);
CREATE INDEX usage_records_scope_session ON usage_records(scope,session,at);
"""
SCHEMA_V4 = """
CREATE TABLE request_usage (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, session TEXT NOT NULL,
 provider TEXT NOT NULL, model TEXT NOT NULL, model_revision TEXT, request_id TEXT,
 run_id TEXT, attempt INTEGER NOT NULL, packet_sha256 TEXT NOT NULL, snapshot TEXT NOT NULL,
 unit TEXT NOT NULL, input_units INTEGER, cached_input_units INTEGER, cache_write_units INTEGER,
 output_units INTEGER, latency_ms INTEGER, usage_known INTEGER NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(scope,id), FOREIGN KEY(scope,session) REFERENCES sessions(scope,id),
 FOREIGN KEY(scope,snapshot) REFERENCES snapshots(scope,id)
);
CREATE UNIQUE INDEX request_usage_provider_request ON request_usage(scope,provider,request_id)
 WHERE request_id IS NOT NULL;
CREATE INDEX request_usage_scope_session ON request_usage(scope,session,at);
"""
SCHEMA_V5 = """
ALTER TABLE request_usage ADD COLUMN request_digest TEXT;
CREATE INDEX request_usage_scope_request_digest ON request_usage(scope,request_digest);
"""
SCHEMA_V6 = """
CREATE TABLE task_state_items (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
 sources_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active','archived','superseded')),
 inferred INTEGER NOT NULL, supersedes_json TEXT NOT NULL, created_at REAL NOT NULL,
 PRIMARY KEY(scope,id)
);
CREATE INDEX task_state_items_scope_status ON task_state_items(scope,status,created_at);
"""
SCHEMA_V7 = """
CREATE TABLE evidence_index_state (
 scope TEXT NOT NULL REFERENCES tasks(scope), name TEXT NOT NULL, revision INTEGER NOT NULL,
 source_sha256 TEXT NOT NULL, indexer TEXT NOT NULL, status TEXT NOT NULL,
 reason TEXT NOT NULL, spans INTEGER NOT NULL, PRIMARY KEY(scope,name)
);
"""
APPLICATION_ID = 0x43524C31
CORE_SCHEMA_VERSION = 13
SUPPORTED_SCHEMA_VERSIONS = frozenset(range(1, CORE_SCHEMA_VERSION + 1))
SCHEMA_V11 = """
ALTER TABLE request_usage ADD COLUMN timestamp REAL;
ALTER TABLE request_usage ADD COLUMN price_version TEXT;
ALTER TABLE request_usage ADD COLUMN request_cost REAL;
ALTER TABLE request_usage ADD COLUMN ttft_ms INTEGER;
ALTER TABLE request_usage ADD COLUMN tool_calls INTEGER;
ALTER TABLE request_usage ADD COLUMN retries INTEGER;
ALTER TABLE request_usage ADD COLUMN error_code TEXT;
ALTER TABLE request_usage ADD COLUMN strategy TEXT;
"""
SCHEMA_V12 = """
CREATE TABLE IF NOT EXISTS declassifications (
 id TEXT NOT NULL, scope TEXT NOT NULL REFERENCES tasks(scope),
 target_sha256 TEXT NOT NULL, from_taint TEXT NOT NULL, to_taint TEXT NOT NULL,
 actor TEXT NOT NULL, reason TEXT NOT NULL, granted_at REAL NOT NULL, expires_at REAL,
 PRIMARY KEY(scope,id)
);
CREATE INDEX IF NOT EXISTS declassifications_scope_target
 ON declassifications(scope,target_sha256,granted_at);
CREATE TABLE IF NOT EXISTS snapshot_taints (
 scope TEXT NOT NULL REFERENCES tasks(scope), snapshot TEXT NOT NULL,
 name TEXT NOT NULL, revision INTEGER NOT NULL, taint_sha256 TEXT NOT NULL,
 PRIMARY KEY(scope,snapshot,name,revision),
 FOREIGN KEY(scope,snapshot) REFERENCES snapshots(scope,id)
);
CREATE TABLE IF NOT EXISTS completed_reads (
 scope TEXT NOT NULL REFERENCES tasks(scope), id TEXT NOT NULL,
 tool TEXT NOT NULL, args_json TEXT NOT NULL,
 artifact_name TEXT NOT NULL, artifact_revision INTEGER NOT NULL,
 artifact_start INTEGER NOT NULL DEFAULT 0, artifact_end INTEGER,
 sha256 TEXT NOT NULL, recorded_at REAL NOT NULL,
 PRIMARY KEY(scope,id)
);
CREATE INDEX IF NOT EXISTS completed_reads_scope_artifact
 ON completed_reads(scope,artifact_name,artifact_revision);
"""
SCHEMA_V13 = """
CREATE INDEX IF NOT EXISTS trust_events ON events(sequence)
 WHERE kind IN ('taint.quarantined','taint.declassified');
CREATE INDEX IF NOT EXISTS grant_expirations ON declassifications(expires_at) WHERE expires_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS requirement_versions (
 id TEXT NOT NULL, scope TEXT NOT NULL REFERENCES tasks(scope),
 item_key TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
 valid_from REAL NOT NULL, valid_to REAL, recorded_at REAL NOT NULL,
 invalidated_by TEXT, superseded_by TEXT, source_ref_json TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('active','invalidated','superseded')),
 recorded_from REAL NOT NULL, recorded_to REAL,
 CHECK(recorded_to IS NULL OR recorded_to>=recorded_from)
);
CREATE UNIQUE INDEX IF NOT EXISTS requirement_current_id
 ON requirement_versions(scope,id) WHERE recorded_to IS NULL;
CREATE INDEX IF NOT EXISTS requirement_current_valid
 ON requirement_versions(scope,valid_from,recorded_at) WHERE recorded_to IS NULL;
CREATE INDEX IF NOT EXISTS requirement_history_key
 ON requirement_versions(scope,item_key,valid_from,recorded_at);
CREATE INDEX IF NOT EXISTS requirement_history_time
 ON requirement_versions(scope,recorded_from,recorded_to);
CREATE TABLE IF NOT EXISTS artifact_injection_flags (
 scope TEXT NOT NULL REFERENCES tasks(scope), name TEXT NOT NULL, revision INTEGER NOT NULL,
 sha256 TEXT NOT NULL, suspicious_injection INTEGER NOT NULL DEFAULT 0,
 score REAL NOT NULL DEFAULT 0.0, downrank_factor REAL NOT NULL DEFAULT 1.0,
 detector TEXT NOT NULL, matched_patterns_json TEXT NOT NULL,
 reason TEXT NOT NULL, detected_at REAL NOT NULL,
 PRIMARY KEY(scope,name,revision),
 FOREIGN KEY(scope,name,revision) REFERENCES artifacts(scope,name,revision)
);
CREATE INDEX IF NOT EXISTS artifact_injection_flags_scope_suspicious
 ON artifact_injection_flags(scope,suspicious_injection,score DESC);
"""
# Snapshot body schemas this build can read.  v2 adds selection_groups; a body
# whose schema is not listed here is refused by load_snapshot rather than
# silently degraded to individual selections.
SUPPORTED_SNAPSHOT_SCHEMAS = frozenset({"contextrail.snapshot/v1", "contextrail.snapshot/v2"})

_READ_CACHE_BYTES = 8 << 20
_INLINE_WINDOW_SOURCE = 1 << 20
_BLOB_BLOCK = 128 << 10


class WindowTooLarge(InvalidRequest):
    """Carry the verified label so the host can enforce access before size errors."""

    def __init__(self, taint: TaintLabel):
        self.taint = taint
        super().__init__("Requested byte range exceeds the reader limit.")


class _StoreConnection(sqlite3.Connection):
    """Track the one write path SQLite omits from total_changes."""

    cache_verified_reads = True

    def blobopen(self, table, column, row, /, *, readonly=False, name="main"):
        blob = super().blobopen(table, column, row, readonly=readonly, name=name)
        if not readonly:
            # A writable handle can outlive this call and can mutate repeatedly.
            # Normal Store writes use SQL, so only raw handle users lose reuse.
            self.cache_verified_reads = False
        return blob


class Store:
    # Store owns both connections. Suppress indexing's legacy per-instance close hook.
    _derived_close_hooked = True
    _derived_index_conn: sqlite3.Connection | None = None
    readonly = False

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 auto_detect_injection: bool = False,
                 injection_detector: InjectionDetector | None = None):
        self.clock = clock
        self.auto_detect_injection = bool(auto_detect_injection)
        self._injection_detector = injection_detector
        self.db = sqlite3.connect(str(path), timeout=10, isolation_level=None, factory=_StoreConnection)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA temp_store=MEMORY")
            self.db.execute("PRAGMA cache_size=-8000")
            # One connection per thread. BEGIN IMMEDIATE serializes writers across processes.
            with self.transaction():
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                application_id = self.db.execute("PRAGMA application_id").fetchone()[0]
                if version == 0:
                    if application_id != 0 or self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                        raise Conflict("Refusing to initialize a non-ContextRail database.")
                    self._apply_schema(SCHEMA_V1)
                    self._apply_schema(SCHEMA_V3)
                    self._apply_schema(SCHEMA_V4)
                    self._apply_schema(SCHEMA_V5)
                    self._apply_schema(SCHEMA_V6)
                    self._apply_schema(SCHEMA_V7)
                    from .directory_sync import SCHEMA_V8
                    self._apply_schema(SCHEMA_V8)
                    from .timeline import SCHEMA_V9
                    self._apply_schema(SCHEMA_V9)
                    from .accounting import SCHEMA_V10
                    self._apply_schema(SCHEMA_V10)
                    self._apply_schema(SCHEMA_V11)
                    self._apply_schema_v12()
                    self.db.execute(f"PRAGMA user_version={CORE_SCHEMA_VERSION}")
                    self.db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                elif application_id != APPLICATION_ID:
                    raise Conflict("Unsupported database schema version.")
                elif version not in SUPPORTED_SCHEMA_VERSIONS:
                    raise Conflict("Unsupported database schema version.")
                elif version < CORE_SCHEMA_VERSION:
                    if version < 3:
                        self._apply_schema(SCHEMA_V3)
                    if version < 4:
                        self._apply_schema(SCHEMA_V4)
                    if version < 5:
                        self._apply_schema(SCHEMA_V5)
                    if version < 6:
                        self._apply_schema(SCHEMA_V6)
                    if version < 7:
                        self._apply_schema(SCHEMA_V7)
                    if version < 8:
                        from .directory_sync import SCHEMA_V8
                        self._apply_schema(SCHEMA_V8)
                    if version < 9:
                        from .timeline import SCHEMA_V9
                        self._apply_schema(SCHEMA_V9)
                    if version < 10:
                        from .accounting import SCHEMA_V10
                        self._apply_schema(SCHEMA_V10)
                    if version < 11:
                        self._apply_schema(SCHEMA_V11)
                    if version < 12:
                        self._apply_schema_v12()
                    self.db.execute(f"PRAGMA user_version={CORE_SCHEMA_VERSION}")
                self._apply_schema_v13()
                from .indexing import initialize
                initialize(self)
                from .timeline import initialize as initialize_timeline
                initialize_timeline(self)
        except BaseException:
            self.close()
            raise

    @classmethod
    def open_readonly(cls, path: str | Path, *, clock: Callable[[], float] = time.time) -> "Store":
        """Open an already initialized current database without migrations/writes."""
        reader = cls.__new__(cls)
        reader.readonly = True
        reader.clock = clock
        reader.auto_detect_injection = False
        reader._injection_detector = None
        reader.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=10,
                                    isolation_level=None, factory=_StoreConnection)
        try:
            reader.db.row_factory = sqlite3.Row
            reader.db.execute("PRAGMA temp_store=MEMORY")
            reader.db.execute("PRAGMA cache_size=-8000")
            reader.db.execute("PRAGMA query_only=ON")
            version = reader.db.execute("PRAGMA user_version").fetchone()[0]
            application = reader.db.execute("PRAGMA application_id").fetchone()[0]
            if application != APPLICATION_ID or version != CORE_SCHEMA_VERSION:
                raise Conflict("Read workers require an existing current ContextRail database; no migration was attempted.")
            reader._legacy_requirements = not any(
                row["name"] == "recorded_from" for row in reader.db.execute("PRAGMA table_info(requirement_versions)")
            )
            reader.fts_available = reader.db.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_fts'").fetchone() is not None
            reader.readonly_sidecar()
        except BaseException:
            reader.close()
            raise
        return reader

    def readonly_sidecar(self) -> sqlite3.Connection | None:
        """Borrow the reader's existing derived index (mode=ro), or None. Store closes it."""
        if not self.readonly:
            raise InvalidRequest("Read-only index access requires Store.open_readonly().")
        if self._derived_index_conn is None:
            from .indexing import _main_db_path, _open_readonly_sidecar, _sidecar_path
            self._derived_index_conn = _open_readonly_sidecar(self)
            self.trigram_available = self._derived_index_conn is not None
            if self.trigram_available:
                self._derived_index_path = str(_sidecar_path(_main_db_path(self.db)))
        return self._derived_index_conn

    def _apply_schema(self, schema: str) -> None:
        # Executed statement-by-statement (not sqlite3.executescript) on purpose:
        # executescript implicitly COMMITs the open migration transaction, which
        # would break the atomic init/upgrade in __init__. The schema constants
        # must therefore contain no ';' inside string literals or trigger bodies;
        # if a future migration needs one, split it into its own statement rather
        # than relaxing this loop.
        for statement in schema.split(";"):
            if statement.strip():
                self.db.execute(statement)

    def _apply_schema_v12(self) -> None:
        """Idempotent v12 migration: taint columns, conservative legacy backfill, declassifications, ledgers."""
        artifact_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(artifacts)")}
        if "taint_json" not in artifact_cols:
            self.db.execute("ALTER TABLE artifacts ADD COLUMN taint_json TEXT")
        self.db.execute(
            "UPDATE artifacts SET taint_json=? WHERE taint_json IS NULL OR trim(taint_json)=''",
            (DEFAULT_UNTRUSTED_TAINT.to_json(),),
        )
        summary_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(summaries)")}
        if "taint_json" not in summary_cols:
            self.db.execute("ALTER TABLE summaries ADD COLUMN taint_json TEXT")
        self.db.execute(
            "UPDATE summaries SET taint_json=? WHERE taint_json IS NULL OR trim(taint_json)=''",
            (DEFAULT_SUMMARY_TAINT.to_json(),),
        )
        action_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(actions)")}
        for col, col_type in (("tool", "TEXT"), ("args_json", "TEXT"), ("result_digest", "TEXT")):
            if col not in action_cols:
                self.db.execute(f"ALTER TABLE actions ADD COLUMN {col} {col_type}")
        self._apply_schema(SCHEMA_V12)

    _legacy_requirements = False

    def _apply_schema_v13(self) -> None:
        """Expand original v13 inside the migration transaction, including existing v13 stores."""
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(requirement_versions)")}
        legacy = bool(columns) and "recorded_from" not in columns
        if legacy:
            # The old (scope,id) primary key cannot hold multiple transaction intervals.
            self.db.execute("ALTER TABLE requirement_versions RENAME TO legacy_requirements")
        self._apply_schema(SCHEMA_V13)
        if not any(r["name"] == "parent_ids_json" for r in self.db.execute("PRAGMA table_info(summaries)")):
            self.db.execute("ALTER TABLE summaries ADD COLUMN parent_ids_json TEXT")
        if not legacy:
            return
        self.db.execute(
            "INSERT INTO requirement_versions "
            "SELECT id,scope,item_key,kind,text,valid_from,valid_to,recorded_at,invalidated_by,"
            "superseded_by,source_ref_json,status,recorded_at,NULL FROM legacy_requirements ORDER BY rowid"
        )
        # Old writers overwrote valid_to. Recover the original interval only when
        # both creation and closure were audited. Never guess a missing boundary.
        ends = {}
        for event in self.db.execute(
            "SELECT scope,kind,at,metadata FROM events WHERE kind IN "
            "('bitemporal.recorded','bitemporal.superseded','bitemporal.invalidated') ORDER BY sequence"
        ):
            data = json.loads(event["metadata"])
            scope = event["scope"]
            if event["kind"] == "bitemporal.recorded":
                ends[scope, data["item_id"]] = data["valid_to"]
                continue
            at = event["at"]
            if event["kind"] == "bitemporal.superseded":
                ends[scope, data["new_item_id"]] = None
                item = data["old_item_id"]
                # The audit event can trail the successor's transaction timestamp.
                successor = self.db.execute(
                    "SELECT recorded_at FROM requirement_versions "
                    "WHERE scope=? AND id=? AND recorded_to IS NULL", (scope, data["new_item_id"]),
                ).fetchone()
                if successor is not None:
                    at = successor["recorded_at"]
            else:
                item = data["item_id"]
            if (scope, item) not in ends:
                continue
            self.db.execute(
                "UPDATE requirement_versions SET recorded_from=? "
                "WHERE scope=? AND id=? AND recorded_to IS NULL AND status<>'active' AND recorded_at<=?",
                (at, scope, item, at),
            )
            self.db.execute(
                "INSERT INTO requirement_versions "
                "SELECT id,scope,item_key,kind,text,valid_from,?,recorded_at,NULL,NULL,source_ref_json,"
                "'active',recorded_at,? FROM legacy_requirements "
                "WHERE scope=? AND id=? AND status<>'active' AND recorded_at<=?",
                (ends.pop((scope, item)), at, scope, item, at),
            )
        self.db.execute("DROP TABLE legacy_requirements")

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _close_sidecar(self) -> None:
        conn, self._derived_index_conn = self._derived_index_conn, None
        if conn is not None:
            conn.close()

    def close(self) -> None:
        try:
            self._close_sidecar()
        finally:
            self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def read_transaction(self) -> Iterator[None]:
        # A read-only view over a single consistent snapshot. BEGIN DEFERRED takes
        # a shared lock, so pure reads (compile, search) neither serialize behind
        # each other on a write lock nor observe a mid-flight invalidate between
        # the outer SELECT and a per-row get. A concurrent writer still blocks
        # until this read commits, keeping the snapshot consistent.
        self.db.execute("BEGIN DEFERRED")
        # One bounded cache per consistent view. Never carry payloads between requests.
        self._read_cache = {}
        self._read_generation = self.db.total_changes
        self._read_cache_bytes = 0
        self._read_declassifications = None
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._read_cache = None
            self._read_cache_bytes = 0
            self._read_declassifications = None

    def _can_reuse_reads(self) -> bool:
        # A savepoint rollback does not advance total_changes. Never cache
        # provisional visibility or grants after the first write in this view.
        return (getattr(self, "_read_cache", None) is not None and self.db.in_transaction
                and self._read_generation == self.db.total_changes
                and getattr(self.db, "cache_verified_reads", False))

    def _task(self, scope: Scope) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM tasks WHERE scope=?", (scope.key,)).fetchone()
        if row is None:
            raise NotFound("Task not found in this scope.")
        return row

    def task(self, scope: Scope) -> dict:
        row = self._task(scope)
        return {"objective": row["objective"], "constraints": json.loads(row["constraints_json"]),
                "acceptance": json.loads(row["acceptance_json"]), "version": row["version"],
                "owner": row["owner"], "epoch": row["epoch"], "handoff": row["handoff"]}

    def _event(self, scope: Scope, kind: str, **metadata: object) -> None:
        self.db.execute("INSERT INTO events(scope,kind,at,metadata) VALUES(?,?,?,?)",
                        (scope.key, kind, self.clock(), canonical(metadata)))

    def events(self, scope: Scope) -> list[dict]:
        self._task(scope)
        return [{"sequence": r["sequence"], "kind": r["kind"], "at": r["at"],
                 "metadata": json.loads(r["metadata"])} for r in self.db.execute(
                     "SELECT * FROM events WHERE scope=? ORDER BY sequence", (scope.key,))]

    @staticmethod
    def _text_list(values: tuple[str, ...]) -> list[str]:
        if not isinstance(values, (tuple, list)) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise InvalidRequest("Expected a list of nonempty strings.")
        for value in values:
            unicode_text(value)
        return list(values)

    def create_task(self, scope: Scope, target: Target, objective: str, *,
                    constraints: tuple[str, ...] = (), acceptance: tuple[str, ...] = (),
                    allowed_providers: tuple[str, ...]) -> Lease:
        if not isinstance(objective, str) or not objective.strip():
            raise InvalidRequest("Objective must be nonempty.")
        unicode_text(objective)
        providers = sorted(set(self._text_list(allowed_providers)))
        constraints_json = canonical(self._text_list(constraints))
        acceptance_json = canonical(self._text_list(acceptance))
        if target.provider not in providers:
            raise AccessDenied("Provider is not approved for this task.")
        with self.transaction():
            if self.db.execute("SELECT 1 FROM tasks WHERE scope=?", (scope.key,)).fetchone():
                raise Conflict("Task already exists.")
            self.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,0,?,0,NULL)",
                            (scope.key, canonical(asdict(scope)), objective, constraints_json,
                             acceptance_json, canonical(providers), target.session))
            self.db.execute("INSERT INTO sessions VALUES(?,?,?,?)",
                            (scope.key, target.session, target.provider, target.model))
            self._event(scope, "task.created")
        return Lease(target.session, 0)

    def _lease(self, scope: Scope, lease: Lease, *, frozen_ok: bool = False) -> sqlite3.Row:
        task = self._task(scope)
        if task["owner"] != lease.session or task["epoch"] != lease.epoch:
            raise AccessDenied("The session lease is stale or is not the task owner.")
        if task["handoff"] is not None and not frozen_ok:
            raise Conflict("Task writes are frozen during handoff.")
        return task

    def _enforce_control_plane_write_lock(
        self,
        scope: Scope,
        *,
        source_summary: str | Summary | None = None,
        source_taint: TaintLabel | None = None,
        source_refs: tuple[Ref, ...] = (),
    ) -> None:
        """A2AB-12 control-plane write lock: block integrity > USER_DIRECT from writing task control state."""
        taints_to_check: list[TaintLabel] = []
        if source_summary is not None:
            if isinstance(source_summary, Summary):
                summary_obj = self.summary(scope, source_summary.id)
            elif isinstance(source_summary, str):
                summary_obj = self.summary(scope, source_summary)
            else:
                raise InvalidRequest("source_summary must be a Summary or summary ID.")
            taints_to_check.append(summary_obj.taint)
        if source_taint is not None:
            if not isinstance(source_taint, TaintLabel):
                raise InvalidRequest("source_taint must be a TaintLabel.")
            taints_to_check.append(source_taint)
        if source_refs:
            if not isinstance(source_refs, (tuple, list)) or any(not isinstance(r, Ref) for r in source_refs):
                raise InvalidRequest("source_refs must be a sequence of Ref objects.")
            for ref in source_refs:
                taints_to_check.append(self.get(scope, ref).taint)
        for label in taints_to_check:
            if label.integrity > IntegrityTaint.USER_DIRECT:
                with self.transaction():
                    self._event(scope, "control_plane.write_blocked", source_integrity=label.integrity_name)
                raise AccessDenied(
                    f"Control-plane write lock rejected source with taint '{label.integrity_name}'; "
                    "tainted summaries or external data cannot write task objective, constraints, or acceptance."
                )

    def update_task(self, scope: Scope, lease: Lease, *, expected_version: int, objective: str,
                    constraints: tuple[str, ...], acceptance: tuple[str, ...],
                    source_summary: str | Summary | None = None,
                    source_taint: TaintLabel | None = None,
                    source_refs: tuple[Ref, ...] = ()) -> int:
        """Explicit host-authored requirement revision, invalidating older snapshots."""
        integer(expected_version)
        if not isinstance(objective, str) or not objective.strip():
            raise InvalidRequest("Objective must be nonempty.")
        unicode_text(objective)
        constraints_json = canonical(self._text_list(constraints))
        acceptance_json = canonical(self._text_list(acceptance))
        self._enforce_control_plane_write_lock(
            scope, source_summary=source_summary, source_taint=source_taint, source_refs=source_refs
        )
        with self.transaction():
            task = self._lease(scope, lease)
            if task["version"] != expected_version:
                raise Conflict("Task state changed; reload before updating requirements.")
            self.db.execute("UPDATE tasks SET objective=?,constraints_json=?,acceptance_json=?,version=version+1 WHERE scope=?",
                            (objective, constraints_json, acceptance_json, scope.key))
            self._event(scope, "task.updated", version=expected_version + 1)
        return expected_version + 1

    def session(self, scope: Scope, session: str) -> Target:
        task = self._task(scope)
        row = self.db.execute("SELECT * FROM sessions WHERE scope=? AND id=?", (scope.key, session)).fetchone()
        if row is None or row["provider"] not in json.loads(task["providers_json"]):
            raise AccessDenied("Session is not approved for this scope.")
        return Target(row["id"], row["provider"], row["model"])

    def permit_target(self, scope: Scope, target: Target) -> None:
        """Validate a routing candidate without registering or activating it.

        Registration belongs to the existing handoff transaction, after a host
        has actually chosen to switch.  This method prevents a policy callback
        from proposing a disallowed provider or rebinding a known session.
        """
        if not isinstance(target, Target):
            raise InvalidRequest("Expected a routing target.")
        task = self._task(scope)
        if target.provider not in json.loads(task["providers_json"]):
            raise AccessDenied("Provider is not approved for this task.")
        existing = self.db.execute("SELECT * FROM sessions WHERE scope=? AND id=?", (scope.key, target.session)).fetchone()
        if existing and (existing["provider"] != target.provider or existing["model"] != target.model):
            raise Conflict("Session identity cannot be rebound to another model.")

    def register_reader(self, scope: Scope, lease: Lease, target: Target) -> None:
        """Trusted owner admits a session; writes still require the current owner lease."""
        if not isinstance(target, Target):
            raise InvalidRequest("Expected a reader target.")
        with self.transaction():
            self._lease(scope, lease)
            self.permit_target(scope, target)
            present = self.db.execute("SELECT 1 FROM sessions WHERE scope=? AND id=?", (scope.key, target.session)).fetchone()
            self._register(scope, target)
            if not present:
                self._event(scope, "session.reader_registered", session=target.session)

    def record_routing_decision(self, scope: Scope, *, purpose: str, target: Target,
                                reason: str, estimated_input_units: int) -> None:
        """Audit a policy result without changing ownership or opening a session."""
        identifier(purpose)
        identifier(reason)
        integer(estimated_input_units)
        with self.transaction():
            self.permit_target(scope, target)
            self._event(scope, "routing.decided", purpose=purpose, target=asdict(target), reason=reason,
                        estimated_input_units=estimated_input_units)

    def _register(self, scope: Scope, target: Target) -> None:
        if target.provider not in json.loads(self._task(scope)["providers_json"]):
            raise AccessDenied("Provider is not approved for this task.")
        existing = self.db.execute("SELECT * FROM sessions WHERE scope=? AND id=?", (scope.key, target.session)).fetchone()
        if existing and (existing["provider"] != target.provider or existing["model"] != target.model):
            raise Conflict("Session identity cannot be rebound to another model.")
        self.db.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,?,?)",
                        (scope.key, target.session, target.provider, target.model))

    def put(self, scope: Scope, lease: Lease, name: str, content: bytes, *, expected_revision: int,
            media_type: str = "text/plain; charset=utf-8", expires_at: float | None = None,
            taint: TaintLabel | None = None, caller: str = "host",
            detect_injection: bool | None = None,
            injection_detector: InjectionDetector | None = None,
            downrank_factor: float = DEFAULT_DOWNRANK_FACTOR) -> Ref:
        with self.transaction():
            self._lease(scope, lease)
            return self._put(scope, name, content, expected_revision=expected_revision,
                             media_type=media_type, expires_at=expires_at, taint=taint, caller=caller,
                             detect_injection=detect_injection, injection_detector=injection_detector,
                             downrank_factor=downrank_factor)

    def put_many(self, scope: Scope, lease: Lease, artifacts: list[dict], *, caller: str = "host",
                 detect_injection: bool | None = None,
                 injection_detector: InjectionDetector | None = None,
                 downrank_factor: float = DEFAULT_DOWNRANK_FACTOR) -> tuple[Ref, ...]:
        """Publish a related set atomically, with the same fencing as individual puts."""
        if not isinstance(artifacts, list) or not artifacts:
            raise InvalidRequest("Expected a nonempty artifact batch.")
        allowed = {"name", "content", "expected_revision", "media_type", "expires_at", "taint",
                   "detect_injection", "injection_detector", "downrank_factor"}
        for item in artifacts:
            if not isinstance(item, dict) or not {"name", "content", "expected_revision"} <= item.keys() or item.keys() - allowed:
                raise InvalidRequest("Invalid artifact batch entry.")
        with self.transaction():
            self._lease(scope, lease)
            refs = []
            for item in artifacts:
                opts = {
                    "detect_injection": detect_injection,
                    "injection_detector": injection_detector,
                    "downrank_factor": downrank_factor,
                    **item,
                }
                refs.append(self._put(scope, caller=caller, **opts))
            return tuple(refs)

    def _put(self, scope: Scope, name: str, content: bytes, *, expected_revision: int,
             media_type: str = "text/plain; charset=utf-8", expires_at: float | None = None,
             taint: TaintLabel | None = None, caller: str = "host",
             detect_injection: bool | None = None,
             injection_detector: InjectionDetector | None = None,
             downrank_factor: float = DEFAULT_DOWNRANK_FACTOR) -> Ref:
        """Write within the caller's transaction; never use without lease fencing."""
        identifier(name)
        identifier(media_type)
        integer(expected_revision)
        if not isinstance(content, bytes):
            raise InvalidRequest("Artifact content must be bytes.")
        if expires_at is not None and (type(expires_at) not in (float, int) or not math.isfinite(expires_at)
                                       or expires_at <= self.clock()):
            raise InvalidRequest("Expiry must be a finite future timestamp.")
        if taint is None:
            label = DEFAULT_UNTRUSTED_TAINT
        else:
            if not isinstance(taint, TaintLabel):
                raise InvalidRequest("Artifact taint must be a TaintLabel.")
            if taint.declassified_by is not None:
                raise AccessDenied("Declassification cannot be self-declared on artifact write; use Store.declassify().")
            if taint.integrity <= IntegrityTaint.USER_DIRECT and caller not in ("host", "human"):
                raise AccessDenied("Only trusted host entrypoints may supply HOST_ATTESTED or USER_DIRECT taint.")
            label = taint
        run_detection = (
            getattr(self, "auto_detect_injection", False) if detect_injection is None else bool(detect_injection)
        )
        if run_detection:
            if type(downrank_factor) not in (int, float) or not math.isfinite(downrank_factor) or not 0.0 < float(downrank_factor) <= 1.0:
                raise InvalidRequest("downrank_factor must be a finite float in (0.0, 1.0].")
        sha = digest(content)
        current = self.db.execute("SELECT revision FROM heads WHERE scope=? AND name=?", (scope.key, name)).fetchone()
        if (current[0] if current else 0) != expected_revision:
            raise Conflict("Artifact head changed; reload before writing.")
        revision = expected_revision + 1
        self.db.execute("INSERT OR IGNORE INTO blobs VALUES(?,?,?)", (scope.key, sha, content))
        self.db.execute(
            "INSERT INTO artifacts(scope,name,revision,sha256,size,media_type,expires,invalidated,taint_json) "
            "VALUES(?,?,?,?,?,?,?,0,?)",
            (scope.key, name, revision, sha, len(content), media_type, expires_at, label.to_json()),
        )
        self.db.execute("INSERT INTO heads VALUES(?,?,?) ON CONFLICT(scope,name) DO UPDATE SET revision=excluded.revision",
                        (scope.key, name, revision))
        if run_detection:
            detector = injection_detector if injection_detector is not None else getattr(self, "_injection_detector", None)
            self._record_injection_flag(
                scope, name, revision, sha, content, media_type,
                detector=detector, downrank_factor=float(downrank_factor),
            )
        from .indexing import update
        update(self, scope.key, name, revision, sha, content, media_type)
        from .timeline import update as update_timeline
        update_timeline(self,scope,name,revision,content)
        self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
        self._event(scope, "artifact.created", revision=revision, bytes=len(content),
                    taint_integrity=label.integrity_name)
        return Ref(name, revision)

    def _record_injection_flag(
        self,
        scope: Scope,
        name: str,
        revision: int,
        sha: str,
        content: bytes,
        media_type: str,
        *,
        detector: InjectionDetector | None,
        downrank_factor: float,
    ) -> DetectionResult:
        """S6 defense-in-depth: tag and store downrank metadata without mutating raw bytes or SHA-256."""
        result = score_bytes(content, media_type=media_type, detector=detector)
        effective_downrank = float(downrank_factor) if result.suspicious else 1.0
        now = self.clock()
        self.db.execute(
            "INSERT INTO artifact_injection_flags"
            "(scope,name,revision,sha256,suspicious_injection,score,downrank_factor,detector,matched_patterns_json,reason,detected_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(scope,name,revision) DO UPDATE SET "
            "sha256=excluded.sha256, suspicious_injection=excluded.suspicious_injection, "
            "score=excluded.score, downrank_factor=excluded.downrank_factor, "
            "detector=excluded.detector, matched_patterns_json=excluded.matched_patterns_json, "
            "reason=excluded.reason, detected_at=excluded.detected_at",
            (
                scope.key, name, revision, sha, int(result.suspicious), float(result.score),
                effective_downrank, result.detector, canonical(list(result.matched_patterns)),
                result.reason, now,
            ),
        )
        if result.suspicious:
            self._event(
                scope,
                "artifact.injection_flagged",
                revision=revision,
                sha256=sha,
                score=round(result.score, 4),
                detector=result.detector,
                matched_patterns=list(result.matched_patterns),
                downrank_factor=effective_downrank,
            )
        return result

    def scan_artifact_injection(
        self,
        scope: Scope,
        lease: Lease,
        ref: Ref,
        *,
        injection_detector: InjectionDetector | None = None,
        downrank_factor: float = DEFAULT_DOWNRANK_FACTOR,
    ) -> DetectionResult:
        """Retroactively tag an existing artifact revision without mutating raw bytes or SHA-256."""
        if not isinstance(ref, Ref):
            raise InvalidRequest("Expected a Ref to scan.")
        if type(downrank_factor) not in (int, float) or not math.isfinite(downrank_factor) or not 0.0 < float(downrank_factor) <= 1.0:
            raise InvalidRequest("downrank_factor must be a finite float in (0.0, 1.0].")
        with self.transaction():
            self._lease(scope, lease)
            art = self.get(scope, Ref(ref.name, ref.revision))
            detector = injection_detector if injection_detector is not None else getattr(self, "_injection_detector", None)
            return self._record_injection_flag(
                scope, ref.name, ref.revision, art.sha256, art.content, art.media_type,
                detector=detector, downrank_factor=float(downrank_factor),
            )

    def suspicious_artifacts(self, scope: Scope, *, include_invalidated: bool = False) -> list[dict]:
        """Return metadata for artifacts flagged as suspicious_injection in this scope."""
        self._task(scope)
        now = self.clock()
        clause = "" if include_invalidated else " AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)"
        params: tuple[Any, ...] = (scope.key,) if include_invalidated else (scope.key, now)
        rows = self.db.execute(
            "SELECT f.name,f.revision,f.sha256,f.suspicious_injection,f.score,f.downrank_factor,"
            "f.detector,f.matched_patterns_json,f.reason,f.detected_at "
            "FROM artifact_injection_flags f "
            "JOIN artifacts a ON a.scope=f.scope AND a.name=f.name AND a.revision=f.revision "
            "WHERE f.scope=? AND f.suspicious_injection=1" + clause + " "
            "ORDER BY f.score DESC, f.name ASC, f.revision DESC",
            params,
        ).fetchall()
        return [
            {
                "ref": {"name": row["name"], "revision": row["revision"], "start": 0, "end": None},
                "name": row["name"],
                "revision": row["revision"],
                "sha256": row["sha256"],
                "suspicious_injection": bool(row["suspicious_injection"]),
                "score": float(row["score"]),
                "downrank_factor": float(row["downrank_factor"]),
                "detector": row["detector"],
                "matched_patterns": json.loads(row["matched_patterns_json"]),
                "reason": row["reason"],
                "detected_at": float(row["detected_at"]),
            }
            for row in rows
        ]

    def artifact_injection_metadata(self, scope: Scope, ref: Ref) -> dict | None:
        """Return stored S6 injection-detection metadata for an artifact revision, or None."""
        if not isinstance(ref, Ref):
            raise InvalidRequest("Expected a Ref.")
        self._task(scope)
        row = self.db.execute(
            "SELECT name,revision,sha256,suspicious_injection,score,downrank_factor,"
            "detector,matched_patterns_json,reason,detected_at "
            "FROM artifact_injection_flags WHERE scope=? AND name=? AND revision=?",
            (scope.key, ref.name, ref.revision),
        ).fetchone()
        if row is None:
            return None
        return {
            "ref": {"name": row["name"], "revision": row["revision"], "start": 0, "end": None},
            "name": row["name"],
            "revision": row["revision"],
            "sha256": row["sha256"],
            "suspicious_injection": bool(row["suspicious_injection"]),
            "score": float(row["score"]),
            "downrank_factor": float(row["downrank_factor"]),
            "detector": row["detector"],
            "matched_patterns": json.loads(row["matched_patterns_json"]),
            "reason": row["reason"],
            "detected_at": float(row["detected_at"]),
        }

    def retrieval_downrank_factor(self, scope: Scope, ref: Ref) -> float:
        """Return retrieval weight multiplier (<= 1.0) for an artifact revision."""
        if not isinstance(ref, Ref):
            raise InvalidRequest("Expected a Ref.")
        self._task(scope)
        row = self.db.execute(
            "SELECT suspicious_injection,downrank_factor FROM artifact_injection_flags "
            "WHERE scope=? AND name=? AND revision=?",
            (scope.key, ref.name, ref.revision),
        ).fetchone()
        if row is None or not row["suspicious_injection"]:
            return 1.0
        return float(row["downrank_factor"])

    def _check_available(self, row):
        if row is None or row["sha256"] is None:
            raise NotFound("Artifact not found in this scope.")
        if row["invalidated"] or (row["expires"] is not None and row["expires"] <= self.clock()):
            raise Unavailable("Artifact expired or was invalidated.")

    def _verify_row(self, row):
        self._check_available(row)
        content = row["content"]
        if content is None or digest(content) != row["sha256"] or len(content) != row["size"]:
            raise IntegrityError("Artifact integrity check failed.")
        if "taint_json" in row.keys():
            TaintLabel.from_json(row["taint_json"])

    @property
    def trust_generation(self) -> int:
        """Database-wide cache epoch, including committed grants, quarantines and timed expiry."""
        return self.db.execute(
            "SELECT (SELECT COALESCE(MAX(sequence),0) FROM events "
            "WHERE kind IN ('taint.quarantined','taint.declassified')) + "
            "(SELECT count(*) FROM declassifications WHERE expires_at<=?)", (self.clock(),)
        ).fetchone()[0]

    def effective_taint_for_artifact(self, scope: Scope, name: str, revision: int) -> TaintLabel:
        """Resolve live revision metadata without reading the blob. Missing/unavailable revisions raise."""
        identifier(name)
        integer(revision, 1)
        row = self.db.execute(
            "SELECT sha256,taint_json,expires,invalidated FROM artifacts WHERE scope=? AND name=? AND revision=?",
            (scope.key, name, revision),
        ).fetchone()
        self._check_available(row)
        return self._resolve_taint(scope, row["sha256"], row["taint_json"])

    def is_artifact_quarantined(self, scope: Scope, name: str, revision: int) -> bool:
        return not is_eligible_for_normal_retrieval(self.effective_taint_for_artifact(scope, name, revision))

    def _declassification_rows(self, scope: Scope, sha256: str) -> list[sqlite3.Row]:
        cache = getattr(self, "_read_declassifications", None)
        cache_key = (scope.key, self.db.total_changes)
        reading = self._can_reuse_reads()
        if reading and cache is not None and cache[0] == cache_key:
            return cache[1].get(sha256, [])
        grouped: dict[str, list[sqlite3.Row]] = {}
        # Batch once per read snapshot. Standalone lookups use the digest index.
        target = "" if reading else " AND target_sha256=?"
        try:
            rows = self.db.execute(
                "SELECT id,target_sha256,from_taint,to_taint,actor,reason,granted_at,expires_at "
                "FROM declassifications WHERE scope=?" + target + " ORDER BY target_sha256,granted_at,rowid",
                (scope.key,) if reading else (scope.key, sha256),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # Unmigrated legacy database opened via Store.__new__ before Store(path) migration.
            if "no such table: declassifications" not in str(exc):
                raise
            return []
        if not reading:
            return rows
        for row in rows:
            grouped.setdefault(row["target_sha256"], []).append(row)
        self._read_declassifications = (cache_key, grouped)
        return grouped.get(sha256, [])

    @staticmethod
    def _granted_label(current: TaintLabel, target: TaintLabel, grant_id: str) -> TaintLabel:
        # Construct the entire union so label limits reject an unrepresentable
        # grant before it is recorded, rather than silently losing provenance.
        return TaintLabel(
            integrity=target.integrity,
            confidentiality=current.confidentiality | target.confidentiality,
            observation_provenance=target.observation_provenance,
            lineage=tuple(dict.fromkeys((*current.lineage, *target.lineage))),
            declassified_by=f"human:{grant_id}",
        )

    def _resolve_taint(self, scope: Scope, sha256: str, raw_taint_json: str | TaintLabel) -> TaintLabel:
        current = raw_taint_json if isinstance(raw_taint_json, TaintLabel) else TaintLabel.from_json(raw_taint_json)
        candidates = self._declassification_rows(scope, sha256)
        if not candidates:
            return current
        now = self.clock()
        for row in candidates:
            if row["actor"] != "human" or row["granted_at"] > now:
                continue
            expires_at = row["expires_at"]
            if expires_at is not None and expires_at <= now:
                continue
            from_taint = TaintLabel.from_json(row["from_taint"])
            # Match the actual predecessor grant, not just another label with the same rank.
            if from_taint != current:
                continue
            to_taint = TaintLabel.from_json(row["to_taint"])
            if to_taint.integrity >= current.integrity or to_taint.declassified_by is not None:
                continue
            current = self._granted_label(current, to_taint, row["id"])
        return current

    @staticmethod
    def _check_range(ref, size):
        if ref.start > size or (ref.end is not None and ref.end > size):
            raise InvalidRequest("Evidence byte range is outside the artifact.")

    def _slice(self, scope: Scope, row, ref: Ref, *, content: bytes | None = None,
               max_bytes: int | None = None) -> Artifact:
        if "taint_json" in row.keys():
            label = self._resolve_taint(scope, row["sha256"], row["taint_json"])
        else:
            label = DEFAULT_UNTRUSTED_TAINT
        end = row["size"] if ref.end is None else ref.end
        if max_bytes is not None and end - ref.start > max_bytes:
            raise WindowTooLarge(label)
        if content is None:
            content = row["content"][ref.start:ref.end]
        return Artifact(ref, row["sha256"], row["size"], row["media_type"], content, label)

    def _remember(self, key, row):
        if not self._can_reuse_reads():
            return
        cache = self._read_cache
        # A streamed row retains verified metadata only and still costs one slot.
        retained = row["size"] if row["content"] is not None else 0
        if (len(cache) < 256 and key not in cache
                and self._read_cache_bytes + retained <= _READ_CACHE_BYTES):
            cache[key] = row
            self._read_cache_bytes += retained

    @contextmanager
    def _snapshot_view(self, scope, sid, requested, optional_limit):
        """Share only verified snapshot ranges for the duration of one compile."""
        state = self._snapshot_state(scope, sid, True)
        pages = {}
        oversized = set()
        # Group members can become mandatory through another member. A requested
        # window may need only a few bytes from a much larger source.
        pinned = {(ref.name, ref.revision) for ref in requested}
        for group in state.get("selection_groups", ()):
            pinned.update((item["name"], item["revision"]) for item in group["members"])
        for ref, selection, row in self._snapshot_rows(scope, state, True, sid=sid):
            key = ref.name, ref.revision
            end = row["size"] if ref.end is None else ref.end
            if (optional_limit is not None and not selection["required"] and key not in pinned
                    and end - ref.start > optional_limit):
                oversized.add(ref)
                continue
            pages.setdefault(key, {})[ref] = self._slice(scope, row, ref), row["expires"]
        previous = getattr(self, "_active_pages", None)
        self._active_pages = (scope.key, self.db.total_changes, pages)
        try:
            yield state, oversized
        finally:
            self._active_pages = previous

    def _read_page(self, scope, ref):
        view = getattr(self, "_active_pages", None)
        if view and self.db.in_transaction and view[:2] == (scope.key, self.db.total_changes):
            pages = view[2].get((ref.name, ref.revision), {})
            cached = pages.get(ref)
            if cached is None:
                # Query hits and recovery windows can narrow a snapshot selection.
                from .recovery_ranges import contains
                for parent, (source, expires) in pages.items():
                    if contains(parent, ref):
                        self._check_range(ref, source.size)
                        start = ref.start - parent.start
                        end = None if ref.end is None else ref.end - parent.start
                        cached = (Artifact(ref, source.sha256, source.size, source.media_type,
                                           source.content[start:end], source.taint), expires)
                        break
            if cached is not None:
                artifact, expires = cached
                if expires is not None and expires <= self.clock():
                    raise Unavailable("Artifact expired or was invalidated.")
                return artifact
        return self.get(scope, ref)

    def get(self, scope: Scope, ref: Ref) -> Artifact:
        return self.get_window(scope, ref)[0]

    def get_window(self, scope: Scope, ref: Ref, *, with_line: bool = False,
                   max_bytes: int | None = None) -> tuple[Artifact, int]:
        """Read a verified range, optionally computing its 1-based starting line."""
        if max_bytes is not None:
            integer(max_bytes, 1)
        self._task(scope)
        key = (scope.key, ref.name, ref.revision, self.db.total_changes)
        row = self._read_cache.get(key) if self._can_reuse_reads() else None
        verified = row is not None
        if row is None:
            inline = _READ_CACHE_BYTES if not ref.start and ref.end is None else _INLINE_WINDOW_SOURCE
            # Use the same SELECT to route oversized ranges into verification
            # without bringing the entire source into Python first.
            if max_bytes is not None:
                if ref.end is None:
                    inline = min(inline, ref.start + max_bytes)
                elif ref.end - ref.start > max_bytes:
                    inline = 0
            row = self.db.execute(
                "SELECT a.*,b.rowid AS blob_id,CASE WHEN a.size<=? THEN b.content END AS content "
                "FROM artifacts a LEFT JOIN blobs b ON a.scope=b.scope AND a.sha256=b.sha256 "
                "WHERE a.scope=? AND a.name=? AND a.revision=?", (inline, *key[:3])).fetchone()
        if row is None or row["content"] is None:
            self._check_available(row)
            if row["blob_id"] is None:
                raise IntegrityError("Artifact integrity check failed.")
            if not self.db.in_transaction:
                # Rebind the rowid inside the snapshot. In autocommit another
                # connection could have replaced the row after the first SELECT.
                with self.read_transaction():
                    return self.get_window(scope, ref, with_line=with_line, max_bytes=max_bytes)
            value = self._stream_window(scope, row, ref, with_line, verified, max_bytes)
            if not verified:
                self._remember(key, row)
            return value
        if verified:
            self._check_available(row)
        else:
            self._verify_row(row)
            self._remember(key, row)
        self._check_range(ref, row["size"])
        artifact = self._slice(scope, row, ref, max_bytes=max_bytes)
        line = 1
        if with_line and ref.start:
            from .focused_read import global_line_at
            line = global_line_at(row["content"], ref.start)
        return artifact, line

    def _stream_window(self, scope: Scope, row: sqlite3.Row, ref: Ref,
                       with_line: bool, verified: bool, max_bytes: int | None) -> tuple[Artifact, int]:
        """Verify the whole source once, retaining only the caller's slice.

        Reuse verification only under the enclosing read transaction and its
        change counter. Always resolve live grants and expiry on each request.
        """
        size = row["size"]
        end = size if ref.end is None else ref.end
        # Invalid and over-budget ranges must still fail closed on corruption.
        fits = ref.start <= end <= size and (max_bytes is None or end - ref.start <= max_bytes)
        start, stop = (ref.start, end) if fits else (0, 0)
        line = 1
        if with_line and start:
            from .focused_read import global_line_at
        checksum = None if verified else hashlib.sha256()
        with self.db.blobopen("blobs", "content", row["blob_id"], readonly=True) as blob:
            if len(blob) != size:
                raise IntegrityError("Artifact integrity check failed.")
            last_cr = False
            if verified and not with_line:
                blob.seek(start)
            else:
                remaining = start
                while remaining:
                    chunk = blob.read(min(_BLOB_BLOCK, remaining))
                    if checksum is not None:
                        checksum.update(chunk)
                    if with_line:
                        line += global_line_at(chunk, len(chunk)) - 1
                        if last_cr and chunk.startswith(b"\n"):
                            line -= 1
                        last_cr = chunk.endswith(b"\r")
                    remaining -= len(chunk)
                    del chunk
            content = blob.read(stop - start)
            # The selected range can begin on the LF half of a CRLF.
            if last_cr and (content.startswith(b"\n") or (not content and start < size and blob[start] == 10)):
                line -= 1
            if checksum is not None:
                checksum.update(content)
                while tail := blob.read(_BLOB_BLOCK):
                    checksum.update(tail)
                    del tail
                if checksum.hexdigest() != row["sha256"]:
                    raise IntegrityError("Artifact integrity check failed.")
        self._check_range(ref, size)
        return self._slice(scope, row, ref, content=content, max_bytes=max_bytes), line

    def _revision_rows(self, scope, revisions, *, sid: str | None = None):
        """Stream one row per requested revision, including missing heads and missing blobs."""
        keys = iter(revisions)
        # Two parameters per pair plus scope (and optional sid). Stay below SQLite's legacy 999 limit.
        while batch := list(islice(keys, 400)):
            values = ",".join(["(?,?)"] * len(batch))
            if sid is None:
                yield from self.db.execute(
                    f"WITH wanted(name,revision) AS (VALUES {values}) "
                    "SELECT w.name,w.revision,a.sha256,a.size,a.media_type,a.expires,a.invalidated,a.taint_json,"
                    "h.revision AS head,b.content,NULL AS snapshot_taint_sha256 FROM wanted w "
                    "LEFT JOIN artifacts a ON a.scope=? AND a.name=w.name AND a.revision=w.revision "
                    "LEFT JOIN heads h ON h.scope=a.scope AND h.name=a.name "
                    "LEFT JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256",
                    (*chain.from_iterable(batch), scope.key))
            else:
                yield from self.db.execute(
                    f"WITH wanted(name,revision) AS (VALUES {values}) "
                    "SELECT w.name,w.revision,a.sha256,a.size,a.media_type,a.expires,a.invalidated,a.taint_json,"
                    "h.revision AS head,b.content,st.taint_sha256 AS snapshot_taint_sha256 FROM wanted w "
                    "LEFT JOIN artifacts a ON a.scope=? AND a.name=w.name AND a.revision=w.revision "
                    "LEFT JOIN heads h ON h.scope=a.scope AND h.name=a.name "
                    "LEFT JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256 "
                    "LEFT JOIN snapshot_taints st ON st.scope=a.scope AND st.snapshot=? "
                    "AND st.name=a.name AND st.revision=a.revision",
                    (*chain.from_iterable(batch), scope.key, sid))

    def get_many(self, scope: Scope, refs) -> tuple[Artifact, ...]:
        """Return verified slices in request order, hashing each revision once."""
        self._task(scope)
        by_revision = {}
        refs = tuple(refs)
        for i, ref in enumerate(refs):
            by_revision.setdefault((ref.name, ref.revision), []).append(i)
        result = [None] * len(refs)
        for row in self._revision_rows(scope, by_revision):
            self._verify_row(row)
            for i in by_revision[row["name"], row["revision"]]:
                self._check_range(refs[i], row["size"])
                result[i] = self._slice(scope, row, refs[i])
        return tuple(result)

    def search(self, scope: Scope, query: str, *, limit: int = 20) -> list[Ref]:
        if not isinstance(query, str) or not query.strip():
            raise InvalidRequest("Search query must be nonempty.")
        unicode_text(query)
        integer(limit, 1)
        if limit > 100:
            raise InvalidRequest("Search limit exceeds 100.")
        self._task(scope)
        needle = query.casefold()
        suspicious_weights: dict[tuple[str, int], float] = {}
        try:
            for flag in self.db.execute(
                "SELECT name,revision,downrank_factor FROM artifact_injection_flags "
                "WHERE scope=? AND suspicious_injection=1",
                (scope.key,),
            ):
                suspicious_weights[(flag["name"], flag["revision"])] = float(flag["downrank_factor"])
        except sqlite3.OperationalError:
            suspicious_weights = {}
        if not suspicious_weights:
            results = []
            for row in self._current_rows(scope):
                self._verify_row(row)
                if needle in row["name"].casefold() or needle in row["content"].decode("utf-8", errors="replace").casefold():
                    results.append(Ref(row["name"], row["revision"]))
                    if len(results) == limit:
                        break
            return results
        normal: list[Ref] = []
        downranked: list[tuple[float, str, Ref]] = []
        for row in self._current_rows(scope):
            self._verify_row(row)
            if needle in row["name"].casefold() or needle in row["content"].decode("utf-8", errors="replace").casefold():
                ref = Ref(row["name"], row["revision"])
                factor = suspicious_weights.get((row["name"], row["revision"]))
                if factor is None:
                    normal.append(ref)
                    if len(normal) == limit:
                        return normal
                else:
                    downranked.append((factor, row["name"], ref))
        downranked.sort(key=lambda item: (-item[0], item[1]))
        return (normal + [item[2] for item in downranked])[:limit]

    def _current_rows(self, scope, *, metadata_only=False):
        # Apply eligibility before limits. Metadata-only callers never load blobs.
        content = "" if metadata_only else ",b.content"
        blobs = "" if metadata_only else "LEFT JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256 "
        rows = self.db.execute(
            f"SELECT a.name,a.revision,a.sha256,a.size,a.expires,a.invalidated,a.media_type,a.taint_json{content} "
            "FROM heads h JOIN artifacts a ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision "
            f"{blobs}WHERE h.scope=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?) "
            "ORDER BY h.name", (scope.key, self.clock()))
        default = DEFAULT_UNTRUSTED_TAINT.to_json()
        for row in rows:
            # Human grants can only lower rank. Only a quarantined base could change eligibility.
            raw = row["taint_json"]
            base = DEFAULT_UNTRUSTED_TAINT if raw == default else TaintLabel.from_json(raw)
            if (is_eligible_for_normal_retrieval(base)
                    or is_eligible_for_normal_retrieval(self._resolve_taint(scope, row["sha256"], base))):
                yield row

    def search_indexed(self, scope: Scope, query: str, **options) -> dict:
        from .indexing import search
        return search(self, scope, query, **options)

    def index_status(self, scope: Scope) -> dict:
        from .indexing import status
        with self.read_transaction():
            return status(self, scope)

    def rebuild_index(self, scope: Scope, lease: Lease) -> dict:
        from .indexing import rebuild
        return rebuild(self, scope, lease)

    def current_refs(self, scope: Scope, *, limit: int = 10_000) -> list[Ref]:
        """Return readable current artifact heads in a stable order.

        This is intentionally metadata-only.  Callers that want relevance
        ranking must still load the returned refs through ``get`` so integrity,
        expiry, invalidation, and scope checks remain on the normal read path.
        """
        integer(limit, 1)
        if limit > 10_000:
            raise InvalidRequest("Current artifact limit exceeds 10000.")
        self._task(scope)
        rows = islice(self._current_rows(scope, metadata_only=True), limit)
        return [Ref(row["name"], row["revision"]) for row in rows]

    def current_ref_count(self, scope: Scope) -> int:
        """Count readable current artifact heads without materializing content."""
        self._task(scope)
        return sum(1 for _ in self._current_rows(scope, metadata_only=True))

    def declassify(
        self,
        scope: Scope,
        lease: Lease,
        target: Ref | str,
        *,
        to_taint: TaintLabel,
        actor: str,
        reason: str,
        expires_at: float | None = None,
    ) -> DeclassificationRecord:
        """Explicit human-only declassification bound strictly to (target_sha256, scope)."""
        if actor != "human":
            raise AccessDenied("Only an explicit human actor may declassify tainted data.")
        if not isinstance(to_taint, TaintLabel):
            raise InvalidRequest("Declassification target must be a TaintLabel.")
        if to_taint.declassified_by is not None:
            raise InvalidRequest("Declassification target must not pre-populate declassified_by.")
        if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 1024:
            raise InvalidRequest("Provide a nonempty declassification reason of at most 1024 UTF-8 bytes.")
        unicode_text(reason)
        if expires_at is not None and (
            type(expires_at) not in (float, int) or not math.isfinite(expires_at) or expires_at <= self.clock()
        ):
            raise InvalidRequest("Declassification expiry must be a finite future timestamp.")
        with self.transaction():
            self._lease(scope, lease)
            if isinstance(target, Ref):
                art = self.get(scope, target)
                target_sha = art.sha256
                from_taint = art.taint
            elif isinstance(target, str):
                identifier(target)
                sum_row = self.db.execute(
                    "SELECT sha256 FROM summaries WHERE scope=? AND id=?", (scope.key, target)
                ).fetchone()
                if sum_row is not None:
                    target_sha = sum_row["sha256"]
                    from_taint = self.summary(scope, target).taint
                else:
                    self._sha256(target)
                    art_row = self.db.execute(
                        "SELECT sha256,taint_json FROM artifacts WHERE scope=? AND sha256=? "
                        "AND invalidated=0 ORDER BY revision DESC LIMIT 1",
                        (scope.key, target),
                    ).fetchone()
                    if art_row is None:
                        raise NotFound("Target artifact or summary not found in this scope.")
                    target_sha = art_row["sha256"]
                    from_taint = self._resolve_taint(scope, target_sha, art_row["taint_json"])
            else:
                raise InvalidRequest("Declassification target must be a Ref, summary ID, or SHA-256 digest.")
            if to_taint.integrity >= from_taint.integrity:
                raise InvalidRequest("Declassification must target a strictly lower integrity taint rank.")
            rec_id = uuid.uuid4().hex
            self._granted_label(from_taint, to_taint, rec_id)
            granted_at = self.clock()
            if expires_at is not None and expires_at <= granted_at:
                raise InvalidRequest("Declassification expired before it could be granted.")
            self.db.execute(
                "INSERT INTO declassifications(id,scope,target_sha256,from_taint,to_taint,actor,reason,granted_at,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (rec_id, scope.key, target_sha, from_taint.to_json(), to_taint.to_json(),
                 actor, reason.strip(), granted_at, expires_at),
            )
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(
                scope, "taint.declassified",
                declassification_id=rec_id,
                target_sha256=target_sha,
                from_integrity=from_taint.integrity_name,
                to_integrity=to_taint.integrity_name,
                actor=actor,
                expires_at=expires_at,
            )
            return DeclassificationRecord(
                id=rec_id, scope=scope.key, target_sha256=target_sha,
                from_taint=from_taint, to_taint=to_taint, actor=actor,
                reason=reason.strip(), granted_at=granted_at, expires_at=expires_at,
            )

    def verify_declassification(self, scope: Scope, declassification_id: str) -> DeclassificationRecord:
        identifier(declassification_id)
        self._task(scope)
        row = self.db.execute(
            "SELECT * FROM declassifications WHERE scope=? AND id=?", (scope.key, declassification_id)
        ).fetchone()
        if row is None:
            raise NotFound("Declassification record not found in this scope.")
        if row["actor"] != "human":
            raise AccessDenied("Declassification record was not authorized by a human actor.")
        now = self.clock()
        if row["granted_at"] > now:
            raise Unavailable("Declassification record is not yet active.")
        if row["expires_at"] is not None and row["expires_at"] <= now:
            raise Unavailable("Declassification record has expired.")
        return DeclassificationRecord(
            id=row["id"], scope=row["scope"], target_sha256=row["target_sha256"],
            from_taint=TaintLabel.from_json(row["from_taint"]),
            to_taint=TaintLabel.from_json(row["to_taint"]),
            actor=row["actor"], reason=row["reason"],
            granted_at=row["granted_at"], expires_at=row["expires_at"],
        )

    def quarantine(self, scope: Scope, lease: Lease, ref: Ref, *, reason: str) -> None:
        """Permanently elevate an artifact revision to QUARANTINED_INJECTION and invalidate snapshots."""
        if not isinstance(ref, Ref):
            raise InvalidRequest("Expected a Ref to quarantine.")
        if not isinstance(reason, str) or not reason.strip() or len(reason.encode("utf-8")) > 1024:
            raise InvalidRequest("Provide a nonempty quarantine reason of at most 1024 UTF-8 bytes.")
        unicode_text(reason)
        with self.transaction():
            self._lease(scope, lease)
            art = self.get(scope, ref)
            q_label = TaintLabel(
                integrity=IntegrityTaint.QUARANTINED_INJECTION,
                confidentiality=art.taint.confidentiality,
                observation_provenance=art.taint.observation_provenance,
                lineage=art.taint.lineage,
                declassified_by=None,
            )
            self.db.execute(
                "UPDATE artifacts SET taint_json=? WHERE scope=? AND name=? AND revision=?",
                (q_label.to_json(), scope.key, ref.name, ref.revision),
            )
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(scope, "taint.quarantined", revision=ref.revision, sha256=art.sha256)

    def record_completed_read(
        self,
        scope: Scope,
        lease: Lease,
        *,
        tool: str,
        args: Any,
        ref: Ref,
        read_id: str | None = None,
    ) -> dict:
        """Record a host-executed read tool invocation linked to its stored artifact revision."""
        identifier(tool)
        if not isinstance(ref, Ref):
            raise InvalidRequest("Completed read requires a Ref.")
        if read_id is not None:
            identifier(read_id)
        try:
            args_json = canonical(args)
        except (TypeError, ValueError) as exc:
            raise InvalidRequest("Completed read args must be JSON-serializable.") from exc
        if len(args_json.encode("utf-8")) > 4096:
            raise InvalidRequest("Completed read args exceed 4096 bytes.")
        with self.transaction():
            self._lease(scope, lease)
            rec_id = read_id or uuid.uuid4().hex
            payload = (tool, args_json, ref.name, ref.revision, ref.start, ref.end)
            previous = self.db.execute(
                "SELECT tool,args_json,artifact_name,artifact_revision,artifact_start,artifact_end,sha256 "
                "FROM completed_reads WHERE scope=? AND id=?", (scope.key, rec_id),
            ).fetchone()
            if previous is not None:
                if previous[:6] != payload:
                    raise Conflict("Completed read ID already belongs to a different read in this scope.")
                # Replay the original receipt even after expiry. completed_reads() reports live status.
                return self._read_receipt(rec_id, *previous)
            art = self.get(scope, ref)
            self.db.execute(
                "INSERT INTO completed_reads"
                "(scope,id,tool,args_json,artifact_name,artifact_revision,artifact_start,artifact_end,sha256,recorded_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (scope.key, rec_id, *payload, art.sha256, self.clock()),
            )
            self._event(scope, "read.recorded", tool=tool, sha256=art.sha256)
            return self._read_receipt(rec_id, *payload, art.sha256)

    @staticmethod
    def _read_receipt(rec_id, tool, args_json, name, revision, start, end, sha256):
        return {
            "id": rec_id,
            "tool": tool,
            "args": json.loads(args_json),
            "ref": {"name": name, "revision": revision, "start": start, "end": end},
            "sha256": sha256,
            "current": True,
        }

    def completed_reads(self, scope: Scope) -> list[dict]:
        """Return host-recorded completed reads with live current-head status."""
        self._task(scope)
        return self._completed_reads(scope)

    def _completed_reads(self, scope: Scope) -> list[dict]:
        now = self.clock()
        rows = self.db.execute(
            "SELECT r.id,r.tool,r.args_json,r.artifact_name,r.artifact_revision,r.artifact_start,"
            "r.artifact_end,r.sha256,h.revision AS head_rev,a.invalidated,a.expires "
            "FROM completed_reads r "
            "LEFT JOIN heads h ON h.scope=r.scope AND h.name=r.artifact_name "
            "LEFT JOIN artifacts a ON a.scope=r.scope AND a.name=r.artifact_name AND a.revision=r.artifact_revision "
            "WHERE r.scope=? ORDER BY r.artifact_name,r.artifact_revision,r.tool,r.id",
            (scope.key,),
        ).fetchall()
        result = []
        for row in rows:
            current = bool(
                row["head_rev"] == row["artifact_revision"]
                and row["invalidated"] == 0
                and (row["expires"] is None or row["expires"] > now)
            )
            result.append({
                "tool": row["tool"],
                "args": json.loads(row["args_json"]),
                "ref": {
                    "name": row["artifact_name"],
                    "revision": row["artifact_revision"],
                    "start": row["artifact_start"],
                    "end": row["artifact_end"],
                },
                "sha256": row["sha256"],
                "current": current,
            })
        return result

    def invalidate(self, scope: Scope, lease: Lease, ref: Ref) -> None:
        with self.transaction():
            self._lease(scope, lease)
            self._invalidate(scope, ref)

    def _invalidate(self, scope: Scope, ref: Ref) -> None:
        """Invalidate inside an already lease-fenced owner transaction."""
        changed = self.db.execute("UPDATE artifacts SET invalidated=1 WHERE scope=? AND name=? AND revision=? AND invalidated=0",
                                  (scope.key, ref.name, ref.revision)).rowcount
        if not changed:
            raise NotFound("Active artifact revision not found.")
        from .indexing import invalidate
        invalidate(self, scope.key, ref.name, ref.revision)
        self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
        self._event(scope, "artifact.invalidated")

    def purge(self, scope: Scope) -> int:
        """Reclaim unreferenced/expired payloads, retaining version tombstones.

        Does not claim forensic erasure from SQLite pages or OS backups.
        """
        with self.transaction():
            self._task(scope)
            count = self.db.execute("DELETE FROM blobs WHERE scope=? AND NOT EXISTS (SELECT 1 FROM artifacts a "
                                    "WHERE a.scope=blobs.scope AND a.sha256=blobs.sha256 AND a.invalidated=0 "
                                    "AND (a.expires IS NULL OR a.expires>?))", (scope.key, self.clock())).rowcount
            from .indexing import purge
            purge(self, scope.key)
            from .projection_sources import purge as purge_projections
            purge_projections(self, scope)
            self._event(scope, "artifacts.purged", count=count)
        return count

    def snapshot(self, scope: Scope, lease: Lease, selections: tuple[Selection, ...],
                 *, groups: tuple[SelectionGroup, ...] = ()) -> str:
        with self.transaction():
            return self._snapshot(scope, lease, selections, groups=groups)

    def publish_context(self, scope: Scope, lease: Lease, artifacts: list[dict],
                        selections: tuple[Selection, ...], *, objective: str,
                        constraints: tuple[str, ...], acceptance: tuple[str, ...],
                        expected_version: int, source_ref: Ref,
                        source_summary: str | Summary | None = None,
                        source_taint: TaintLabel | None = None) -> str:
        """Atomically publish a derived context and its source-bound navigation record."""
        integer(expected_version)
        if not isinstance(objective, str) or not objective.strip():
            raise InvalidRequest("Objective must be nonempty.")
        unicode_text(objective)
        constraints_json = canonical(self._text_list(constraints))
        acceptance_json = canonical(self._text_list(acceptance))
        if not isinstance(source_ref, Ref) or not isinstance(artifacts, list) or not artifacts:
            raise InvalidRequest("A publication requires source evidence and artifacts.")
        self._enforce_control_plane_write_lock(
            scope, source_summary=source_summary, source_taint=source_taint
        )
        allowed = {"name", "content", "expected_revision", "media_type", "expires_at", "taint"}
        for item in artifacts:
            if not isinstance(item, dict) or not {"name", "content", "expected_revision"} <= item.keys() or item.keys() - allowed:
                raise InvalidRequest("Invalid publication artifact.")
        with self.transaction():
            task = self._lease(scope, lease)
            if task["version"] != expected_version:
                raise Conflict("Task changed while source context was being prepared; retry from current state.")
            self.db.execute("UPDATE tasks SET objective=?,constraints_json=?,acceptance_json=?,version=version+1 WHERE scope=?",
                            (objective, constraints_json, acceptance_json, scope.key))
            self._event(scope, "task.updated", source="derived_context")
            for item in artifacts:
                self._put(scope, **item)
            self.get(scope, source_ref)
            sid = self._snapshot(scope, lease, selections)
            self._event(scope, "context.published", snapshot=sid, source_ref=asdict(source_ref))
        return sid

    def _snapshot(self, scope: Scope, lease: Lease, selections: tuple[Selection, ...],
                  *, groups: tuple[SelectionGroup, ...] = ()) -> str:
        """Capture inside the caller's write transaction."""
        if not isinstance(selections, (tuple, list)) or any(not isinstance(s, Selection) for s in selections):
            raise InvalidRequest("Expected evidence selections.")
        if len({s.ref for s in selections}) != len(selections):
            raise InvalidRequest("Duplicate evidence references.")
        if not isinstance(groups, (tuple, list)) or any(not isinstance(g, SelectionGroup) for g in groups):
            raise InvalidRequest("Expected selection groups.")
        if len({g.id for g in groups}) != len(groups):
            raise InvalidRequest("Duplicate selection group id.")
        selected_refs = {s.ref for s in selections}
        for group in groups:
            # A group can only bind evidence the snapshot actually selects, so a
            # group member can never smuggle in an unselected artifact revision.
            missing = [ref for ref in group.members if ref not in selected_refs]
            if missing:
                raise InvalidRequest("Selection group references evidence outside the snapshot.")
        task = self._lease(scope, lease)
        evidence = []
        bound_taints: dict[tuple[str, int], str] = {}
        for selection in selections:
            artifact = self.get(scope, selection.ref)
            if not is_eligible_for_normal_retrieval(artifact.taint):
                raise Unavailable("Quarantined artifact cannot be captured in a snapshot.")
            if selection.current:
                self._check_head(scope, selection.ref)
            evidence.append({**asdict(selection), "sha256": artifact.sha256})
            bound_taints[(selection.ref.name, selection.ref.revision)] = digest(
                artifact.taint.to_json().encode("utf-8")
            )
        task_state = [asdict(item) for item in self.task_state(scope)]
        body_map = {"schema": "contextrail.snapshot/v1", "scope": asdict(scope),
                    "version": task["version"], "objective": task["objective"],
                    "constraints": json.loads(task["constraints_json"]),
                    "acceptance": json.loads(task["acceptance_json"]), "task_state": task_state,
                    "evidence": evidence}
        if groups:
            body_map["schema"] = "contextrail.snapshot/v2"
            body_map["selection_groups"] = [asdict(group) for group in groups]
        body = canonical(body_map)
        sid = uuid.uuid4().hex
        self.db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                        (scope.key, sid, task["version"], body, digest(body.encode("utf-8"))))
        if bound_taints and self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='snapshot_taints'"
        ).fetchone() is not None:
            for (art_name, art_rev), taint_sha in bound_taints.items():
                self.db.execute(
                    "INSERT INTO snapshot_taints(scope,snapshot,name,revision,taint_sha256) VALUES(?,?,?,?,?)",
                    (scope.key, sid, art_name, art_rev, taint_sha),
                )
        self._event(scope, "snapshot.created", snapshot=sid)
        return sid

    def _check_head(self, scope: Scope, ref: Ref) -> None:
        row = self.db.execute("SELECT revision FROM heads WHERE scope=? AND name=?", (scope.key, ref.name)).fetchone()
        if row is None or row[0] != ref.revision:
            raise StaleSnapshot("Evidence is no longer the current artifact revision.")

    def _snapshot_record(self, scope: Scope, sid: str) -> tuple[int, dict]:
        row = self.db.execute("SELECT * FROM snapshots WHERE scope=? AND id=?", (scope.key, sid)).fetchone()
        if row is None:
            raise NotFound("Snapshot not found in this scope.")
        if digest(row["body"].encode("utf-8")) != row["sha256"]:
            raise IntegrityError("Snapshot integrity check failed.")
        result = json.loads(row["body"])
        # A snapshot carrying group semantics is a v2 body.  Refuse any schema a
        # reader in this build does not understand rather than ignore its extra
        # fields and load evidence individually, which would break group
        # atomicity.  v1 stays exactly as before.
        if result.get("schema") not in SUPPORTED_SNAPSHOT_SCHEMAS:
            raise IntegrityError("Unsupported snapshot schema version.")
        return row["version"], result

    def load_snapshot(self, scope: Scope, sid: str, *, require_current: bool = True) -> dict:
        state = self._snapshot_state(scope, sid, require_current)
        for ref, _, row in self._snapshot_rows(scope, state, require_current, sid=sid):
            self._remember((scope.key, ref.name, ref.revision, self.db.total_changes), row)
        return state

    def _snapshot_state(self, scope, sid, require_current):
        task = self._task(scope)
        version, result = self._snapshot_record(scope, sid)
        if require_current and task["version"] != version:
            raise StaleSnapshot("Task changed since the snapshot was captured.")
        return result

    def _snapshot_rows(self, scope, result, require_current, *, sid: str | None = None):
        by_revision = {}
        for selection in result["evidence"]:
            ref = Ref(**selection["ref"])
            by_revision.setdefault((ref.name, ref.revision), []).append((ref, selection))
        for row in self._revision_rows(scope, by_revision, sid=sid):
            self._verify_row(row)
            current_taint = self._resolve_taint(scope, row["sha256"], row["taint_json"])
            if not is_eligible_for_normal_retrieval(current_taint):
                raise Unavailable("Snapshot artifact has been quarantined.")
            if require_current and row["snapshot_taint_sha256"] is not None:
                if digest(current_taint.to_json().encode("utf-8")) != row["snapshot_taint_sha256"]:
                    raise StaleSnapshot("Artifact taint changed since the snapshot was captured.")
            key = row["name"], row["revision"]
            for ref, selection in by_revision[key]:
                self._check_range(ref, row["size"])
                if row["sha256"] != selection["sha256"]:
                    raise IntegrityError("Snapshot evidence digest mismatch.")
                if require_current and selection["current"] and row["head"] != ref.revision:
                    raise StaleSnapshot("Evidence is no longer the current artifact revision.")
                yield ref, selection, row

    def snapshot_refs(self, scope: Scope, sid: str, *, offset: int = 0, limit: int = 20,
                      prefer_frequent_reads: bool = False) -> tuple[list[dict], int]:
        """Page snapshot-bound cold metadata without releasing evidence bytes."""
        integer(offset)
        integer(limit, 1)
        if limit > 100:
            raise InvalidRequest("Snapshot index page size exceeds 100.")
        if type(prefer_frequent_reads) is not bool:
            raise InvalidRequest("Read heat ordering requires a boolean.")
        state = self.load_snapshot(scope, sid)
        # Required evidence is already in every compiled packet. The index is
        # for optional/cold candidates only, preventing a page tool from
        # reintroducing mandatory material as navigation noise.
        entries = [entry for entry in state["evidence"] if not entry["required"]]
        if prefer_frequent_reads:
            from .read_heat import ReadHeat, required_group_refs
            required = required_group_refs(state)
            entries = [entry for entry in entries if Ref(**entry["ref"]) not in required]
            entries.sort(key=ReadHeat(self, scope).entry_key)
        else:
            entries.sort(key=lambda e: (not e.get("cache_stable", False), not e["required"],
                                        -e["priority"], canonical(e["ref"])))
        return entries[offset:offset + limit], len(entries)

    @staticmethod
    def _sha256(value: str) -> None:
        if not isinstance(value, str) or len(value) != 64:
            raise InvalidRequest("Expected a SHA-256 hex digest.")
        try:
            int(value, 16)
        except ValueError:
            raise InvalidRequest("Expected a SHA-256 hex digest.") from None

    def record_usage(self, scope: Scope, session: str, *, packet_sha256: str, unit: str,
                     input_units: int, cached_input_units: int = 0, cache_write_units: int = 0,
                     output_units: int = 0, latency_ms: int = 0) -> UsageRecord:
        """Persist host-reported model usage; the core does not invent billing units."""
        self._sha256(packet_sha256)
        identifier(unit)
        for value in (input_units, cached_input_units, cache_write_units, output_units, latency_ms):
            integer(value)
        if cached_input_units > input_units:
            raise InvalidRequest("Cached input units cannot exceed total input units.")
        with self.transaction():
            target = self.session(scope, session)
            usage_id = uuid.uuid4().hex
            at = self.clock()
            self.db.execute("INSERT INTO usage_records VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (scope.key, usage_id, session, target.provider, target.model, packet_sha256, unit,
                             input_units, cached_input_units, cache_write_units, output_units, latency_ms, at))
            self._event(scope, "usage.recorded", session=session, unit=unit, input_units=input_units,
                        cached_input_units=cached_input_units, cache_write_units=cache_write_units,
                        output_units=output_units)
        return UsageRecord(usage_id, session, target.provider, target.model, packet_sha256, unit, input_units,
                           cached_input_units, cache_write_units, output_units, latency_ms, at)

    def usage_totals(self, scope: Scope, *, session: str | None = None) -> dict:
        self._task(scope)
        if session is not None:
            self.session(scope, session)
        clause = " AND session=?" if session is not None else ""
        values = (scope.key, session) if session is not None else (scope.key,)
        units = ("input_units", "cached_input_units", "cache_write_units", "output_units")
        measures = (*units, "latency_ms", "request_cost")
        columns = ", ".join((*units, "latency_ms"))
        sums = ", ".join(f"SUM({field}) AS {field}, COUNT({field}) AS n_{field}" for field in measures)
        rows = self.db.execute(
            f"""WITH ledger AS (
                SELECT unit, {columns}, NULL AS request_cost, 1 AS legacy, 0 AS request_known
                FROM usage_records WHERE scope=?{clause}
                UNION ALL
                SELECT unit, {columns}, request_cost, 0, usage_known
                FROM request_usage WHERE scope=?{clause}
            ) SELECT unit, COUNT(*) AS requests, SUM(legacy) AS legacy, SUM(request_known) AS request_known,
                     {sums}
              FROM ledger GROUP BY unit""", (*values, *values),
        ).fetchall()
        from .accounting import cache_ratio
        by_unit = {}
        for row in rows:
            observed = {field: row[field] for field in measures}
            coverage = {field: row[f"n_{field}"] for field in measures}
            unit_row = {
                "requests": row["requests"], "observed": observed, "observations": coverage,
                **{field: observed[field] if coverage[field] == row["requests"] else None for field in measures},
            }
            unit_row["cache_read_ratio"] = cache_ratio(unit_row["cached_input_units"], unit_row["input_units"])
            unit_row["cache_write_ratio"] = cache_ratio(unit_row["cache_write_units"], unit_row["input_units"])
            by_unit[row["unit"]] = unit_row
        counts = sum(row["requests"] for row in rows)
        legacy = sum(row["legacy"] for row in rows)
        totals = {field: (0 if not rows else rows[0][field] if len(rows) == 1
                          and rows[0][f"n_{field}"] == counts else None) for field in units}
        totals["cache_read_ratio"] = cache_ratio(totals["cached_input_units"], totals["input_units"])
        totals["cache_write_ratio"] = cache_ratio(totals["cache_write_units"], totals["input_units"])
        for field in ("latency_ms", "request_cost"):
            totals[field] = (sum(row[field] for row in rows) if rows and
                             all(row[f"n_{field}"] == row["requests"] for row in rows)
                             else 0 if not rows else None)
        return {**totals, "requests": counts, "aggregate_requests": legacy,
                "request_ledger_requests": counts - legacy,
                "request_ledger_usage_known": sum(row["request_known"] for row in rows),
                "by_unit": by_unit}

    def add_task_state(self, scope: Scope, lease: Lease, *, kind: str, text: str,
                       sources: tuple[Ref, ...] = (), inferred: bool = False,
                       supersedes: tuple[str, ...] = ()) -> TaskStateItem:
        """Persist a compact, current-state fact without losing its provenance.

        ``inferred`` items are explicitly marked.  Factual operational items
        require source spans, so a host cannot accidentally turn an unsupported
        model conclusion into a trusted task fact.
        """
        identifier(kind)
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequest("Task state text must be nonempty.")
        unicode_text(text)
        if not isinstance(sources, tuple) or any(not isinstance(ref, Ref) for ref in sources):
            raise InvalidRequest("Task state sources must be a tuple of references.")
        if not isinstance(supersedes, tuple) or any(not isinstance(item, str) for item in supersedes):
            raise InvalidRequest("Superseded task-state IDs must be a tuple.")
        if type(inferred) is not bool:
            raise InvalidRequest("Task state inference flag must be boolean.")
        if kind in {"completed", "decision", "excluded"} and not sources and not inferred:
            raise InvalidRequest("Factual task state requires source evidence or inferred=true.")
        for item in supersedes:
            identifier(item)
        if len(set(sources)) != len(sources) or len(set(supersedes)) != len(supersedes):
            raise InvalidRequest("Duplicate task-state source or superseded ID.")
        with self.transaction():
            self._lease(scope, lease)
            for ref in sources:
                self.get(scope, ref)
            if supersedes:
                rows = self.db.execute("SELECT id,status FROM task_state_items WHERE scope=? AND id IN (" +
                                       ",".join("?" for _ in supersedes) + ")", (scope.key, *supersedes)).fetchall()
                if len(rows) != len(supersedes) or any(row["status"] != "active" for row in rows):
                    raise Conflict("Task-state item to supersede is missing or no longer active.")
                self.db.execute("UPDATE task_state_items SET status='superseded' WHERE scope=? AND id IN (" +
                                ",".join("?" for _ in supersedes) + ")", (scope.key, *supersedes))
            return self._insert_state(scope,uuid.uuid4().hex,kind,text,sources,inferred,supersedes)

    def _insert_state(self,scope,item_id,kind,text,sources,inferred,supersedes):
        # Caller holds the owner-fenced transaction and has checked the source.
        created = self.clock()
        self.db.execute("INSERT INTO task_state_items VALUES(?,?,?,?,?,?,?,?,?)",
                        (scope.key, item_id, kind, text, canonical([asdict(ref) for ref in sources]), "active",
                         int(inferred), canonical(supersedes), created))
        self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
        self._event(scope, "task_state.added", item=item_id, item_kind=kind, inferred=inferred,
                    source_count=len(sources), supersedes=len(supersedes))
        return TaskStateItem(item_id, kind, text, sources, "active", inferred, supersedes, created)

    def archive_task_state(self, scope: Scope, lease: Lease, item_id: str) -> None:
        identifier(item_id)
        with self.transaction():
            self._lease(scope, lease)
            changed = self.db.execute("UPDATE task_state_items SET status='archived' WHERE scope=? AND id=? AND status='active'",
                                      (scope.key, item_id)).rowcount
            if not changed:
                raise Conflict("Task-state item is not active.")
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(scope, "task_state.archived", item=item_id)

    def task_state(self, scope: Scope, *, active_only: bool = True) -> tuple[TaskStateItem, ...]:
        self._task(scope)
        clause = " AND status='active'" if active_only else ""
        rows = self.db.execute("SELECT * FROM task_state_items WHERE scope=?" + clause + " ORDER BY created_at,id",
                               (scope.key,)).fetchall()
        return tuple(TaskStateItem(row["id"], row["kind"], row["text"],
                                   tuple(Ref(**item) for item in json.loads(row["sources_json"])), row["status"],
                                   bool(row["inferred"]), tuple(json.loads(row["supersedes_json"])), row["created_at"])
                     for row in rows)

    @staticmethod
    def _finite_timestamp(value: Any, label: str = "timestamp") -> float:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise InvalidRequest(f"Expected a finite numeric {label}.")
        return float(value)

    @staticmethod
    def _bitemporal_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "scope": row["scope"],
            "item_key": row["item_key"],
            "kind": row["kind"],
            "text": row["text"],
            "valid_from": float(row["valid_from"]),
            "valid_to": None if row["valid_to"] is None else float(row["valid_to"]),
            "recorded_at": float(row["recorded_at"]),
            "recorded_from": row["recorded_from"] if "recorded_from" in row.keys() else row["recorded_at"],
            "recorded_to": row["recorded_to"] if "recorded_to" in row.keys() else None,
            "invalidated_by": row["invalidated_by"],
            "superseded_by": row["superseded_by"],
            "source_ref": json.loads(row["source_ref_json"]),
            "status": row["status"],
        }

    def _encode_bitemporal_source_ref(self, scope: Scope, source_ref: Ref | dict | None) -> str:
        if source_ref is None:
            return "null"
        if isinstance(source_ref, Ref):
            self.get(scope, source_ref)
            return canonical(asdict(source_ref))
        if isinstance(source_ref, dict):
            try:
                encoded = canonical(source_ref)
            except (TypeError, ValueError) as exc:
                raise InvalidRequest("source_ref must be JSON-serializable.") from exc
            if len(encoded.encode("utf-8")) > 4096:
                raise InvalidRequest("source_ref exceeds 4096 bytes.")
            return encoded
        raise InvalidRequest("source_ref must be a Ref, dict, or None.")

    def record_bitemporal_item(
        self,
        scope: Scope,
        lease: Lease,
        *,
        item_key: str,
        kind: str,
        text: str,
        valid_from: float | None = None,
        valid_to: float | None = None,
        source_ref: Ref | dict | None = None,
        source_summary: str | Summary | None = None,
        source_taint: TaintLabel | None = None,
        item_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a bi-temporal requirement or task fact with explicit valid-time interval."""
        identifier(item_key)
        identifier(kind)
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequest("Bi-temporal item text must be nonempty.")
        unicode_text(text)
        if item_id is not None:
            identifier(item_id)
        self._enforce_control_plane_write_lock(
            scope, source_summary=source_summary, source_taint=source_taint
        )
        with self.transaction():
            self._lease(scope, lease)
            now = float(self.clock())
            vf = now if valid_from is None else self._finite_timestamp(valid_from, "valid_from")
            vt = None if valid_to is None else self._finite_timestamp(valid_to, "valid_to")
            if vt is not None and vt < vf:
                raise InvalidRequest("valid_to cannot precede valid_from.")
            source_ref_json = self._encode_bitemporal_source_ref(scope, source_ref)
            rec_id = item_id or uuid.uuid4().hex
            if self._current_requirement(scope, rec_id) is not None:
                raise Conflict("Bi-temporal item ID already exists in this scope.")
            self.db.execute(
                "INSERT INTO requirement_versions"
                "(id,scope,item_key,kind,text,valid_from,valid_to,recorded_at,recorded_from,source_ref_json,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,'active')",
                (rec_id, scope.key, item_key, kind, text, vf, vt, now, now, source_ref_json),
            )
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(
                scope,
                "bitemporal.recorded",
                item_id=rec_id,
                item_key=item_key,
                item_kind=kind,
                valid_from=vf,
                valid_to=vt,
            )
            return self._bitemporal_row_to_dict(self._current_requirement(scope, rec_id))

    def _current_requirement(self, scope: Scope, item_id: str) -> sqlite3.Row | None:
        current = "" if self._legacy_requirements else " AND recorded_to IS NULL"
        return self.db.execute(
            "SELECT * FROM requirement_versions WHERE scope=? AND id=?" + current, (scope.key, item_id)
        ).fetchone()

    def _close_requirement(self, row: sqlite3.Row, now: float, end: float,
                           invalidated_by: str, successor: str | None = None) -> None:
        """Close only transaction time. The bounded assertion is a separate knowledge row."""
        if now < row["recorded_from"]:
            raise Conflict("Cannot close a requirement before it was recorded.")
        if row["valid_to"] is not None:
            end = min(end, row["valid_to"])
        self.db.execute(
            "UPDATE requirement_versions SET recorded_to=? WHERE scope=? AND id=? AND recorded_to IS NULL",
            (now, row["scope"], row["id"]),
        )
        self.db.execute(
            "INSERT INTO requirement_versions "
            "(id,scope,item_key,kind,text,valid_from,valid_to,recorded_at,invalidated_by,superseded_by,"
            "source_ref_json,status,recorded_from) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["id"], row["scope"], row["item_key"], row["kind"], row["text"], row["valid_from"],
             end, row["recorded_at"], invalidated_by, successor, row["source_ref_json"],
             "superseded" if successor else "invalidated", now),
        )

    def invalidate_item(
        self,
        scope: Scope,
        lease: Lease,
        item_id: str,
        *,
        invalidated_by: str,
        valid_to: float | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Invalidate an active bi-temporal item by closing valid_to; never deletes history."""
        identifier(item_id)
        identifier(invalidated_by)
        if reason is not None:
            if not isinstance(reason, str) or not reason.strip():
                raise InvalidRequest("Invalidation reason must be nonempty if supplied.")
            unicode_text(reason)
        with self.transaction():
            self._lease(scope, lease)
            row = self._current_requirement(scope, item_id)
            if row is None:
                raise NotFound("Bi-temporal item not found in this scope.")
            if row["status"] != "active":
                raise Conflict("Bi-temporal item is no longer active.")
            now = float(self.clock())
            vt = now if valid_to is None else self._finite_timestamp(valid_to, "valid_to")
            if vt < float(row["valid_from"]):
                raise InvalidRequest("valid_to cannot precede valid_from.")
            self._close_requirement(row, now, vt, invalidated_by)
            updated = self._current_requirement(scope, item_id)
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(
                scope,
                "bitemporal.invalidated",
                item_id=item_id,
                item_key=row["item_key"],
                invalidated_by=invalidated_by,
                valid_to=updated["valid_to"],
            )
            return self._bitemporal_row_to_dict(updated)

    def supersede_item(
        self,
        scope: Scope,
        lease: Lease,
        old_item_id: str,
        new_text: str,
        *,
        reason: str = "superseded",
        valid_from: float | None = None,
        invalidated_by: str | None = None,
        source_ref: Ref | dict | None = None,
        source_summary: str | Summary | None = None,
        source_taint: TaintLabel | None = None,
        new_kind: str | None = None,
        new_item_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically supersede an active bi-temporal item with a new version, preserving full history."""
        identifier(old_item_id)
        if not isinstance(new_text, str) or not new_text.strip():
            raise InvalidRequest("Replacement text must be nonempty.")
        unicode_text(new_text)
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidRequest("Supersession reason must be nonempty.")
        unicode_text(reason)
        if invalidated_by is not None:
            identifier(invalidated_by)
        if new_kind is not None:
            identifier(new_kind)
        if new_item_id is not None:
            identifier(new_item_id)
        self._enforce_control_plane_write_lock(
            scope, source_summary=source_summary, source_taint=source_taint
        )
        with self.transaction():
            self._lease(scope, lease)
            old_row = self._current_requirement(scope, old_item_id)
            if old_row is None:
                raise NotFound("Bi-temporal item to supersede not found in this scope.")
            if old_row["status"] != "active":
                raise Conflict("Bi-temporal item to supersede is no longer active.")
            now = float(self.clock())
            vf = now if valid_from is None else self._finite_timestamp(valid_from, "valid_from")
            if vf < float(old_row["valid_from"]):
                raise InvalidRequest("Superseding valid_from cannot precede prior item's valid_from.")
            new_id = new_item_id or uuid.uuid4().hex
            if self._current_requirement(scope, new_id) is not None:
                raise Conflict("Superseding bi-temporal item ID already exists in this scope.")
            inv_by = invalidated_by or new_id
            source_ref_json = self._encode_bitemporal_source_ref(scope, source_ref)
            self._close_requirement(old_row, now, vf, inv_by, new_id)
            self.db.execute(
                "INSERT INTO requirement_versions"
                "(id,scope,item_key,kind,text,valid_from,recorded_at,recorded_from,source_ref_json,status) "
                "VALUES(?,?,?,?,?,?,?,?,?,'active')",
                (
                    new_id, scope.key, old_row["item_key"], new_kind or old_row["kind"],
                    new_text, vf, now, now, source_ref_json,
                ),
            )
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(
                scope,
                "bitemporal.superseded",
                old_item_id=old_item_id,
                new_item_id=new_id,
                item_key=old_row["item_key"],
                invalidated_by=inv_by,
                valid_from=vf,
            )
            return self._bitemporal_row_to_dict(self._current_requirement(scope, new_id))

    def active_bitemporal_items(
        self,
        scope: Scope,
        as_of: float | None = None,
        *,
        item_key: str | None = None,
        kind: str | None = None,
        recorded_as_of: float | None = None,
    ) -> list[dict[str, Any]]:
        """Intersect half-open valid and transaction intervals. By default use now and latest knowledge."""
        self._task(scope)
        ts = float(self.clock()) if as_of is None else self._finite_timestamp(as_of, "as_of")
        where = ["scope=?", "valid_from<=?", "(valid_to IS NULL OR valid_to>?)"]
        params: list[Any] = [scope.key, ts, ts]
        if recorded_as_of is not None:
            rec_ts = self._finite_timestamp(recorded_as_of, "recorded_as_of")
            if self._legacy_requirements:
                where.append("recorded_at<=?")
                params.append(rec_ts)
            else:
                where.extend(["recorded_from<=?", "(recorded_to IS NULL OR recorded_to>?)"])
                params.extend([rec_ts, rec_ts])
        elif not self._legacy_requirements:
            where.append("recorded_to IS NULL")
        if item_key is not None:
            identifier(item_key)
            where.append("item_key=?")
            params.append(item_key)
        if kind is not None:
            identifier(kind)
            where.append("kind=?")
            params.append(kind)
        rows = self.db.execute(
            "SELECT * FROM requirement_versions WHERE " + " AND ".join(where) + " "
            "ORDER BY valid_from ASC, recorded_at ASC, rowid ASC",
            params,
        ).fetchall()
        return [self._bitemporal_row_to_dict(row) for row in rows]

    def bitemporal_history(
        self,
        scope: Scope,
        item_key: str | None = None,
        *,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the latest known interval for each logical ID, including superseded and invalidated IDs."""
        self._task(scope)
        where = ["scope=?"]
        params: list[Any] = [scope.key]
        if not self._legacy_requirements:
            where.append("recorded_to IS NULL")
        if item_key is not None:
            identifier(item_key)
            where.append("item_key=?")
            params.append(item_key)
        if kind is not None:
            identifier(kind)
            where.append("kind=?")
            params.append(kind)
        rows = self.db.execute(
            "SELECT * FROM requirement_versions WHERE " + " AND ".join(where) + " "
            "ORDER BY item_key ASC, valid_from ASC, recorded_at ASC, rowid ASC",
            params,
        ).fetchall()
        return [self._bitemporal_row_to_dict(row) for row in rows]

    def bitemporal_item(self, scope: Scope, item_id: str) -> dict[str, Any]:
        """Look up a single bi-temporal item version by ID."""
        identifier(item_id)
        self._task(scope)
        row = self._current_requirement(scope, item_id)
        if row is None:
            raise NotFound("Bi-temporal item not found in this scope.")
        return self._bitemporal_row_to_dict(row)

    def record_request_usage(self, scope: Scope, session: str, *, packet_sha256: str, snapshot: str,
                             unit: str, input_units: int | None, cached_input_units: int | None = None,
                             cache_write_units: int | None = None, output_units: int | None = None,
                             latency_ms: int | None = None, request_id: str | None = None,
                             run_id: str | None = None, attempt: int = 1,
                             model_revision: str | None = None, request_digest: str | None = None,
                             observation: dict | None = None, timestamp: float | None = None,
                             price_version: str | None = None, request_cost: float | None = None,
                             ttft_ms: int | None = None, tool_calls: int | None = None,
                             retries: int | None = None, error_code: str | None = None,
                             strategy: str | None = None) -> RequestUsage:
        """Record one provider request without converting absent usage to zero."""
        self._sha256(packet_sha256)
        identifier(snapshot)
        identifier(unit)
        integer(attempt, 1)
        for value in (input_units, cached_input_units, cache_write_units, output_units, latency_ms,
                      ttft_ms, tool_calls, retries):
            if value is not None:
                integer(value)
        if input_units is not None and cached_input_units is not None and cached_input_units > input_units:
            raise InvalidRequest("Cached input units cannot exceed total input units.")
        for value in (request_id, run_id, model_revision, price_version, error_code, strategy):
            if value is not None:
                identifier(value)
        if request_digest is not None:
            self._sha256(request_digest)
        for value in (timestamp, request_cost):
            if value is not None and (type(value) not in (int, float) or value < 0
                                      or value > 1e100 or not math.isfinite(value)):
                raise InvalidRequest("Request timestamp and USD cost must be finite nonnegative values.")
        if ttft_ms is not None and latency_ms is not None and ttft_ms > latency_ms:
            raise InvalidRequest("TTFT cannot exceed completion latency.")
        usage_known = input_units is not None and output_units is not None
        if observation is not None and (not isinstance(observation,dict) or len(canonical(observation).encode())>65536):
            raise InvalidRequest('Request observation metadata exceeds its declared boundary')
        with self.transaction():
            target = self.session(scope, session)
            # Attribute spent usage to the immutable snapshot identity. Evidence
            # may since have expired, been invalidated or been redacted.
            self._snapshot_record(scope, snapshot)
            usage_id = uuid.uuid4().hex
            at = self.clock()
            try:
                self.db.execute(
                    "INSERT INTO request_usage(scope,id,session,provider,model,model_revision,request_id,run_id,"
                    "attempt,packet_sha256,snapshot,unit,input_units,cached_input_units,cache_write_units,"
                    "output_units,latency_ms,usage_known,at,request_digest,observation_json,timestamp,price_version,"
                    "request_cost,ttft_ms,tool_calls,retries,error_code,strategy) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (scope.key, usage_id, session, target.provider, target.model, model_revision, request_id,
                     run_id, attempt, packet_sha256, snapshot, unit, input_units, cached_input_units,
                     cache_write_units, output_units, latency_ms, int(usage_known), at, request_digest,
                     canonical(observation) if observation is not None else None, timestamp, price_version,
                     request_cost, ttft_ms, tool_calls, retries, error_code, strategy),
                )
            except sqlite3.IntegrityError as exc:
                if observation is not None and observation.get('id') is not None:
                    raise Conflict('Host observation ID was already recorded or attribution is invalid.') from exc
                if request_id is not None:
                    raise Conflict("Provider request ID was already recorded for this scope.") from exc
                raise
            self._event(scope, "usage.request_recorded", session=session, request_id=request_id,
                        usage_known=usage_known, packet_sha256=packet_sha256)
        return RequestUsage(usage_id, session, target.provider, target.model, model_revision, request_id,
                            run_id, attempt, packet_sha256, request_digest, snapshot, unit, input_units, cached_input_units,
                            cache_write_units, output_units, latency_ms, usage_known, at,
                            timestamp, price_version, request_cost, ttft_ms, tool_calls, retries, error_code, strategy)

    def begin_compaction(self, scope: Scope, lease: Lease, sid: str, *, reason: str) -> Compaction:
        identifier(sid)
        identifier(reason)
        with self.transaction():
            self._lease(scope, lease)
            self.load_snapshot(scope, sid)
            compaction_id = uuid.uuid4().hex
            self.db.execute("INSERT INTO compactions VALUES(?,?,?,?,?,'prepared',NULL)",
                            (scope.key, compaction_id, sid, lease.session, reason))
            self._event(scope, "compaction.prepared", compaction=compaction_id, snapshot=sid)
        return Compaction(compaction_id, sid, lease.session, reason, "prepared")

    def compaction(self, scope: Scope, compaction_id: str) -> Compaction:
        identifier(compaction_id)
        self._task(scope)
        row = self.db.execute("SELECT * FROM compactions WHERE scope=? AND id=?", (scope.key, compaction_id)).fetchone()
        if row is None:
            raise NotFound("Compaction not found in this scope.")
        return Compaction(row["id"], row["snapshot"], row["session"], row["reason"], row["phase"])

    def _validate_spans(self, scope: Scope, state: dict, spans: tuple[Ref, ...]) -> None:
        if not isinstance(spans, (tuple, list)) or not spans or any(not isinstance(ref, Ref) for ref in spans):
            raise InvalidRequest("A summary must cite one or more evidence spans.")
        if len(set(spans)) != len(spans):
            raise InvalidRequest("Duplicate evidence spans.")
        selected = [Ref(**entry["ref"]) for entry in state["evidence"]]
        for span in spans:
            artifact = self.get(scope, Ref(span.name, span.revision))
            span_end = artifact.size if span.end is None else span.end
            if not any(source.name == span.name and source.revision == span.revision and
                       source.start <= span.start and (artifact.size if source.end is None else source.end) >= span_end
                       for source in selected):
                raise AccessDenied("Summary span is outside its source snapshot.")

    def complete_compaction(self, scope: Scope, lease: Lease, compaction_id: str, *, title: str,
                            text: str, spans: tuple[Ref, ...], laundering_policy: str = "neutralize",
                            parent_summaries: tuple[str, ...] = (), taint: TaintLabel | None = None) -> Summary:
        identifier(compaction_id)
        identifier(title)
        if laundering_policy not in ("neutralize", "reject"):
            raise InvalidRequest("laundering_policy must be 'neutralize' or 'reject'.")
        if not isinstance(parent_summaries, (tuple, list)):
            raise InvalidRequest("parent_summaries must be a tuple of summary IDs.")
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequest("Summary text must be nonempty.")
        unicode_text(text)
        laundering_rejected = False
        with self.transaction():
            self._lease(scope, lease)
            row = self.db.execute("SELECT * FROM compactions WHERE scope=? AND id=?", (scope.key, compaction_id)).fetchone()
            if row is None:
                raise NotFound("Compaction not found in this scope.")
            if row["session"] != lease.session:
                raise AccessDenied("Only the compaction owner can complete it.")
            if row["phase"] != "prepared":
                raise Conflict("Compaction is not awaiting a summary.")
            state = self.load_snapshot(scope, row["snapshot"])
            self._validate_spans(scope, state, spans)
            from .derivation import record, report, taint_for_spans
            summary_taint = taint_for_spans(self, scope, spans, parent_summaries=parent_summaries,
                                            draft_taint=taint)
            sanitized_text, laundering_matches = sanitize_compaction_text(text, summary_taint)
            if laundering_matches:
                self._event(
                    scope, "compaction.laundering_blocked",
                    compaction=compaction_id,
                    policy=laundering_policy,
                    count=len(laundering_matches),
                    headers=sorted({m["header"] for m in laundering_matches}),
                )
                if laundering_policy == "reject":
                    record(
                        self, scope, compaction_id, title=title, text=text, spans=spans,
                        status="rejected",
                        report={
                            "accepted": False,
                            "taint": summary_taint.to_dict(),
                            "problems": [{"kind": "role_header_laundering", "count": len(laundering_matches)}],
                        },
                    )
                    laundering_rejected = True
                else:
                    text = sanitized_text
            if not laundering_rejected:
                quality = report(self, scope, state, text, spans, summary_taint=summary_taint)
                if not quality['accepted']:
                    record(self, scope, compaction_id, title=title, text=text, spans=spans, status='rejected', report=quality)
                else:
                    return self._commit_compaction_summary(
                        scope, compaction_id, row, title, text, spans, quality, summary_taint, parent_summaries
                    )
        if laundering_rejected:
            raise AccessDenied("Compaction summary blocked due to forged role/approval headers from untrusted spans.")
        raise InvalidRequest('Summary rejected by literal fidelity gate; inspect compaction_attempts for draft and reasons.')

    @staticmethod
    def _summary_digest(snapshot, title, text, spans, parents):
        body = {"snapshot": snapshot, "title": title, "text": text, "spans": [asdict(ref) for ref in spans]}
        if parents:
            body["parent_summaries"] = parents
        return digest(canonical(body).encode("utf-8"))

    def _commit_compaction_summary(self, scope, compaction_id, row, title, text, spans, quality,
                                   summary_taint: TaintLabel, parent_summaries):
        from .derivation import record
        summary_id = uuid.uuid4().hex
        summary_sha = self._summary_digest(row["snapshot"], title, text, spans, parent_summaries)
        self.db.execute(
            "INSERT INTO summaries(scope,id,snapshot,title,text,spans_json,sha256,created_at,taint_json,parent_ids_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (scope.key, summary_id, row["snapshot"], title, text,
             canonical([asdict(ref) for ref in spans]), summary_sha, self.clock(), summary_taint.to_json(),
             canonical(parent_summaries)),
        )
        self.db.execute("UPDATE compactions SET phase='completed',summary_id=? WHERE scope=? AND id=?",
                        (summary_id, scope.key, compaction_id))
        self._event(scope, "compaction.completed", compaction=compaction_id, summary=summary_id,
                    taint_integrity=summary_taint.integrity_name, lineage_count=len(summary_taint.lineage))
        record(self, scope, compaction_id, title=title, text=text, spans=spans, status='accepted',
               report=quality, summary_id=summary_id)
        return Summary(summary_id, row["snapshot"], title, text, tuple(spans), summary_sha, summary_taint)

    def reject_compaction_draft(self,scope,lease,compaction_id,*,title,text,spans):
        from .derivation import record
        with self.transaction():
            self._lease(scope,lease)
            row=self.compaction(scope,compaction_id)
            if row.session!=lease.session or row.phase!='prepared':raise Conflict('Compaction is not awaiting this owner')
            state=self.load_snapshot(scope,row.snapshot);self._validate_spans(scope,state,spans)
            record(self,scope,compaction_id,title=title,text=text,spans=spans,status='rejected',report={'accepted':False,'problems':[{'kind':'host_validator_rejected'}]})

    def compaction_attempts(self,scope,compaction_id):
        from .derivation import attempts
        return attempts(self,scope,compaction_id)

    def summary_evidence(self,scope,summary_id):
        from .derivation import material
        return material(self,scope,summary_id)

    def abort_compaction(self, scope: Scope, lease: Lease, compaction_id: str) -> None:
        with self.transaction():
            self._lease(scope, lease)
            row = self.db.execute("SELECT * FROM compactions WHERE scope=? AND id=?", (scope.key, compaction_id)).fetchone()
            if row is None:
                raise NotFound("Compaction not found in this scope.")
            if row["session"] != lease.session:
                raise AccessDenied("Only the compaction owner can abort it.")
            if row["phase"] == "aborted":
                return
            if row["phase"] != "prepared":
                raise Conflict("Completed compaction cannot be aborted.")
            self.db.execute("UPDATE compactions SET phase='aborted' WHERE scope=? AND id=?", (scope.key, compaction_id))
            self._event(scope, "compaction.aborted", compaction=compaction_id)

    def summary(self, scope: Scope, summary_id: str) -> Summary:
        identifier(summary_id)
        self._task(scope)
        return self._load_summary(scope, summary_id, {})

    def _legacy_summary_parents(self, scope: Scope, label: TaintLabel) -> Iterator[str]:
        """Resolve original v13's shortened parent IDs only with a unique scoped digest match."""
        for entry in label.lineage:
            parts = entry.split(":")
            if len(parts) != 3 or parts[0] != "summary" or len(parts[2]) != 16:
                continue
            rows = self.db.execute(
                "SELECT id FROM summaries WHERE scope=? AND substr(id,1,16)=? AND substr(sha256,1,16)=? LIMIT 2",
                (scope.key, parts[1], parts[2]),
            ).fetchall()
            if len(rows) != 1:
                raise Unavailable("Legacy summary parent cannot be resolved uniquely.")
            yield rows[0]["id"]

    @staticmethod
    def _merge_live_source(label: TaintLabel, source: TaintLabel) -> TaintLabel:
        if not is_eligible_for_normal_retrieval(source):
            raise Unavailable("Summary source has been quarantined.")
        try:
            merged = join(label, source, provenance="model_summary")
        except InvalidRequest as exc:
            raise Unavailable("Live source restrictions exceed summary label capacity.") from exc
        if not set(source.lineage).issubset(merged.lineage):
            raise Unavailable("Live source lineage exceeds summary label capacity.")
        return merged

    def _load_summary(self, scope: Scope, summary_id: str, loaded: dict[str, Summary | None]) -> Summary:
        if summary_id in loaded:
            cached = loaded[summary_id]
            if cached is None:
                raise IntegrityError("Cyclic summary provenance.")
            return cached
        loaded[summary_id] = None
        row = self.db.execute("SELECT * FROM summaries WHERE scope=? AND id=?", (scope.key, summary_id)).fetchone()
        if row is None:
            raise NotFound("Summary not found in this scope.")
        spans = tuple(Ref(**item) for item in json.loads(row["spans_json"]))
        raw_parents = row["parent_ids_json"] if "parent_ids_json" in row.keys() else None
        parents = json.loads(raw_parents) if raw_parents is not None else []
        expected = self._summary_digest(row["snapshot"], row["title"], row["text"], spans, parents)
        if expected != row["sha256"]:
            raise IntegrityError("Summary integrity check failed.")
        # Recheck live ancestors before applying grants on this exact summary.
        # Stored restrictions remain a floor even when a source is later declassified.
        label = TaintLabel.from_json(row["taint_json"])
        if raw_parents is None:
            parents = self._legacy_summary_parents(scope, label)
        for name, revision in dict.fromkeys((ref.name, ref.revision) for ref in spans):
            source = self.effective_taint_for_artifact(scope, name, revision)
            label = self._merge_live_source(label, source)
        for parent_id in parents:
            parent = self._load_summary(scope, parent_id, loaded)
            label = self._merge_live_source(label, parent.taint)
        taint = self._resolve_taint(scope, row["sha256"], label)
        if not is_eligible_for_normal_retrieval(taint):
            raise Unavailable("Summary has been quarantined.")
        result = Summary(row["id"], row["snapshot"], row["title"], row["text"], spans, row["sha256"], taint)
        loaded[summary_id] = result
        return result

    def snapshot_summaries(self, scope: Scope, sid: str) -> tuple[Summary, ...]:
        identifier(sid)
        self._task(scope)
        rows = self.db.execute(
            "SELECT id FROM summaries WHERE scope=? AND snapshot=? ORDER BY created_at, id",
            (scope.key, sid),
        ).fetchall()
        results = []
        for row in rows:
            try:
                results.append(self.summary(scope, row["id"]))
            except Unavailable:
                continue
        return tuple(results)

    def search_summaries(self, scope: Scope, query: str, *, limit: int = 20) -> list[Summary]:
        if not isinstance(query, str) or not query.strip():
            raise InvalidRequest("Summary search query must be nonempty.")
        unicode_text(query)
        integer(limit, 1)
        if limit > 100:
            raise InvalidRequest("Summary search limit exceeds 100.")
        self._task(scope)
        matches = []
        for row in self.db.execute("SELECT id,title,text FROM summaries WHERE scope=? ORDER BY created_at DESC,id", (scope.key,)):
            try:
                literals = self.summary_evidence(scope, row["id"])["residue"]["entries"]
            except Unavailable:
                continue
            if query.casefold() in row["title"].casefold() or query.casefold() in row["text"].casefold() or any(query.casefold() in e['text'].casefold() for e in literals):
                matches.append(self.summary(scope, row["id"]))
                if len(matches) == limit:
                    break
        return matches

    def summary_is_current(self, scope: Scope, summary: Summary) -> bool:
        try:
            self.load_snapshot(scope, summary.snapshot)
            return self.summary(scope, summary.id).taint == summary.taint
        except (StaleSnapshot, Unavailable):
            return False

    def begin_action(self, scope: Scope, lease: Lease, action_id: str, *,
                     tool: str | None = None, args: Any = None) -> bool:
        """Reserve a host action ID. False means already reserved/completed; do not execute again."""
        identifier(action_id)
        if tool is not None:
            identifier(tool)
        args_json = None
        if args is not None:
            try:
                args_json = canonical(args)
            except (TypeError, ValueError) as exc:
                raise InvalidRequest("Action args must be JSON-serializable.") from exc
            if len(args_json.encode("utf-8")) > 4096:
                raise InvalidRequest("Action args exceed 4096 bytes.")
        with self.transaction():
            self._lease(scope, lease)
            if self.db.execute("SELECT 1 FROM actions WHERE scope=? AND id=?", (scope.key, action_id)).fetchone():
                return False
            self.db.execute(
                "INSERT INTO actions(scope,id,state,tool,args_json,result_digest) VALUES(?,?,'pending',?,?,NULL)",
                (scope.key, action_id, tool, args_json),
            )
            self._event(scope, "action.reserved")
        return True

    def finish_action(self, scope: Scope, lease: Lease, action_id: str, *, state: str,
                      result_digest: str | None = None) -> None:
        if state not in ("succeeded", "failed", "cancelled"):
            raise InvalidRequest("Unsupported action terminal state.")
        if result_digest is not None:
            self._sha256(result_digest)
        with self.transaction():
            self._lease(scope, lease)
            row = self.db.execute("SELECT state,result_digest FROM actions WHERE scope=? AND id=?",
                                  (scope.key, action_id)).fetchone()
            if row is None:
                raise NotFound("Action not found.")
            if row["state"] == state:
                return
            if row["state"] != "pending":
                raise Conflict("Action already has a different terminal result.")
            self.db.execute(
                "UPDATE actions SET state=?,result_digest=? WHERE scope=? AND id=?",
                (state, result_digest, scope.key, action_id),
            )
            self.db.execute("UPDATE tasks SET version=version+1 WHERE scope=?", (scope.key,))
            self._event(scope, "action.finished", state=state)

    def committed_actions(self, scope: Scope, *, include_pending: bool = False) -> list[dict]:
        """Return host-attested committed actions in deterministic order."""
        self._task(scope)
        return self._committed_actions(scope, include_pending=include_pending)

    def _committed_actions(self, scope: Scope, *, include_pending: bool = False) -> list[dict]:
        clause = "" if include_pending else " AND state != 'pending'"
        rows = self.db.execute(
            "SELECT id,state,tool,args_json,result_digest FROM actions WHERE scope=?" + clause + " ORDER BY id",
            (scope.key,),
        ).fetchall()
        actions = []
        for row in rows:
            entry: dict[str, Any] = {"action_id": row["id"], "state": row["state"]}
            if row["tool"] is not None:
                entry["tool"] = row["tool"]
            if row["args_json"] is not None:
                entry["args"] = json.loads(row["args_json"])
            if row["result_digest"] is not None:
                entry["result_digest"] = row["result_digest"]
            actions.append(entry)
        return actions

    def prepare(self, scope: Scope, lease: Lease, sid: str, target: Target, *, resume_operation: dict | None = None) -> Handoff:
        with self.transaction():
            if resume_operation is not None:
                identifier(resume_operation.get('operation_id'))
                prior=self.db.execute("SELECT metadata FROM events WHERE scope=? AND kind='resume.offered' AND json_extract(metadata,'$.request.operation_id')=? ORDER BY sequence DESC LIMIT 1",
                    (scope.key,resume_operation['operation_id'])).fetchone()
                if prior:
                    value=json.loads(prior['metadata'])
                    if value['request']!=resume_operation:raise Conflict('Resume operation ID already describes another offer')
                    existing=self.handoff(scope,value['handoff'])
                    if existing.phase=='aborted':raise Conflict('Resume offer was aborted')
                    return existing
            self._lease(scope, lease)
            self.load_snapshot(scope, sid)
            if target.session == lease.session:
                raise InvalidRequest("A handoff requires a different target session.")
            if self.db.execute("SELECT 1 FROM actions WHERE scope=? AND state='pending'", (scope.key,)).fetchone():
                raise Conflict("Resolve in-flight host actions before handoff.")
            self._register(scope, target)
            hid = uuid.uuid4().hex
            self.db.execute("INSERT INTO handoffs VALUES(?,?,?,?,?,?,'prepared',NULL,NULL)",
                            (scope.key, hid, sid, lease.session, lease.epoch, canonical(asdict(target))))
            self.db.execute("UPDATE tasks SET handoff=? WHERE scope=?", (hid, scope.key))
            self._event(scope, "handoff.prepared", handoff=hid)
            if resume_operation is not None:self._event(scope,'resume.offered',handoff=hid,request=resume_operation)
        return self.handoff(scope, hid)

    def handoff(self, scope: Scope, hid: str) -> Handoff:
        self._task(scope)
        row = self.db.execute("SELECT * FROM handoffs WHERE scope=? AND id=?", (scope.key, hid)).fetchone()
        if row is None:
            raise NotFound("Handoff not found in this scope.")
        return Handoff(row["id"], row["snapshot"], Lease(row["source"], row["epoch"]),
                       Target(**json.loads(row["target"])), row["phase"], row["packet_sha256"])

    def _active_handoff(self, scope: Scope, hid: str) -> Handoff:
        handoff = self.handoff(scope, hid)
        task = self._lease(scope, handoff.source, frozen_ok=True)
        if task["handoff"] != hid:
            raise Conflict("Handoff is not the pending task handoff.")
        return handoff

    def bind_packet(self, scope: Scope, hid: str, sha: str) -> None:
        with self.transaction():
            h = self._active_handoff(scope, hid)
            if h.phase not in ("prepared", "hydrated"):
                raise Conflict("Cannot rebuild context in this handoff phase.")
            self.load_snapshot(scope, h.snapshot)
            self.db.execute("UPDATE handoffs SET packet_sha256=?,receipt_sha256=NULL,phase='prepared' WHERE scope=? AND id=?",
                            (sha, scope.key, hid))
            self._event(scope, "handoff.context_built", handoff=hid)

    def acknowledge(self, scope: Scope, hid: str, target_session: str, sha: str) -> None:
        """Trusted host confirms that this exact compiled packet was delivered to target."""
        with self.transaction():
            h = self._active_handoff(scope, hid)
            if target_session != h.target.session:
                raise AccessDenied("Receipt session does not match the target.")
            if h.phase not in ("prepared", "hydrated") or h.packet_sha256 is None or h.packet_sha256 != sha:
                raise Conflict("Receipt does not match an issued context packet.")
            self.load_snapshot(scope, h.snapshot)
            self.db.execute("UPDATE handoffs SET receipt_sha256=?,phase='hydrated' WHERE scope=? AND id=?", (sha, scope.key, hid))
            self._event(scope, "handoff.delivered", handoff=hid)

    def validate(self, scope: Scope, hid: str) -> None:
        with self.transaction():
            h = self._active_handoff(scope, hid)
            if h.phase not in ("hydrated", "validated"):
                raise Conflict("Target delivery must be acknowledged first.")
            self.load_snapshot(scope, h.snapshot)
            self.db.execute("UPDATE handoffs SET phase='validated' WHERE scope=? AND id=?", (scope.key, hid))
            self._event(scope, "handoff.validated", handoff=hid)

    def activate(self, scope: Scope, hid: str) -> Lease:
        with self.transaction():
            h = self.handoff(scope, hid)
            task = self._task(scope)
            if h.phase == "activated":
                if task["owner"] == h.target.session and task["epoch"] == h.source.epoch + 1 and task["handoff"] is None:
                    return Lease(h.target.session, h.source.epoch + 1)
                raise Conflict("This activation has been superseded.")
            self._active_handoff(scope, hid)
            if h.phase != "validated":
                raise Conflict("Handoff must be validated before activation.")
            self.load_snapshot(scope, h.snapshot)
            self.db.execute("UPDATE tasks SET owner=?,epoch=epoch+1,handoff=NULL WHERE scope=?", (h.target.session, scope.key))
            self.db.execute("UPDATE handoffs SET phase='activated' WHERE scope=? AND id=?", (scope.key, hid))
            self._event(scope, "handoff.activated", handoff=hid, epoch=h.source.epoch + 1)
        return Lease(h.target.session, h.source.epoch + 1)

    def abort(self, scope: Scope, hid: str, lease: Lease) -> None:
        with self.transaction():
            self._lease(scope, lease, frozen_ok=True)
            h = self._active_handoff(scope, hid)
            if h.source != lease:
                raise AccessDenied("Only the source owner can abort a pending handoff.")
            self.db.execute("UPDATE tasks SET handoff=NULL WHERE scope=?", (scope.key,))
            self.db.execute("UPDATE handoffs SET phase='aborted' WHERE scope=? AND id=?", (scope.key, hid))
            self._event(scope, "handoff.aborted", handoff=hid)
