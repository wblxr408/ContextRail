"""Derived current-revision FTS5 spans; original artifacts remain authoritative.

Implements P6 (SQLite tiered optimization with a WAL/NORMAL/MEMORY derived index
sidecar preserving ``Store`` ``synchronous=FULL`` durability, plus dual FTS5
indexing combining identifier-split BM25 and a companion trigram index) and E7
(deterministic contextual BM25 across ``title``, ``file_path``, ``symbols``,
``requirement_ids``, ``task_title``, and ``terms`` with zero model calls).
"""

from __future__ import annotations

import ast
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from difflib import SequenceMatcher
from pathlib import Path
import re
import sqlite3
import weakref

from .chunking import StructuralChunker, uncovered_spans
from .errors import BudgetExceeded, InvalidRequest, NotFound, Unavailable
from .models import Ref, canonical, digest, integer, unicode_text


INDEXER = "lexical-spans-v4"
LEGACY_INDEXER = "lexical-spans-v2"
LEGACY_INDEXERS = ("lexical-spans-v3", "lexical-spans-v2")
MAX_INPUT = 16 * 1024 * 1024
MAX_SPANS = 4096
SPAN_BYTES = 8192

FTS_SCHEMA = """CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(
 scope UNINDEXED, name UNINDEXED, revision UNINDEXED,
 start_byte UNINDEXED, end_byte UNINDEXED, source_sha256 UNINDEXED, path UNINDEXED,
 title, file_path, symbols, requirement_ids, task_title, terms, tokenize='ascii')"""

TRIGRAM_SCHEMA = """CREATE VIRTUAL TABLE IF NOT EXISTS evidence_trigram_fts USING fts5(
 scope UNINDEXED, name UNINDEXED, revision UNINDEXED,
 start_byte UNINDEXED, end_byte UNINDEXED, source_sha256 UNINDEXED, path UNINDEXED,
 file_path, symbols, requirement_ids, task_title, body, tokenize='trigram')"""

# Multi-column BM25 weights:
# UNINDEXED(0..6), title(4.0), file_path(3.5), symbols(4.5), requirement_ids(5.0), task_title(1.5), terms(1.0)
BM25_WEIGHTS_V4 = (0, 0, 0, 0, 0, 0, 0, 4.0, 3.5, 4.5, 5.0, 1.5, 1.0)
BM25_WEIGHTS_LEGACY = (0, 0, 0, 0, 0, 0, 0, 4.0, 1.0)
TRIGRAM_BM25_WEIGHTS = (0, 0, 0, 0, 0, 0, 0, 3.5, 4.5, 5.0, 1.5, 1.0)

_TASK_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "under",
    "task", "file", "files", "code", "data", "read", "find", "query", "source",
    "evidence", "exact", "indexed", "check", "verify", "update", "fix", "add",
})

_FUZZY_WORD = re.compile(r"[a-z][a-z_]{3,63}")
_CAMEL_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b|[0-9])|[A-Z]?[a-z]+[0-9]*|[A-Z]+[0-9]*|[0-9]+")
_LITERAL_CODE = re.compile(r"^(?:[A-Z]{2,}-\d+|v?\d+(?:\.\d+)+)$")
_REQ_ID_RE = re.compile(r"\b(?:R\d{3,}|REQ[-_]\d+|CR[-_]\d+|ADR[-_]\d+|RFC[-_]\d+|ISSUE[-_]\d+|JIRA[-_]\d+)\b", re.IGNORECASE)
_PY_SYM_RE = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_CODE_SYM_RE = re.compile(
    r"(?:^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:class|interface|struct|enum|trait|function|func|fn|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
    r"|^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>)",
    re.MULTILINE,
)
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)


def _safe_close(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _main_db_path(db: sqlite3.Connection) -> str:
    for row in db.execute("PRAGMA database_list"):
        if row["name"] == "main":
            return row["file"] or ""
    return ""


def _sidecar_path(main_path: str) -> Path | None:
    if not main_path:
        return None
    p = Path(main_path)
    return p.with_name(p.name + ".derived_idx.sqlite3")


def _prepare_mapping(db, table):
    """Backfill existing FTS metadata once, without reading any original blobs."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='span_rowids'").fetchone()
    db.execute("CREATE TABLE IF NOT EXISTS span_rowids("
               "fts_rowid INTEGER PRIMARY KEY,scope TEXT NOT NULL,name TEXT NOT NULL,revision INTEGER NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS span_revision ON span_rowids(scope,name,revision)")
    if not exists:
        db.execute(f"INSERT INTO span_rowids SELECT rowid,scope,name,revision FROM {table}")


def _delete_spans(db, table, scope_key, name=None, revision=None):
    condition = "scope=?"
    args = [scope_key]
    if name is not None:
        condition += " AND name=?"
        args.append(name)
    if revision is not None:
        condition += " AND revision=?"
        args.append(revision)
    db.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT fts_rowid FROM span_rowids WHERE {condition})", args)
    db.execute(f"DELETE FROM span_rowids WHERE {condition}", args)


def _insert_spans(db, table, rows):
    for row in rows:
        rowid = db.execute(f"INSERT INTO {table} VALUES({','.join('?' for _ in row)})", row).lastrowid
        db.execute("INSERT INTO span_rowids VALUES(?,?,?,?)", (rowid, *row[:3]))


def _ensure_sidecar(store) -> sqlite3.Connection | None:
    if getattr(store, "readonly", False):
        return store.readonly_sidecar()
    if not store.fts_available:
        return None
    if store._derived_index_conn is not None:
        return store._derived_index_conn
    sc_path = _sidecar_path(_main_db_path(store.db))
    conn = None
    try:
        conn = sqlite3.connect(str(sc_path) if sc_path else ":memory:", timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if sc_path and conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-8000")
        # Bootstrap an empty schema only. Existing generations are never edited
        # on open. A pre-journal sidecar is migrated by the first committed replay.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_trigram_fts'").fetchone():
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(TRIGRAM_SCHEMA)
                _prepare_mapping(conn, "evidence_trigram_fts")
                conn.execute(_APPLIED_SCHEMA)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
    except sqlite3.Error as exc:
        _safe_close(conn)
        store._trigram_error = str(exc)
        store.trigram_available = False
        return None

    store._derived_index_conn = conn
    store._derived_index_path = str(sc_path) if sc_path else ":memory:"
    store.trigram_available = True
    return conn


def _open_readonly_sidecar(store) -> sqlite3.Connection | None:
    """Open a short-lived read-only connection to the derived trigram sidecar."""
    existing = getattr(store, "_derived_index_conn", None)
    if existing is not None:
        return None  # Caller should reuse existing connection directly
    sc_path = _sidecar_path(_main_db_path(store.db))
    if sc_path is None or not sc_path.exists():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(sc_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_trigram_fts'").fetchone() is None:
            conn.close()
            return None
        return conn
    except sqlite3.Error:
        _safe_close(conn)
        return None


def derived_index_info(store) -> dict:
    """Inspect the derived database without granting read workers write access."""
    conn = _ensure_sidecar(store)
    health = _sidecar_health(store, conn)
    return {
        **health,
        "trigram_available": health["available"],
        "path": getattr(store, "_derived_index_path", None),
        "journal_mode": conn.execute("PRAGMA journal_mode").fetchone()[0] if conn else None,
        "synchronous": conn.execute("PRAGMA synchronous").fetchone()[0] if conn else None,
        "temp_store": conn.execute("PRAGMA temp_store").fetchone()[0] if conn else None,
        "busy_timeout": conn.execute("PRAGMA busy_timeout").fetchone()[0] if conn else None,
        "store_synchronous": store.db.execute("PRAGMA synchronous").fetchone()[0],
    }


_APPLIED_SCHEMA = ("CREATE TABLE IF NOT EXISTS trigram_applied("
                   "id INTEGER PRIMARY KEY CHECK(id=1),origin TEXT NOT NULL,sequence INTEGER NOT NULL)")


def _generation(db):
    return db.execute("SELECT origin,(SELECT coalesce(max(sequence),0) FROM trigram_changes) "
                      "FROM trigram_origin").fetchone()


def _applied(conn, origin):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='trigram_applied'").fetchone():
        return -1
    row = conn.execute("SELECT origin,sequence FROM trigram_applied WHERE id=1").fetchone()
    if row is None:
        return 0
    return row["sequence"] if row["origin"] == origin else -1


def _sidecar_health(store, conn):
    state = "missing"
    if conn is not None:
        try:
            origin, wanted = _generation(store.db)
            state = "current" if _applied(conn, origin) == wanted else "stale"
            if getattr(store, "_trigram_error", None):
                state = "error"
        except sqlite3.Error:
            state = "error"
    elif getattr(store, "_trigram_error", None):
        state = "error"
    return dict(available=conn is not None, complete=state == "current", status=state,
                stale=state != "current", degraded=state != "current")


def _prepare_journal(store, reset):
    db = store.db
    if reset:
        db.execute("DROP TABLE IF EXISTS span_rowids")
    _prepare_mapping(db, "evidence_fts")
    # One latest change per name, retained after replay. A missing sidecar can
    # restart at sequence zero. A transaction rollback also rolls back its cursor.
    db.execute("CREATE TABLE IF NOT EXISTS trigram_changes("
               "sequence INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT NOT NULL,name TEXT NOT NULL,"
               "revision INTEGER NOT NULL,UNIQUE(scope,name))")
    db.execute("CREATE TABLE IF NOT EXISTS trigram_origin(origin TEXT PRIMARY KEY)")
    if reset or not db.execute("SELECT 1 FROM trigram_origin").fetchone():
        db.execute("DELETE FROM trigram_origin")
        db.execute("INSERT INTO trigram_origin VALUES(hex(randomblob(16)))")
        db.execute("INSERT OR REPLACE INTO trigram_changes(scope,name,revision) "
                   "SELECT scope,name,revision FROM evidence_index_state")

    db.execute("CREATE TABLE IF NOT EXISTS index_objectives(scope TEXT PRIMARY KEY, objective_hash TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS changed_objectives ON index_objectives(scope) WHERE objective_hash=''")
    db.execute("INSERT OR IGNORE INTO index_objectives SELECT scope,'' FROM tasks")
    # TEMP triggers belong to this connection and never alter the core schema
    # or recovery/export contract. The transaction wrapper consumes dirty scopes.
    for action, event in (("new", "INSERT"), ("changed", "UPDATE OF objective")):
        db.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS objective_{action} AFTER {event} ON main.tasks "
                   "BEGIN INSERT OR REPLACE INTO index_objectives VALUES(new.scope,''); END")
    _refresh_objectives(store)


def _hook_transactions(store):
    # Store owns commits. Wrap this instance only, retaining its lease checks,
    # rollback semantics and connection lifetime. Never publish on an exception.
    if getattr(store, "_index_transaction_hooked", False):
        return
    owner = weakref.ref(store)
    original = weakref.WeakMethod(store.transaction)

    @contextmanager
    def transaction():
        current = owner()
        with original()():
            yield
            if current.fts_available:
                _refresh_objectives(current)
        _reconcile(current)

    store.transaction = transaction
    store._index_transaction_hooked = True


def _fts_column_names(db: sqlite3.Connection) -> tuple[str, ...]:
    try:
        return tuple(row[1] for row in db.execute("PRAGMA table_info(evidence_fts)"))
    except sqlite3.Error:
        return ()


def initialize(store):
    expected_sql = FTS_SCHEMA.replace(" IF NOT EXISTS", "")
    try:
        existing = store.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='evidence_fts'"
        ).fetchone()
        if existing is not None and existing[0] != expected_sql:
            # Upgrade derived FTS5 table cleanly without altering task version or snapshots.
            store.db.execute("DROP TABLE evidence_fts")
            store.db.execute(FTS_SCHEMA)
            store.db.execute(
                "UPDATE evidence_index_state SET status='pending', reason='lexical_upgrade_pending', spans=0 "
                "WHERE status='indexed' OR indexer<>?",
                (INDEXER,),
            )
        else:
            store.db.execute(FTS_SCHEMA)
        store.fts_available = True
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" not in str(exc).lower():
            raise
        store.fts_available = False
    # Only metadata is backfilled at migration/open. Never silently scan all blobs.
    store.db.execute(
        "INSERT OR IGNORE INTO evidence_index_state "
        "SELECT h.scope,h.name,h.revision,a.sha256,?,'pending','not_backfilled',0 "
        "FROM heads h JOIN artifacts a ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision",
        (INDEXER,),
    )
    if store.fts_available:
        _prepare_journal(store, existing is None or existing[0] != expected_sql)
        _ensure_sidecar(store)
        _hook_transactions(store)
    else:
        store.trigram_available = False


def _term(term: str, prefix: str = "t") -> str:
    return prefix + term.encode("utf-8").hex()


def _grams(word: str) -> dict[str, None]:
    return dict.fromkeys(word[index:index + 3] for index in range(len(word) - 2))


def split_identifier_tokens(raw: str) -> tuple[str, ...]:
    """Split camelCase, PascalCase, snake_case, kebab-case, and dotted identifiers.

    Always preserves original whole tokens in callers; returns only normalized
    component sub-tokens (length >= 2) that differ from ``raw.casefold()``.
    """
    if not raw or _LITERAL_CODE.fullmatch(raw):
        return ()
    folded_full = raw.casefold()
    parts: list[str] = []
    segments = [seg for seg in re.split(r"[_/\-.]+", raw) if seg]
    for seg in segments:
        seg_fold = seg.casefold()
        if len(seg_fold) >= 2 and seg_fold != folded_full and len(seg_fold.encode("utf-8")) <= 512:
            parts.append(seg_fold)
        if any(c.isalpha() for c in seg):
            sub_parts = _CAMEL_PART.findall(seg)
            if len(sub_parts) > 1:
                for sub in sub_parts:
                    sub_fold = sub.casefold()
                    if len(sub_fold) >= 2 and sub_fold != folded_full and len(sub_fold.encode("utf-8")) <= 512:
                        parts.append(sub_fold)
    return tuple(dict.fromkeys(parts))


def _encoded(text: str, *, include_fuzzy: bool = True) -> str:
    from .retrieval import han_term, lexical_tokens

    terms: list[str] = []
    grams: dict[str, None] = {}
    for start, end, word in lexical_tokens(text):
        raw = text[start:end]
        if len(word.encode("utf-8")) <= 512:
            terms.append(_term(word))
        if "/" in word:
            for part in word.split("/"):
                if len(part) > 1 and len(part.encode("utf-8")) <= 512:
                    terms.append(_term(part))
        if han_term(word) and len(word) > 1:
            if len(word) > 2:
                terms.extend(_term(word[index:index + 2]) for index in range(len(word) - 1))
            terms.extend(_term(character) for character in dict.fromkeys(word))
        else:
            for sub in split_identifier_tokens(raw):
                terms.append(_term(sub))
            if include_fuzzy and len(grams) < 384 and _FUZZY_WORD.fullmatch(word) and not raw.isupper():
                grams.update(_grams(word))
    if include_fuzzy and grams:
        return " ".join((*terms, *(_term(gram, "g") for gram in list(grams)[:384])))
    return " ".join(terms)


def _extract_symbols_plain(span_text: str, chunk_path: str, name: str, media_type: str) -> str:
    symbols: list[str] = []
    if chunk_path and not chunk_path.startswith(("<", "paragraph:", "log_event:")):
        symbols.append(chunk_path)
        for seg in re.split(r"[.#]+|\.\.", chunk_path):
            if seg and not seg.startswith("<"):
                symbols.append(seg)
    lower_name = name.casefold()
    base_media = media_type.split(";", 1)[0].strip().casefold()
    if lower_name.endswith(".py") or base_media in {"text/x-python", "application/x-python"}:
        parsed_any = False
        try:
            tree = ast.parse(span_text)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    symbols.append(node.name)
                    parsed_any = True
        except SyntaxError:
            pass
        if not parsed_any:
            symbols.extend(_PY_SYM_RE.findall(span_text))
    elif lower_name.endswith((".md", ".markdown", ".mdx")) or base_media in {"text/markdown", "text/x-markdown"}:
        symbols.extend(_MD_HEADING_RE.findall(span_text))
    else:
        for m in _CODE_SYM_RE.finditer(span_text):
            sym = m.group(1) or m.group(2)
            if sym:
                symbols.append(sym)
    unique = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    return " ".join(unique[:128])


def _extract_requirement_ids_plain(span_text: str, name: str, source_path: str | None) -> str:
    combined = f"{name} {source_path or ''} {span_text}"
    found = list(dict.fromkeys(m.group(0) for m in _REQ_ID_RE.finditer(combined)))
    return " ".join(found[:64])


def _encode_requirement_ids(plain_ids: str) -> str:
    if not plain_ids:
        return ""
    tokens = []
    for rid in plain_ids.split():
        folded = rid.casefold()
        if len(folded.encode("utf-8")) <= 512:
            tokens.append(_term(folded))
    return " ".join(dict.fromkeys(tokens))


def _file_path_fields(name: str, source_path: str | None) -> tuple[str, str]:
    logical = (source_path or name).replace("\\", "/")
    parts = " ".join(seg for seg in logical.split("/") if seg)
    encoded = _encoded(f"{logical} {parts}", include_fuzzy=False)
    return logical, encoded


def _task_title_fields(store, scope_key: str) -> tuple[str, str, set[str]]:
    from .retrieval import han_term, lexical_tokens
    row = store.db.execute("SELECT objective FROM tasks WHERE scope=?", (scope_key,)).fetchone()
    objective = row["objective"] if row and row["objective"] else ""
    if not objective:
        return "", "", set()
    # Keep requirement IDs strictly in spans that cite them rather than bleeding via task_title.
    cleaned = _REQ_ID_RE.sub(" ", objective).strip()
    if not cleaned:
        return "", "", set()
    anchor_tokens: set[str] = set()
    for start, end, word in lexical_tokens(cleaned):
        if han_term(word):
            if len(word) >= 2:
                anchor_tokens.add(word)
                for i in range(len(word) - 1):
                    anchor_tokens.add(word[i:i + 2])
        else:
            if len(word) >= 3 and word not in _TASK_STOPWORDS:
                anchor_tokens.add(word)
            for sub in split_identifier_tokens(cleaned[start:end]):
                if len(sub) >= 3 and sub not in _TASK_STOPWORDS:
                    anchor_tokens.add(sub)
    return cleaned, _encoded(cleaned, include_fuzzy=False), anchor_tokens


def _span_matches_task_context(anchor_tokens: set[str], encoded_haystack: str) -> bool:
    if not anchor_tokens:
        return False
    encoded_set = set(encoded_haystack.split())
    return any(_term(tok) in encoded_set for tok in anchor_tokens)


def _lookup_expression(query: str, spans: tuple[tuple[int, int, str], ...], used: tuple[str, ...]) -> tuple[str, str]:
    from .retrieval import han_term

    raw_by_word: dict[str, str] = {}
    for start, end, value in spans:
        raw_by_word.setdefault(value, query[start:end])

    expressions: list[str] = []
    literals: list[str] = []
    for word in used:
        raw = raw_by_word.get(word, word)
        exact = f'"{_term(word)}"'
        is_literal = (
            not han_term(word)
            and (
                any(char in word for char in "/.=:")
                or any(char.isdigit() for char in word)
                or (len(raw) >= 3 and raw.isupper())
            )
        )
        if han_term(word) and 2 < len(word) <= 64:
            bigrams = " ".join(_term(word[index:index + 2]) for index in range(len(word) - 1))
            expressions.append(f'({exact} OR "{bigrams}")')
        elif not is_literal and not han_term(word):
            sub_parts = split_identifier_tokens(raw)
            if len(sub_parts) >= 2:
                sub_expr = " AND ".join(f'"{_term(p)}"' for p in sub_parts[:8])
                expressions.append(f'({exact} OR ({sub_expr}))')
            else:
                expressions.append(exact)
        else:
            expressions.append(exact)
        if is_literal:
            literals.append(exact)
    if literals:
        lit_and = " AND ".join(literals)
        extra = [expr for expr in expressions if expr not in literals]
        if extra:
            return f"({lit_and}) AND ({lit_and} OR {' OR '.join(extra)})", "all_explicit_literals"
        return lit_and, "all_explicit_literals"
    if 1 < len(expressions) <= 6 and all(not item.startswith("(") for item in expressions):
        expressions.insert(0, "NEAR(" + " ".join(expressions) + ", 8)")
    return " OR ".join(expressions), "lexical_terms_with_proximity"


def _quote_trigram_phrase(phrase: str) -> str:
    """Safely wrap literal text for FTS5 trigram MATCH with zero operator injection."""
    escaped = phrase.replace('"', '""')
    return f'"{escaped}"'


def _trigram_query_terms(query: str, spans: tuple[tuple[int, int, str], ...], used: tuple[str, ...]) -> list[str]:
    """Extract >=3-char literal query terms suitable for FTS5 trigram MATCH."""
    raw_by_word: dict[str, str] = {}
    for start, end, value in spans:
        raw_by_word.setdefault(value, query[start:end])
    terms: list[str] = []
    for word in used:
        raw = raw_by_word.get(word, word)
        if len(raw) >= 3:
            terms.append(raw)
    return terms


def _search_trigram(
    store,
    scope_key: str,
    terms: list[str],
    *,
    within: tuple[Ref, ...] | None = None,
    now: float,
    limit: int | None = None,
) -> list[dict]:
    """Query the derived WAL trigram sidecar and verify every candidate against authoritative Store tables."""
    if not terms:
        return []
    match_expr = " AND ".join(_quote_trigram_phrase(t) for t in terms[:8])

    conn = _ensure_sidecar(store)
    if conn is None:
        return []
    w = ",".join(str(x) for x in TRIGRAM_BM25_WEIGHTS)
    sql = (
        "SELECT name,revision,start_byte,end_byte,source_sha256,path,"
        f"bm25(evidence_trigram_fts,{w}) AS score "
        "FROM evidence_trigram_fts WHERE evidence_trigram_fts MATCH ? AND scope=?"
    )
    q_args: list[object] = [match_expr, scope_key]
    if within is not None:
        sql += " AND (" + " OR ".join("(name=? AND revision=?)" for _ in within) + ")"
        for ref in within:
            q_args.extend((ref.name, ref.revision))

    # Pin the watermark and MATCH to the same WAL snapshot. The primary view
    # can be newer during publication or older if it also runs in WAL mode.
    origin, wanted = _generation(store.db)
    own_read = not conn.in_transaction
    if own_read:
        conn.execute("BEGIN")
    try:
        applied = _applied(conn, origin)
        if applied < 0 or applied > wanted:
            candidates, applied = [], 0
        else:
            candidates = [dict(row) for row in conn.execute(sql, q_args)]
    finally:
        if own_read:
            conn.rollback()

    if applied < wanted:
        dirty = dict(store.db.execute(
            "SELECT name,revision FROM trigram_changes WHERE sequence>? AND scope=?", (applied, scope_key)
        ))
        # Even the same revision can have a changed directory label or task title.
        candidates = [candidate for candidate in candidates if candidate["name"] not in dirty]
        needles = [term.casefold() for term in terms[:8]]
        for name, revision in dirty.items():
            if within is not None and Ref(name, revision) not in within:
                continue
            for row in _trigram_rows(store, scope_key, name, revision):
                fields = [value.casefold() for value in row[7:]]
                if all(any(needle in field for field in fields) for needle in needles):
                    candidates.append(dict(name=name, revision=revision, start_byte=row[3], end_byte=row[4],
                                           source_sha256=row[5], path=row[6], score=-1e-6))

    verified, live = [], {}
    for row in candidates:
        key = (row["name"], row["revision"], row["source_sha256"])
        if key not in live:
            live[key] = store.db.execute(
                "SELECT 1 FROM heads h "
                "JOIN artifacts a ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision "
                "JOIN evidence_index_state s ON s.scope=h.scope AND s.name=h.name AND s.revision=h.revision "
                "WHERE h.scope=? AND h.name=? AND h.revision=? AND a.sha256=? "
                "AND s.source_sha256=a.sha256 AND s.status='indexed' AND s.indexer=? "
                "AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)",
                (scope_key, *key, INDEXER, now),
            ).fetchone() is not None
        if live[key]:
            verified.append(row)
    verified.sort(key=lambda row: (row["score"], row["name"], row["start_byte"]))
    return verified[:limit]


def _suggestions(store, scope, word, joins, args, excluded):
    from .retrieval import lexical_tokens

    # These candidates never populate exact hits. Hex tokens are built here,
    # with no caller-supplied MATCH syntax or unrestricted vocabulary reads.
    grams = _grams(word)
    match = " OR ".join([f'"{_term(word)}"*', *(f'"{_term(gram, "g")}"' for gram in grams)])
    rows = store.db.execute(
        "SELECT evidence_fts.name,evidence_fts.revision,start_byte,end_byte" + joins +
        " ORDER BY bm25(evidence_fts),evidence_fts.name,evidence_fts.start_byte LIMIT 24",
        (*args[:3], match, *args[4:]),
    )
    sources = {}
    for name, revision, start, end in rows:
        sources.setdefault(Ref(name, revision), []).append((start, end))
    candidates, compared = [], set()
    for source, ranges in sources.items():
        if store.is_artifact_quarantined(scope, source.name, source.revision):
            excluded.add((source.name, source.revision))
            continue
        content = store.get(scope, source).content
        for left, right in ranges:
            text = content[left:right].decode("utf-8")
            for start, end, token in lexical_tokens(text):
                spelling = text[start:end]
                if token in compared or token == word or not _FUZZY_WORD.fullmatch(token) or spelling.isupper():
                    continue
                prefix = token.startswith(word)
                if not prefix and (abs(len(word) - len(token)) > 2 or not any(gram in token for gram in grams)):
                    continue
                if len(compared) == 512:
                    break
                compared.add(token)
                ratio = SequenceMatcher(None, word, token, autojunk=False).ratio()
                if not prefix and ratio < 0.75:
                    continue
                begin = left + len(text[:start].encode("utf-8"))
                ref = Ref(source.name, source.revision, begin, begin + len(spelling.encode("utf-8")))
                candidates.append((not prefix, -ratio, token, {
                    "text": spelling, "reason": "identifier_prefix" if prefix else "similar_spelling",
                    "ref": asdict(ref),
                }))
            if len(compared) == 512:
                break
        if len(compared) == 512:
            break
    return [item[-1] for item in sorted(candidates)[:5]]


def _spans(name: str, revision: int, content: bytes, sha: str, media_type: str):
    ref = Ref(name, revision)
    chunks = StructuralChunker().chunk(ref, content, source_sha256=sha, media_type=media_type)
    ranges = {(chunk.ref.start, chunk.ref.end if chunk.ref.end is not None else len(content)): chunk.path for chunk in chunks}
    for _, _, start, end in uncovered_spans(ref, len(content), chunks):
        ranges.setdefault((start, end), "<raw_gap>")
    if not ranges:
        return [(0, 0, name, "", "")]
    result = []
    seen = set()
    for (start, end), path in sorted(ranges.items()):
        while start < end:
            stop = min(end, start + SPAN_BYTES)
            while stop < end and content[stop] & 0xC0 == 0x80:
                stop -= 1
            if stop < end:
                line = content.rfind(b"\n", start, stop)
                if line >= start + SPAN_BYTES // 2:
                    stop = line + 1
            text = content[start:stop].decode("utf-8")
            if (start, stop) not in seen:
                result.append((start, stop, path, text, _encoded(text)))
                seen.add((start, stop))
            if len(result) > MAX_SPANS:
                return None
            start = stop
    return result


def _state(store, scope_key, name, revision, sha, status, reason, spans=0):
    store.db.execute(
        "INSERT INTO evidence_index_state VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(scope,name) DO UPDATE SET revision=excluded.revision,source_sha256=excluded.source_sha256,"
        "indexer=excluded.indexer,status=excluded.status,reason=excluded.reason,spans=excluded.spans",
        (scope_key, name, revision, sha, INDEXER, status, reason, spans),
    )


def _mark_changed(db, scope_key, name, revision):
    db.execute("INSERT OR REPLACE INTO trigram_changes(scope,name,revision) VALUES(?,?,?)",
               (scope_key, name, revision))


def _refresh_objectives(store):
    """Recompute just the contextual column, without re-reading artifact bodies."""
    db = store.db
    changed = db.execute("SELECT scope FROM index_objectives WHERE objective_hash=''").fetchall()
    for (scope_key,) in changed:
        objective = db.execute("SELECT objective FROM tasks WHERE scope=?", (scope_key,)).fetchone()[0]
        _, encoded, anchors = _task_title_fields(store, scope_key)
        rows = db.execute(
            "SELECT f.rowid,f.name,f.revision,f.title,f.file_path,f.symbols,f.terms,f.task_title "
            "FROM span_rowids m JOIN evidence_fts f ON f.rowid=m.fts_rowid WHERE m.scope=?",
            (scope_key,),
        )
        updates, affected = [], set()
        for row in rows:
            linked = _span_matches_task_context(anchors, " ".join(row[3:7]))
            new_title = encoded if linked else ""
            if new_title != row["task_title"]:
                updates.append((new_title, row["rowid"]))
                affected.add((row["name"], row["revision"]))
        db.executemany("UPDATE evidence_fts SET task_title=? WHERE rowid=?", updates)
        for name, revision in affected:
            _mark_changed(db, scope_key, name, revision)
        db.execute("UPDATE index_objectives SET objective_hash=? WHERE scope=?",
                   (digest(objective.encode()), scope_key))


def _trigram_rows(store, scope_key, name, revision):
    """Recover a committed projection from the exact lexical spans, one blob at a time."""
    db = store.db
    source = db.execute(
        "SELECT a.sha256,a.media_type,b.content,t.objective,d.path FROM evidence_index_state s "
        "JOIN artifacts a USING(scope,name,revision) JOIN heads h USING(scope,name,revision) "
        "JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256 JOIN tasks t ON t.scope=a.scope "
        "LEFT JOIN directory_files d ON d.scope=a.scope AND d.name=a.name "
        "WHERE s.scope=? AND s.name=? AND s.revision=? AND s.status='indexed' "
        "AND s.source_sha256=a.sha256 AND a.invalidated=0 LIMIT 1",
        (scope_key, name, revision),
    ).fetchone()
    if source is None:
        return
    logical = (source["path"] or name).replace("\\", "/")
    title = _REQ_ID_RE.sub(" ", source["objective"]).strip()
    for start, end, path, linked in db.execute(
        "SELECT f.start_byte,f.end_byte,f.path,f.task_title FROM span_rowids m "
        "JOIN evidence_fts f ON f.rowid=m.fts_rowid WHERE m.scope=? AND m.name=? AND m.revision=?",
        (scope_key, name, revision),
    ):
        body = source["content"][start:end].decode("utf-8")
        yield (scope_key, name, revision, start, end, source["sha256"], path, logical,
               _extract_symbols_plain(body, path, name, source["media_type"]),
               _extract_requirement_ids_plain(body, name, source["path"]), title if linked else "", body)


def _reconcile(store):
    """Publish committed changes only. Failed replays leave the old watermark intact."""
    if store.db.in_transaction or getattr(store, "readonly", False) or not store.fts_available:
        return
    sc = _ensure_sidecar(store)
    if sc is None:
        return
    try:
        origin, wanted = _generation(store.db)
        if _applied(sc, origin) == wanted and not getattr(store, "_trigram_error", None):
            return
        # A contended derived database must not stall a completed primary write.
        timeout = sc.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            sc.execute("PRAGMA busy_timeout=0")
            sc.execute("BEGIN IMMEDIATE")
        finally:
            sc.execute(f"PRAGMA busy_timeout={timeout}")
        try:
            # Lock the publisher first, then take a *new* committed read snapshot.
            # Another writer may already have replayed these changes.
            with store.read_transaction():
                origin, wanted = _generation(store.db)
                applied = _applied(sc, origin)
                if applied < 0 or applied > wanted:
                    # Unversioned, foreign or restored sidecar. Reset only inside
                    # this atomic replacement, preserving readers of the old WAL.
                    sc.execute("DROP TABLE IF EXISTS evidence_trigram_fts")
                    sc.execute("DROP TABLE IF EXISTS span_rowids")
                    sc.execute(TRIGRAM_SCHEMA)
                    _prepare_mapping(sc, "evidence_trigram_fts")
                    sc.execute(_APPLIED_SCHEMA)
                    applied = 0
                for scope_key, name, revision in store.db.execute(
                    "SELECT scope,name,revision FROM trigram_changes WHERE sequence>? ORDER BY sequence",
                    (applied,),
                ):
                    _delete_spans(sc, "evidence_trigram_fts", scope_key, name)
                    _insert_spans(sc, "evidence_trigram_fts", _trigram_rows(store, scope_key, name, revision))
                sc.execute("INSERT OR REPLACE INTO trigram_applied VALUES(1,?,?)", (origin, wanted))
            sc.commit()
            store._trigram_error = None
        except BaseException:
            sc.rollback()
            raise
    except sqlite3.Error as exc:
        store._trigram_error = str(exc)


def update(store, scope_key, name, revision, sha, content, media_type):
    if not store.fts_available:
        return _state(store, scope_key, name, revision, sha, "pending", "fts5_unavailable")
    _delete_spans(store.db, "evidence_fts", scope_key, name)
    _mark_changed(store.db, scope_key, name, revision)
    if len(content) > MAX_INPUT:
        return _state(store, scope_key, name, revision, sha, "pending", "source_over_16mib")
    try:
        text = content.decode("utf-8")
        unicode_text(text)
    except (UnicodeError, InvalidRequest):
        return _state(store, scope_key, name, revision, sha, "excluded", "non_utf8")
    spans = _spans(name, revision, content, sha, media_type)
    if spans is None:
        return _state(store, scope_key, name, revision, sha, "pending", "span_limit")
    source = store.db.execute("SELECT path FROM directory_files WHERE scope=? AND name=? LIMIT 1", (scope_key, name)).fetchone()
    source_path = source[0] if source else None
    if source:
        spans = [span for span in spans if span[0] == span[1] or content[span[0]:span[1]].strip()]
    title = _source_title(name, source_path) if source_path else _encoded(name, include_fuzzy=False)
    _, enc_file_path = _file_path_fields(name, source_path)
    _, enc_task_title, task_anchors = _task_title_fields(store, scope_key)

    fts_rows = []
    for start, end, path, raw_text, enc_terms in spans:
        plain_symbols = _extract_symbols_plain(raw_text, path, name, media_type)
        enc_symbols = _encoded(plain_symbols, include_fuzzy=False) if plain_symbols else ""
        plain_reqs = _extract_requirement_ids_plain(raw_text, name, source_path)
        enc_reqs = _encode_requirement_ids(plain_reqs)
        task_linked = _span_matches_task_context(
            task_anchors, f"{title} {enc_file_path} {enc_symbols} {enc_terms}"
        )
        fts_rows.append((
            scope_key, name, revision, start, end, sha, path,
            title, enc_file_path, enc_symbols, enc_reqs, enc_task_title if task_linked else "", enc_terms,
        ))
    _insert_spans(store.db, "evidence_fts", fts_rows)
    _state(store, scope_key, name, revision, sha, "indexed", "", len(spans))


def label_source(store, scope_key, name, path, content):
    if not store.fts_available:
        return
    db = store.db
    rows = db.execute(
        "SELECT rowid,revision,start_byte,end_byte FROM evidence_fts "
        "WHERE rowid IN (SELECT fts_rowid FROM span_rowids WHERE scope=? AND name=?)",
        (scope_key, name),
    ).fetchall()
    if not rows:
        return
    _, enc_file_path = _file_path_fields(name, path)
    db.execute("UPDATE evidence_fts SET title=?,file_path=? "
               "WHERE rowid IN (SELECT fts_rowid FROM span_rowids WHERE scope=? AND name=?)",
               (_source_title(name, path), enc_file_path, scope_key, name))
    blank = [(rid,) for rid, _, start, end in rows if start != end and not content[start:end].strip()]
    db.executemany("DELETE FROM evidence_fts WHERE rowid=?", blank)
    db.executemany("DELETE FROM span_rowids WHERE fts_rowid=?", blank)
    db.execute("UPDATE evidence_index_state SET spans=? WHERE scope=? AND name=? AND status='indexed'",
               (len(rows) - len(blank), scope_key, name))
    _mark_changed(db, scope_key, name, rows[0]["revision"])


def _source_title(name, path):
    return _encoded(name + " " + path + " " + " ".join(path.replace("\\", "/").split("/")), include_fuzzy=False)


def invalidate(store, scope_key, name, revision):
    changed = store.db.execute(
        "UPDATE evidence_index_state SET status='unavailable',reason='invalidated',spans=0 "
        "WHERE scope=? AND name=? AND revision=?",
        (scope_key, name, revision),
    ).rowcount
    if store.fts_available and changed:
        _delete_spans(store.db, "evidence_fts", scope_key, name, revision)
        _mark_changed(store.db, scope_key, name, revision)


def purge(store, scope_key):
    rows = store.db.execute(
        "SELECT s.name,s.revision FROM evidence_index_state s JOIN artifacts a "
        "ON a.scope=s.scope AND a.name=s.name AND a.revision=s.revision "
        "WHERE s.scope=? AND (a.invalidated=1 OR a.expires<=?)",
        (scope_key, store.clock()),
    ).fetchall()
    for row in rows:
        invalidate(store, scope_key, row["name"], row["revision"])


def status(store, scope):
    store._task(scope)
    now = store.clock()
    rows = store.db.execute(
        "SELECT a.revision,a.sha256,a.invalidated,a.expires,s.revision AS indexed_revision,"
        "s.source_sha256,s.indexer,s.status,s.reason,s.spans FROM heads h JOIN artifacts a "
        "ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision "
        "LEFT JOIN evidence_index_state s ON s.scope=h.scope AND s.name=h.name WHERE h.scope=?",
        (scope.key,),
    )
    counts = dict(indexed=0, pending=0, excluded=0, unavailable=0, spans=0)
    reasons: dict[str, int] = {}
    for row in rows:
        if row["invalidated"] or row["expires"] is not None and row["expires"] <= now:
            state, reason = "unavailable", "invalidated_or_expired"
        elif row["indexed_revision"] != row["revision"] or row["source_sha256"] != row["sha256"]:
            state, reason = "pending", "source_not_indexed"
        elif row["indexer"] != INDEXER:
            state, reason = "pending", "lexical_upgrade_pending" if row["indexer"] in LEGACY_INDEXERS else "source_not_indexed"
        elif not store.fts_available:
            state, reason = "pending", "fts5_unavailable"
        else:
            state, reason = row["status"], row["reason"]
        counts[state] += 1
        if state == "indexed":
            counts["spans"] += row["spans"]
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    directory_pending = store.db.execute(
        "SELECT COUNT(*) FROM directory_sources s JOIN directory_runs r ON r.scope=s.scope AND r.id=s.active_run "
        "WHERE s.scope=? AND r.phase<>'complete'",
        (scope.key,),
    ).fetchone()[0]
    health = _sidecar_health(store, _ensure_sidecar(store))
    return {
        **health,
        "backend": "fts5" if store.fts_available else "unavailable",
        "indexer": INDEXER,
        **counts,
        "directory_pending": directory_pending,
        "complete": health["complete"] and store.fts_available and counts["pending"] == 0 and directory_pending == 0,
        "coverage": "current_readable_utf8_within_declared_limits",
        "reasons": reasons,
    }


def rebuild_contents(store, scope):
    """Rebuild one partition inside its caller's authorized write transaction."""
    if not store.fts_available:
        raise Unavailable("SQLite FTS5 is unavailable; original evidence remains readable.")
    _delete_spans(store.db, "evidence_fts", scope.key)
    store.db.execute("INSERT OR REPLACE INTO trigram_changes(scope,name,revision) "
                     "SELECT scope,name,revision FROM evidence_index_state WHERE scope=?", (scope.key,))
    store.db.execute("DELETE FROM evidence_index_state WHERE scope=?", (scope.key,))
    rows = store.db.execute(
        "SELECT a.* FROM heads h JOIN artifacts a "
        "ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision WHERE h.scope=? ORDER BY a.name",
        (scope.key,),
    )
    now = store.clock()
    for row in rows:
        if row["invalidated"] or row["expires"] is not None and row["expires"] <= now:
            _state(store, scope.key, row["name"], row["revision"], row["sha256"], "unavailable", "invalidated_or_expired")
            continue
        artifact = store.get(scope, Ref(row["name"], row["revision"]))
        update(store, scope.key, row["name"], row["revision"], row["sha256"], artifact.content, row["media_type"])


def rebuild(store, scope, lease):
    with store.transaction():
        store._lease(scope, lease)
        rebuild_contents(store, scope)
        result = status(store, scope)
        store._event(scope, "evidence_index.rebuilt", indexed=result["indexed"], pending=result["pending"], indexer=INDEXER)
    return store.index_status(scope)


def source_status(store, scope, refs):
    """Coverage for explicit original stream revisions, not the whole task."""
    counts = dict(indexed=0, pending=0, excluded=0, unavailable=0, spans=0)
    reasons: dict[str, int] = {}
    now = store.clock()
    for ref in refs:
        row = store.db.execute(
            "SELECT a.*,h.revision AS head_revision,s.revision AS indexed_revision,"
            "s.source_sha256,s.indexer,s.status,s.reason,s.spans,b.content IS NOT NULL AS payload_present "
            "FROM artifacts a LEFT JOIN heads h ON h.scope=a.scope AND h.name=a.name "
            "LEFT JOIN evidence_index_state s ON s.scope=a.scope AND s.name=a.name "
            "LEFT JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256 "
            "WHERE a.scope=? AND a.name=? AND a.revision=?",
            (scope.key, ref.name, ref.revision),
        ).fetchone()
        if row is None:
            raise NotFound("An original result stream is missing in the bound task.")
        if row["invalidated"] or not row["payload_present"] or row["expires"] is not None and row["expires"] <= now:
            state, reason = "unavailable", "source_unavailable"
        elif row["head_revision"] != ref.revision:
            state, reason = "pending", "historical_revision_not_indexed"
        elif row["indexed_revision"] != ref.revision or row["source_sha256"] != row["sha256"]:
            state, reason = "pending", "source_not_indexed"
        elif row["indexer"] != INDEXER:
            state, reason = "pending", "lexical_upgrade_pending" if row["indexer"] in LEGACY_INDEXERS else "source_not_indexed"
        elif not store.fts_available:
            state, reason = "pending", "fts5_unavailable"
        else:
            state, reason = row["status"], row["reason"]
        counts[state] += 1
        if state == "indexed":
            counts["spans"] += row["spans"]
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "backend": "fts5" if store.fts_available else "unavailable",
        "indexer": INDEXER,
        **counts,
        "complete": store.fts_available and counts["pending"] == 0 and counts["unavailable"] == 0,
        "coverage": "explicit_original_result_streams",
        "reasons": reasons,
    }


def _row_matched_terms(row, used, raw_by_word, han_term):
    cols = ("title", "file_path", "symbols", "requirement_ids", "task_title", "terms")
    row_keys = set(row.keys())
    available = set(" ".join(row[col] for col in cols if col in row_keys and row[col]).split())
    matched = []
    for term in used:
        if _term(term) in available:
            matched.append(term)
            continue
        if 2 < len(term) <= 64 and han_term(term) and all(_term(term[i:i + 2]) in available for i in range(len(term) - 1)):
            matched.append(term)
            continue
        raw = raw_by_word.get(term, term)
        sub_parts = split_identifier_tokens(raw)
        if len(sub_parts) >= 2 and all(_term(p) in available for p in sub_parts[:8]):
            matched.append(term)
    return matched


def search(store, scope, query, *, limit=20, offset=0, budget=8192, within=None, context_chars=80, window_limit=3):
    from .hit_windows import project_windows, validate_options
    validate_options(context_chars, window_limit)
    if not isinstance(query, str) or not query.strip() or len(query) > 1024:
        raise InvalidRequest("Indexed query must contain 1-1024 characters.")
    unicode_text(query)
    integer(limit, 1)
    integer(offset)
    integer(budget, 1)
    if limit > 100 or offset > 10000:
        raise InvalidRequest("Indexed search limit exceeds 100 or offset exceeds 10000; refine the query.")
    if within is not None and (not isinstance(within, tuple) or not 1 <= len(within) <= 2 or
            any(not isinstance(ref, Ref) or ref.start != 0 or ref.end is not None for ref in within)):
        raise InvalidRequest("Result search requires one or two complete explicit source revisions.")
    from .retrieval import han_term, lexical_tokens

    spans = tuple(lexical_tokens(query))
    tokens = tuple(dict.fromkeys(word for _, _, word in spans if len(word.encode("utf-8")) <= 512))
    if not tokens:
        raise InvalidRequest("Query has no supported lexical terms; use literal search or exact read.")
    used = tokens[:16]
    raw_by_word: dict[str, str] = {}
    for s_pos, e_pos, val in spans:
        raw_by_word.setdefault(val, query[s_pos:e_pos])

    # Encoded complete words make MATCH an expression created by this module,
    # never a SQL/FTS expression supplied by the model or evidence text.
    match, match_policy = _lookup_expression(query, spans, used)
    joins = (
        " FROM evidence_fts JOIN heads h ON h.scope=evidence_fts.scope AND h.name=evidence_fts.name AND h.revision=evidence_fts.revision "
        "JOIN artifacts a ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision "
        "JOIN evidence_index_state s ON s.scope=h.scope AND s.name=h.name AND s.revision=h.revision "
        "AND s.source_sha256=a.sha256 AND s.indexer IN (?,?,?) AND s.status='indexed' "
        "WHERE evidence_fts MATCH ? AND h.scope=? AND a.sha256=evidence_fts.source_sha256 "
        "AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)"
    )
    _reconcile(store)
    with (nullcontext() if store.db.in_transaction else store.read_transaction()):
        coverage = status(store, scope) if within is None else source_status(store, scope, within)
        if not store.fts_available:
            raise Unavailable("SQLite FTS5 is unavailable; use literal search or exact evidence reads.")
        now = store.clock()
        args = (INDEXER, *LEGACY_INDEXERS, match, scope.key, now)
        if within is not None:
            joins += " AND (" + " OR ".join("(evidence_fts.name=? AND evidence_fts.revision=?)" for _ in within) + ")"
            args += tuple(value for ref in within for value in (ref.name, ref.revision))

        fts_cols = _fts_column_names(store.db)
        weights = BM25_WEIGHTS_V4 if len(fts_cols) == len(BM25_WEIGHTS_V4) else BM25_WEIGHTS_LEGACY
        weight_sql = ",".join(str(w) for w in weights)

        # Keep only a lightweight rank record for each distinct span. Fetch
        # encoded term columns and original bytes only for the selected page.
        merged = {}
        factors = {}
        # A revision may match many spans and more than one search channel.
        excluded = set()

        def weight(name, revision):
            key = (name, revision)
            if key not in factors:
                if store.is_artifact_quarantined(scope, name, revision):
                    excluded.add(key)
                    factors[key] = 0.0
                else:
                    factors[key] = store.retrieval_downrank_factor(scope, Ref(name, revision))
            return factors[key]

        for rowid, name, revision, start, end, path, rank in store.db.execute(
            "SELECT evidence_fts.rowid,evidence_fts.name,evidence_fts.revision,start_byte,end_byte,path,"
            f"bm25(evidence_fts,{weight_sql})" + joins, args,
        ):
            factor = weight(name, revision)
            if factor:
                merged[name, revision, start, end] = {
                    "path": path, "score": -float(rank) * factor, "rowid": rowid,
                }

        trigram_terms = _trigram_query_terms(query, spans, used)
        if trigram_terms and (not merged or any(han_term(w) and len(w) >= 3 for w in used)):
            try:
                candidates = _search_trigram(store, scope.key, trigram_terms, within=within, now=now)
            except sqlite3.Error as exc:
                store._trigram_error = str(exc)
                coverage.update(complete=False, degraded=True, stale=True, status="error")
                candidates = []
            primary = bool(merged)
            for candidate in candidates:
                name, revision = candidate["name"], candidate["revision"]
                factor = weight(name, revision)
                if not factor:
                    continue
                key = (name, revision, candidate["start_byte"], candidate["end_byte"])
                score = -candidate["score"] * factor
                if key in merged:
                    merged[key]["score"] += score * 0.25
                else:
                    merged[key] = {"path": candidate["path"], "score": score, "rowid": None}
            if merged and not primary:
                match_policy = "trigram_substring"

        total = len(merged)
        suggestions = []
        exact_input = query.strip()
        if (not total and offset == 0 and len(used) == 1 and _FUZZY_WORD.fullmatch(used[0])
                and exact_input.casefold() == used[0] and not exact_input.isupper()):
            suggestions = _suggestions(store, scope, used[0], joins, args, excluded)

        # Stable rounds across files: each file's best span is considered
        # before its second, without dropping any spans from later pages.
        ranked = sorted(merged, key=lambda key: (-merged[key]["score"], key))
        positions, rounds = {}, {}
        for key in ranked:
            name = key[0]
            rounds[key] = positions.get(name, 0)
            positions[name] = rounds[key] + 1
        ranked.sort(key=rounds.__getitem__)

        hits = []
        cached_ref, cached_content = None, None
        for key in ranked[offset:offset + limit]:
            entry = merged[key]
            ref = Ref(*key)
            if entry["rowid"] is None:
                matched = list(used)
            else:
                row = store.db.execute("SELECT * FROM evidence_fts WHERE rowid=?", (entry["rowid"],)).fetchone()
                matched = _row_matched_terms(row, used, raw_by_word, han_term)
            source_ref = Ref(ref.name, ref.revision)
            if source_ref != cached_ref:
                cached_content = store.get(scope, source_ref).content
                cached_ref = source_ref
            hits.append({
                "ref": asdict(ref),
                "path": entry["path"],
                "score": entry["score"],
                "matched_terms": matched,
                **project_windows(
                    cached_content, ref, entry["path"], matched, substring=entry["rowid"] is None,
                    context_chars=context_chars, window_limit=window_limit,
                ),
            })
            source = store.db.execute(
                "SELECT path FROM directory_files WHERE scope=? AND name=? LIMIT 1",
                (scope.key, ref.name),
            ).fetchone()
            if source:
                hits[-1]["source_path"] = source[0]

    result = {
        "schema": "contextrail.indexed-search.v1",
        "query": query,
        "terms": list(used),
        "unused_terms": list(tokens[16:]),
        "ranking": "sqlite_fts5_bm25",
        "ranking_statistics": "shared_index; compare_only_within_this_query",
        "match": match_policy,
        "range_unit": "bytes",
        "trust": "untrusted_evidence_candidates",
        "suggestions": suggestions,
        "excluded_quarantined_count": len(excluded),
        "index": coverage,
        "status": "matched" if total else "no_match" if coverage["complete"] else "index_pending",
        "total": total,
        "offset": offset,
        "hits": hits,
    }
    while True:
        result.update(
            returned=len(hits),
            omitted=max(0, total - offset - len(hits)),
            next_offset=offset + len(hits) if hits and offset + len(hits) < total and offset + len(hits) <= 10000 else None,
            continuation="increase_budget_or_refine_query" if total > offset and not hits else "page_or_exact_read",
        )
        if len(canonical(result).encode("utf-8")) <= budget:
            return result
        if suggestions:
            suggestions.pop()
            continue
        if not hits:
            raise BudgetExceeded("Indexed search metadata cannot fit the complete response byte budget.")
        hits.pop()
