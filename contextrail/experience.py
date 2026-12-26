"""Explicit experience review over the original, processed native event stream."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import math
import re
import sqlite3
import time
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from .errors import AccessDenied, BudgetExceeded, Conflict, InvalidRequest, NotFound, Unavailable
from .models import identifier, integer
from .query_sources import SourceFailure, connect_events
from .sanitization import CaptureError, clean_text, strip_unicode_backdoors
from .source_events import canonical, workspace_key
from .taint import DEFAULT_UNTRUSTED_TAINT, IntegrityTaint, TaintLabel, fold, join, user_direct_taint
from .timeline_index import classification, exec_outcomes, occurrence

MAX_EVENTS_PER_SESSION = 400
MAX_EVENT_BYTES = 65536
MAX_ACTION_BYTES = 512
MAX_WORKFLOW_GAP_SECONDS = 300
DEFAULT_DRAFT_TTL_SECONDS = 7 * 24 * 3600
ANOMALY_MIN_QUERIES = 10
ANOMALY_SHARE_THRESHOLD = 0.60
ANOMALY_ZSCORE_THRESHOLD = 2.5
ANOMALY_WINDOW_QUERIES = 100
EXEC_COMPLETED = re.compile(r"Script completed\r?\nWall time [0-9]+(?:\.[0-9]+)? seconds\r?\nOutput:\s*")
EXEC_CHILD_CALL = re.compile(r"\btools\.exec_command\s*\(")

REJECTIONS = """
CREATE TABLE IF NOT EXISTS experience_rejections (
    id INTEGER PRIMARY KEY,
    workspace TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    event_ids TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    UNIQUE(workspace, candidate_id, evidence_version)
)
"""

DECLASSIFICATIONS = """
CREATE TABLE IF NOT EXISTS experience_declassifications (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    from_taint TEXT NOT NULL,
    to_taint TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    granted_at REAL NOT NULL,
    expires_at REAL,
    rolled_back_at REAL
)
"""

PROMOTIONS = """
CREATE TABLE IF NOT EXISTS experience_promotions (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    rule TEXT NOT NULL,
    taint_json TEXT NOT NULL,
    event_ids TEXT NOT NULL,
    source_sessions TEXT NOT NULL,
    promoted_at REAL NOT NULL,
    rolled_back_at REAL,
    rollback_reason TEXT
)
"""

QUARANTINE = """
CREATE TABLE IF NOT EXISTS experience_quarantine (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    event_id TEXT NOT NULL,
    native_session TEXT,
    reason TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    UNIQUE(workspace, event_id)
)
"""

AUDIT_EVENTS = """
CREATE TABLE IF NOT EXISTS experience_audit_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL,
    kind TEXT NOT NULL,
    at REAL NOT NULL,
    metadata TEXT NOT NULL
)
"""

EXPERIENCE_ITEMS = """
CREATE TABLE IF NOT EXISTS experience_items (
    workspace TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    category TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('draft','active','deprecated','rolled_back')),
    taint_json TEXT NOT NULL,
    evidence_refs TEXT NOT NULL,
    source_sessions TEXT NOT NULL,
    event_ids TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0,
    upvotes INTEGER NOT NULL DEFAULT 0,
    downvotes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    deprecated_at REAL,
    deprecation_reason TEXT,
    rolled_back_at REAL,
    rollback_reason TEXT,
    anomaly_flagged INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(workspace, item_id)
)
"""

EXPERIENCE_DELTAS = """
CREATE TABLE IF NOT EXISTS experience_deltas (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    delta_id TEXT NOT NULL,
    workspace TEXT NOT NULL,
    item_id TEXT NOT NULL,
    op TEXT NOT NULL CHECK(op IN ('add','modify','deprecate')),
    from_version INTEGER,
    to_version INTEGER NOT NULL,
    previous_text TEXT,
    new_text TEXT,
    evidence_refs TEXT NOT NULL,
    reason TEXT,
    recorded_at REAL NOT NULL
)
"""

EXPERIENCE_RETRIEVAL_HITS = """
CREATE TABLE IF NOT EXISTS experience_retrieval_hits (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace TEXT NOT NULL,
    query_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    recorded_at REAL NOT NULL
)
"""

EXPERIENCE_RULE_DRAFTS = """
CREATE TABLE IF NOT EXISTS experience_rule_drafts (
    id TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    evidence_version TEXT NOT NULL,
    target TEXT NOT NULL,
    rule TEXT NOT NULL,
    baseline TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('review_required','already_present','promoted','expired','rolled_back')),
    taint_json TEXT NOT NULL,
    auto_promotion_allowed INTEGER NOT NULL DEFAULT 0,
    event_ids TEXT NOT NULL,
    source_sessions TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    promoted_at REAL,
    rolled_back_at REAL,
    rollback_reason TEXT
)
"""


def _id(kind, value):
    return uuid5(NAMESPACE_URL, "contextrail/experience/v1/" + kind + "/" + canonical(value)).hex


def _window(binding, since, until):
    if binding is None or len({session for _, session in binding.native_sessions}) < 2:
        raise InvalidRequest("Bind at least two distinct native sessions for experience review.")
    start, start_seconds, _ = occurrence(since)
    stop, stop_seconds, _ = occurrence(until)
    if ((since is not None and start is None) or (until is not None and stop is None)
            or (start is not None and stop is not None and start_seconds >= stop_seconds)):
        raise InvalidRequest("Use an increasing time range with explicit time zones.")
    return start, stop


def _action(body):
    tool = body.get("tool")
    args = body.get("arguments")
    if not isinstance(tool, str) or not tool:
        return None
    if tool == "exec" and isinstance(args, str) and args.strip():
        action = {"tool": tool, "script": args.strip()}
    elif tool in {"functions.exec_command", "Bash"} and isinstance(args, dict):
        command = args.get("cmd", args.get("command", args.get("argv")))
        if not (isinstance(command, str) and command.strip() or
                isinstance(command, list) and command and all(isinstance(arg, str) for arg in command)):
            return None
        # An explicit workdir carries meaning. Transport timeouts and output caps do not.
        cwd = args.get("workdir") or args.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            return None
        action = {"tool": "Bash", "command": command, "workdir": workspace_key(cwd) if cwd else None}
        # Shell selection and profile loading can change the same command.
        for name in ("shell", "login", "env"):
            if name in args:
                action[name] = args[name]
    elif isinstance(args, (dict, list)):
        action = {"tool": body.get("original_tool") or tool, "arguments": args}
    else:
        return None
    encoded = canonical(action)
    if "[REDACTED" in encoded or len(encoded.encode("utf-8")) > MAX_ACTION_BYTES:
        return None
    return action


def _outcome(client, action, body):
    state = body.get("error_state")
    output = body.get("output")
    codes, failed_output, incomplete = [], "", False
    if client == "codex" and action["tool"] == "Bash":
        codes, failed_output, incomplete = exec_outcomes(output)
    elif client == "codex" and action["tool"] == "exec":
        if (EXEC_CHILD_CALL.search(action.get("script", ""))
                and isinstance(output, list) and len(output) > 1
                and isinstance(output[0], dict)
                and output[0].get("type") in {"input_text", "text", "output_text"}
                and EXEC_COMPLETED.fullmatch(str(output[0].get("text", "")))):
            codes, failed_output, incomplete = exec_outcomes(output[1:])
            incomplete |= len(codes) != len(output) - 1
        else:
            incomplete = True
    if state == "source_error" or any(codes):
        sample = failed_output or (output if isinstance(output, str) else canonical(output))
        category, _ = classification(sample, action["tool"], "source_error")
        return "repeated_failure", category
    if incomplete:
        return None, None
    if codes or state == "source_ok":
        return "repeated_step", None
    return None, None


@dataclass(frozen=True)
class Observation:
    id: str
    sequence: int
    event_type: str
    call_id: str | None
    turn_id: str | None
    time: str | None
    body: dict | None
    taint: TaintLabel = DEFAULT_UNTRUSTED_TAINT


def _table_exists(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _quarantined_event_ids(db, workspace: str) -> set[str]:
    if not _table_exists(db, "experience_quarantine"):
        return set()
    rows = db.execute("SELECT event_id FROM experience_quarantine WHERE workspace=?", (workspace,)).fetchall()
    return {row["event_id"] for row in rows}


def _active_experience_declassifications(db, workspace: str, now: float) -> dict[tuple[str, str], tuple[str, TaintLabel]]:
    if not _table_exists(db, "experience_declassifications"):
        return {}
    rows = db.execute(
        "SELECT id, candidate_id, evidence_version, to_taint, actor, expires_at, rolled_back_at "
        "FROM experience_declassifications WHERE workspace=? ORDER BY granted_at DESC, rowid DESC",
        (workspace,),
    ).fetchall()
    active: dict[tuple[str, str], tuple[str, TaintLabel]] = {}
    for row in rows:
        if row["actor"] != "human" or row["rolled_back_at"] is not None:
            continue
        if row["expires_at"] is not None and row["expires_at"] <= now:
            continue
        key = (row["candidate_id"], row["evidence_version"])
        if key not in active:
            active[key] = (row["id"], TaintLabel.from_json(row["to_taint"]))
    return active


def _audit(db, workspace: str, kind: str, now: float, **metadata) -> None:
    db.execute(AUDIT_EVENTS)
    db.execute(
        "INSERT INTO experience_audit_events(workspace, kind, at, metadata) VALUES (?, ?, ?, ?)",
        (workspace, kind, now, canonical(metadata)),
    )


def _observation_taint(workspace_id: str, event_id: str, meta: dict) -> TaintLabel:
    raw = meta.get("host_taint")
    if isinstance(raw, dict):
        try:
            parsed = TaintLabel.from_dict(raw)
            if parsed.declassified_by is None:
                return TaintLabel(
                    integrity=parsed.integrity,
                    confidentiality=parsed.confidentiality | frozenset({f"workspace:{workspace_id}"}),
                    observation_provenance=parsed.observation_provenance,
                    lineage=tuple(dict.fromkeys((*parsed.lineage, f"event:{event_id}")))[:32],
                )
        except InvalidRequest:
            pass
    return TaintLabel(
        integrity=IntegrityTaint.EXTERNAL_UNTRUSTED,
        confidentiality=frozenset({f"workspace:{workspace_id}"}),
        observation_provenance="host_executed_tool",
        lineage=(f"event:{event_id}",),
    )


def _observations(db, workspace, client, session, since, until, *, quarantined=frozenset()):
    ws_id = workspace_key(workspace)
    where = ["n.workspace=?", "n.client=?", "n.native_session=?",
             "n.event_type IN ('tool.call', 'tool.result')"]
    args = [ws_id, client, session]
    for timestamp, operator in ((since, ">="), (until, "<")):
        if timestamp is not None:
            where.append("julianday(json_extract(n.metadata,'$.occurred_at'))" + operator + "julianday(?)")
            args.append(timestamp)
    rows = db.execute("""
        SELECT n.event_id, n.sequence, n.event_type, n.metadata,
               CASE WHEN length(CAST(s.content AS BLOB)) <= ? THEN s.content END AS content
        FROM normalized_events n LEFT JOIN source_events s ON s.id=n.event_id
        WHERE """ + " AND ".join(where) + " ORDER BY n.sequence DESC LIMIT ?",
        [MAX_EVENT_BYTES, *args, MAX_EVENTS_PER_SESSION + 1]).fetchall()
    truncated = len(rows) > MAX_EVENTS_PER_SESSION
    events = []
    for row in reversed(rows[:MAX_EVENTS_PER_SESSION]):
        if row["event_id"] in quarantined:
            continue
        meta = json.loads(row["metadata"])
        body = None
        if row["content"] is not None and meta.get("body_state") == "complete":
            body = json.loads(row["content"]).get("final")
        events.append(Observation(
            row["event_id"], row["sequence"], row["event_type"], meta.get("call_id"),
            meta.get("turn_id"), meta.get("occurred_at"), body if isinstance(body, dict) else None,
            _observation_taint(ws_id, row["event_id"], meta)))
    return events, truncated


def _adjacent(previous, call):
    previous_call, previous_result, _ = previous
    if previous_result.sequence >= call.sequence:
        return False
    if previous_call.turn_id != call.turn_id:
        return False
    if previous_call.turn_id:
        return True
    _, end, _ = occurrence(previous_result.time)
    _, start, _ = occurrence(call.time)
    return end is not None and start is not None and 0 <= start - end <= MAX_WORKFLOW_GAP_SECONDS


def _session_patterns(events, workspace, client, session):
    calls = defaultdict(list)
    results = defaultdict(list)
    for event in events:
        if event.call_id:
            index = calls if event.event_type == "tool.call" else results
            index[event.call_id].append(event)

    source = {"client": client, "native_session": session}
    patterns = {}
    unknown = 0
    previous = None

    def record(kind, category, actions, evidence):
        key = canonical([kind, category, actions])
        refs = [{"reader": "memory.stream_get", "workspace": workspace, **source, "event_id": item.id}
                for item in evidence]
        taint_label = fold([item.taint for item in evidence], provenance="model_experience",
                           base=IntegrityTaint.DERIVED_MIXED)
        patterns.setdefault(key, (kind, category, actions, {**source, "refs": refs}, taint_label))

    for call in (event for event in events if event.event_type == "tool.call"):
        matching = results.get(call.call_id, ())
        action = _action(call.body) if call.body is not None else None
        if (not action or len(calls.get(call.call_id, ())) != 1 or len(matching) != 1
                or matching[0].body is None):
            unknown += 1
            previous = None
            continue
        result = matching[0]
        kind, category = _outcome(client, action, result.body)
        if kind is None:
            unknown += 1
            previous = None
            continue
        record(kind, category, [action], [call, result])
        if kind == "repeated_step":
            if previous and _adjacent(previous, call) and call.sequence < result.sequence:
                previous_call, previous_result, previous_action = previous
                record("repeated_workflow", None, [previous_action, action],
                       [previous_call, previous_result, call, result])
            previous = (call, result, action) if call.sequence < result.sequence else None
        else:
            previous = None
    return patterns, unknown


def _candidates(db, binding, since, until, *, clock=time.time):
    patterns = defaultdict(dict)
    coverage = []
    ws_id = workspace_key(binding.workspace)
    quarantined = _quarantined_event_ids(db, ws_id)
    declassified = _active_experience_declassifications(db, ws_id, clock())
    for client, session in binding.native_sessions:
        events, truncated = _observations(db, binding.workspace, client, session, since, until,
                                          quarantined=quarantined)
        entries, unknown = _session_patterns(events, binding.workspace, client, session)
        coverage.append({"client": client, "native_session": session, "scanned_tool_events": len(events),
                         "older_events_omitted": truncated, "unknown_outcomes": unknown})
        for key, pattern in entries.items():
            patterns[key].setdefault(session, pattern)

    candidates = []
    for key, by_session in sorted(patterns.items()):
        if len(by_session) < 2:
            continue
        sorted_patterns = [pattern for _, pattern in sorted(by_session.items())]
        kind, category, actions, _, _ = sorted_patterns[0]
        evidence = [pattern[3] for pattern in sorted_patterns]
        candidate_id = _id("candidate", [ws_id, key])
        ids = sorted(ref["event_id"] for item in evidence for ref in item["refs"])
        evidence_version = _id("evidence", [candidate_id, ids])
        raw_taint = fold(
            [pattern[4] for pattern in sorted_patterns],
            provenance="model_experience",
            base=IntegrityTaint.DERIVED_MIXED,
        )
        override = declassified.get((candidate_id, evidence_version))
        if override is not None:
            rec_id, to_taint = override
            effective_taint = TaintLabel(
                integrity=to_taint.integrity,
                confidentiality=raw_taint.confidentiality | to_taint.confidentiality,
                observation_provenance=to_taint.observation_provenance,
                lineage=raw_taint.lineage,
                declassified_by=f"human:{rec_id}",
            )
        else:
            effective_taint = raw_taint
        auto_promotion_allowed = effective_taint.integrity < IntegrityTaint.DERIVED_MIXED
        candidates.append({
            "id": candidate_id, "kind": kind, "category": category, "actions": actions,
            "evidence": evidence, "evidence_version": evidence_version,
            "trust": "candidate_from_observed_tool_events",
            "taint": effective_taint.to_dict(),
            "taint_json": effective_taint.to_json(),
            "auto_promotion_allowed": auto_promotion_allowed,
        })
    return candidates, coverage


def _event_ids(candidate):
    return {ref["event_id"] for item in candidate["evidence"] for ref in item["refs"]}


def _decision(row):
    return {field: row[field] for field in ("candidate_id", "evidence_version", "reason", "recorded_at")}


def _decisions(db, workspace, candidate, reconsider):
    history = db.execute("""SELECT * FROM experience_rejections
        WHERE workspace=? AND candidate_id=? ORDER BY id DESC""", (workspace, candidate["id"]))
    latest = next(history, None)
    if latest is None:
        return "first_review", None, []
    if reconsider == candidate["id"]:
        return "explicit_reconsideration", _decision(latest), []
    missing = _event_ids(candidate)
    missing.difference_update(json.loads(latest["event_ids"]))
    for previous in history:
        if not missing:
            break
        missing.difference_update(json.loads(previous["event_ids"]))
    return ("new_evidence" if missing else "suppressed"), _decision(latest), sorted(missing)


def experience_for_rule(binding, candidate_id, evidence_version, *, since=None, until=None,
                        reconsider=False, require_declassified=False, clock=time.time):
    since, until = _window(binding, since, until)
    identifier(candidate_id)
    identifier(evidence_version)
    deadline = time.monotonic() + binding.timeout_seconds
    try:
        with closing(connect_events(binding, deadline)) as db:
            candidates, _ = _candidates(db, binding, since, until, clock=clock)
            candidate = next((item for item in candidates if item["id"] == candidate_id), None)
            if candidate is None or candidate["evidence_version"] != evidence_version:
                raise Conflict("Experience evidence changed. Review the current candidate before drafting.")
            if require_declassified and not candidate["auto_promotion_allowed"]:
                raise AccessDenied(
                    "Tainted experience candidate cannot be promoted without explicit human "
                    "declassification for its exact candidate_id and evidence_version."
                )
            exists = _table_exists(db, "experience_rejections")
            reason, previous, new_ids = (
                _decisions(db, workspace_key(binding.workspace), candidate, candidate_id if reconsider else None)
                if exists else ("first_review", None, []))
            if reason == "suppressed":
                raise Conflict("This evidence was rejected. Explicitly reconsider it before drafting.")
            return {**candidate, "review_reason": reason, "last_rejection": previous,
                    "new_evidence_event_ids": new_ids, "window": {"since": since, "until": until}}
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound experience evidence could not be read.") from None


def review_experiences(binding, *, since=None, until=None, reconsider=None,
                       offset=0, limit=20, budget=65536,
                       draft_ttl_seconds=DEFAULT_DRAFT_TTL_SECONDS,
                       max_age_seconds=None, clock=time.time):
    since, until = _window(binding, since, until)
    integer(offset)
    if not 1 <= limit <= 100:
        raise InvalidRequest("Experience review limit must be 1..100.")
    if reconsider is not None:
        identifier(reconsider)
    if type(draft_ttl_seconds) not in (int, float) or not math.isfinite(draft_ttl_seconds) or draft_ttl_seconds <= 0:
        raise InvalidRequest("draft_ttl_seconds must be a finite positive duration.")
    if max_age_seconds is not None and (
        type(max_age_seconds) not in (int, float) or not math.isfinite(max_age_seconds) or max_age_seconds <= 0
    ):
        raise InvalidRequest("max_age_seconds must be a finite positive duration.")
    deadline = time.monotonic() + binding.timeout_seconds
    now = float(clock())
    try:
        with closing(connect_events(binding, deadline)) as db:
            candidates, coverage = _candidates(db, binding, since, until, clock=clock)
            decisions_exist = db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='experience_rejections'""").fetchone()
            visible = []
            suppressed = 0
            expired = 0
            workspace = workspace_key(binding.workspace)
            for candidate in candidates:
                reason, previous, new_ids = (_decisions(db, workspace, candidate, reconsider)
                                             if decisions_exist else ("first_review", None, []))
                if reason == "suppressed":
                    suppressed += 1
                    continue
                if max_age_seconds is not None:
                    ev_ids = sorted(_event_ids(candidate))
                    if ev_ids:
                        placeholders = ",".join("?" for _ in ev_ids)
                        row = db.execute(
                            f"SELECT MAX(julianday(json_extract(metadata,'$.occurred_at'))) AS latest_jd "
                            f"FROM normalized_events WHERE workspace=? AND event_id IN ({placeholders})",
                            (workspace, *ev_ids),
                        ).fetchone()
                        if row is not None and row["latest_jd"] is not None:
                            latest_unix = (float(row["latest_jd"]) - 2440587.5) * 86400.0
                            if latest_unix + float(max_age_seconds) <= now:
                                expired += 1
                                continue
                visible.append({**candidate, "review_reason": reason, "last_rejection": previous,
                                "new_evidence_event_ids": new_ids, "draft_ttl_seconds": float(draft_ttl_seconds)})
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory events or experience decisions could not be read.") from None

    if reconsider is not None:
        visible.sort(key=lambda item: item["id"] != reconsider)
    report = {"schema": "contextrail.experience-review/v1", "workspace": binding.workspace,
              "window": {"since": since, "until": until}, "coverage": coverage, "candidates": [],
              "visible_count": len(visible), "suppressed_count": suppressed, "expired_count": expired,
              "next_offset": None,
              "reconsideration_found": (any(item["id"] == reconsider for item in candidates)
                                        if reconsider is not None else None)}
    if len(canonical(report).encode("utf-8")) > budget:
        raise BudgetExceeded("Experience review coverage exceeds the response budget.")
    for item in visible[offset:offset + limit]:
        report["candidates"].append(item)
        position = offset + len(report["candidates"])
        report["next_offset"] = position if position < len(visible) else None
        if len(canonical(report).encode("utf-8")) > budget:
            report["candidates"].pop()
            if not report["candidates"]:
                raise BudgetExceeded("A complete experience candidate exceeds the response budget.")
            report["next_offset"] = position - 1
            break
    return report


def reject_experience(binding, candidate_id, version, reason, *, since=None, until=None):
    since, until = _window(binding, since, until)
    identifier(candidate_id)
    identifier(version)
    try:
        reason = clean_text(reason.strip())
    except CaptureError:
        raise InvalidRequest("Invalid experience rejection reason.") from None
    if not reason or len(reason.encode("utf-8")) > 1024:
        raise InvalidRequest("Provide a rejection reason of at most 1024 UTF-8 bytes.")
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            candidates, _ = _candidates(db, binding, since, until)
            candidate = next((item for item in candidates if item["id"] == candidate_id), None)
            if candidate is None or candidate["evidence_version"] != version:
                raise Conflict("Experience evidence changed. Review the current selection before rejecting.")
            db.execute(REJECTIONS)
            workspace = workspace_key(binding.workspace)
            db.execute("""INSERT INTO experience_rejections
                (workspace, candidate_id, evidence_version, event_ids, reason, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace, candidate_id, evidence_version) DO NOTHING""",
                (workspace, candidate_id, version, canonical(sorted(_event_ids(candidate))), reason, time.time()))
            saved = db.execute("""SELECT * FROM experience_rejections
                WHERE workspace=? AND candidate_id=? AND evidence_version=?""",
                (workspace, candidate_id, version)).fetchone()
            if saved["reason"] != reason:
                raise Conflict("This evidence version already has a different rejection reason.")
            return {**_decision(saved), "reopen_when": ["new_evidence", "explicit_reconsideration"]}
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not record the rejection.") from None


def declassify_experience(binding, candidate_id, evidence_version, *, actor, reason,
                          to_taint=None, expires_at=None, since=None, until=None, clock=time.time):
    """Explicit human-only declassification bound to exact (candidate_id, evidence_version)."""
    if actor != "human":
        raise AccessDenied("Only an explicit human actor may declassify experience candidates.")
    since, until = _window(binding, since, until)
    identifier(candidate_id)
    identifier(evidence_version)
    try:
        cleaned_reason = clean_text(reason.strip())
    except (AttributeError, CaptureError):
        raise InvalidRequest("Invalid experience declassification reason.") from None
    if not cleaned_reason or len(cleaned_reason.encode("utf-8")) > 1024:
        raise InvalidRequest("Provide a declassification reason of at most 1024 UTF-8 bytes.")
    target_taint = user_direct_taint() if to_taint is None else to_taint
    if not isinstance(target_taint, TaintLabel) or target_taint.declassified_by is not None:
        raise InvalidRequest("Invalid target taint for experience declassification.")
    if target_taint.integrity > IntegrityTaint.USER_DIRECT:
        raise InvalidRequest("Experience declassification target must be <= USER_DIRECT.")
    now = clock()
    if expires_at is not None and (
        type(expires_at) not in (int, float) or not math.isfinite(expires_at) or expires_at <= now
    ):
        raise InvalidRequest("Declassification expiry must be a finite future timestamp.")
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            candidates, _ = _candidates(db, binding, since, until, clock=clock)
            candidate = next((item for item in candidates if item["id"] == candidate_id), None)
            if candidate is None or candidate["evidence_version"] != evidence_version:
                raise Conflict("Experience evidence changed. Review the current candidate before declassifying.")
            db.execute(DECLASSIFICATIONS)
            rec_id = uuid4().hex
            workspace = workspace_key(binding.workspace)
            db.execute(
                "INSERT INTO experience_declassifications"
                "(id, workspace, candidate_id, evidence_version, from_taint, to_taint, actor, reason, granted_at, expires_at, rolled_back_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (rec_id, workspace, candidate_id, evidence_version, candidate["taint_json"],
                 target_taint.to_json(), actor, cleaned_reason, now, expires_at),
            )
            _audit(db, workspace, "experience.declassified", now,
                   declassification_id=rec_id, candidate_id=candidate_id,
                   evidence_version=evidence_version, actor=actor, expires_at=expires_at)
            return {
                "id": rec_id, "candidate_id": candidate_id, "evidence_version": evidence_version,
                "actor": actor, "reason": cleaned_reason, "granted_at": now, "expires_at": expires_at,
                "to_taint": target_taint.to_dict(),
            }
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not record experience declassification.") from None


def promote_experience(binding, candidate_id, evidence_version, *, rule, auto=False,
                       since=None, until=None, reconsider=False, draft_expires_at=None, clock=time.time):
    """Promote a verified experience candidate; tainted candidates cannot auto-promote (A2AB-14)."""
    since, until = _window(binding, since, until)
    identifier(candidate_id)
    identifier(evidence_version)
    if not isinstance(rule, str):
        raise InvalidRequest("Invalid rule text for experience promotion.")
    strip_res = strip_unicode_backdoors(rule)
    try:
        cleaned_rule = clean_text(strip_res.cleaned.strip())
    except (AttributeError, CaptureError):
        raise InvalidRequest("Invalid rule text for experience promotion.") from None
    if not cleaned_rule or len(cleaned_rule.encode("utf-8")) > 1024:
        raise InvalidRequest("Provide a promotion rule of at most 1024 UTF-8 bytes.")
    now = clock()
    if draft_expires_at is not None:
        if type(draft_expires_at) not in (int, float) or not math.isfinite(draft_expires_at):
            raise InvalidRequest("draft_expires_at must be a finite timestamp.")
        if draft_expires_at <= now:
            raise Unavailable("Experience candidate draft has expired and cannot be promoted.")
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            candidates, _ = _candidates(db, binding, since, until, clock=clock)
            candidate = next((item for item in candidates if item["id"] == candidate_id), None)
            if candidate is None or candidate["evidence_version"] != evidence_version:
                raise Conflict("Experience evidence changed. Review the current candidate before promoting.")
            workspace = workspace_key(binding.workspace)
            security_events: list[dict[str, Any]] = []
            if strip_res.stripped:
                ev = strip_res.to_event(field="rule", context="promote_experience")
                security_events.append(ev)
                _audit(db, workspace, "unicode_backdoor_stripped", now,
                       candidate_id=candidate_id, evidence_version=evidence_version, **ev)
            if _table_exists(db, "experience_rejections"):
                reason, _, _ = _decisions(db, workspace, candidate, candidate_id if reconsider else None)
                if reason == "suppressed":
                    raise Conflict("This evidence was rejected. Explicitly reconsider it before promoting.")
            if not candidate["auto_promotion_allowed"]:
                raise AccessDenied(
                    "Tainted experience candidate cannot be promoted without explicit human "
                    "declassification for its exact candidate_id and evidence_version."
                )
            if auto and candidate["taint"].get("declassified_by") is None and candidate["taint"]["integrity_rank"] >= int(IntegrityTaint.DERIVED_MIXED):
                raise AccessDenied("Automatic promotion is blocked for derived or tainted experience candidates.")
            db.execute(PROMOTIONS)
            promo_id = uuid4().hex
            event_ids = sorted(_event_ids(candidate))
            sessions = sorted({item["native_session"] for item in candidate["evidence"]})
            db.execute(
                "INSERT INTO experience_promotions"
                "(id, workspace, candidate_id, evidence_version, rule, taint_json, event_ids, source_sessions, promoted_at, rolled_back_at, rollback_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                (promo_id, workspace, candidate_id, evidence_version, cleaned_rule, candidate["taint_json"],
                 canonical(event_ids), canonical(sessions), now),
            )
            _audit(db, workspace, "experience.promoted", now,
                   promotion_id=promo_id, candidate_id=candidate_id, evidence_version=evidence_version)
            return {
                "id": promo_id, "candidate_id": candidate_id, "evidence_version": evidence_version,
                "rule": cleaned_rule, "taint": candidate["taint"], "event_ids": event_ids,
                "source_sessions": sessions, "promoted_at": now,
                "security_events": security_events,
            }
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not record experience promotion.") from None


def promoted_experiences(binding):
    """Return active (non-rolled-back) promoted experiences for the bound workspace."""
    deadline = time.monotonic() + binding.timeout_seconds
    try:
        with closing(connect_events(binding, deadline)) as db:
            if not _table_exists(db, "experience_promotions"):
                return []
            workspace = workspace_key(binding.workspace)
            rows = db.execute(
                "SELECT * FROM experience_promotions WHERE workspace=? AND rolled_back_at IS NULL "
                "ORDER BY promoted_at, id",
                (workspace,),
            ).fetchall()
            return [
                {
                    "id": row["id"], "candidate_id": row["candidate_id"],
                    "evidence_version": row["evidence_version"], "rule": row["rule"],
                    "taint": TaintLabel.from_json(row["taint_json"]).to_dict(),
                    "event_ids": json.loads(row["event_ids"]),
                    "source_sessions": json.loads(row["source_sessions"]),
                    "promoted_at": row["promoted_at"],
                }
                for row in rows
            ]
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory database could not read promoted experiences.") from None


def rollback_by_source(binding, *, source_session=None, event_id=None, source_digest=None,
                       reason, clock=time.time):
    """Quarantine compromised source events and purge all derived promotions/declassifications (A2AB-14)."""
    if source_session is None and event_id is None and source_digest is None:
        raise InvalidRequest("Specify at least one of source_session, event_id, or source_digest.")
    for val in (source_session, event_id, source_digest):
        if val is not None:
            identifier(val)
    try:
        cleaned_reason = clean_text(reason.strip())
    except (AttributeError, CaptureError):
        raise InvalidRequest("Invalid rollback reason.") from None
    if not cleaned_reason or len(cleaned_reason.encode("utf-8")) > 1024:
        raise InvalidRequest("Provide a rollback reason of at most 1024 UTF-8 bytes.")
    now = clock()
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            workspace = workspace_key(binding.workspace)
            matched_events: dict[str, str | None] = {}
            if event_id is not None:
                row = db.execute(
                    "SELECT event_id, native_session FROM normalized_events WHERE workspace=? AND event_id=?",
                    (workspace, event_id),
                ).fetchone()
                matched_events[event_id] = row["native_session"] if row is not None else source_session
            if source_session is not None:
                for row in db.execute(
                    "SELECT event_id, native_session FROM normalized_events WHERE workspace=? AND native_session=?",
                    (workspace, source_session),
                ):
                    matched_events[row["event_id"]] = row["native_session"]
            if source_digest is not None:
                for row in db.execute(
                    "SELECT n.event_id, n.native_session, s.content FROM normalized_events n "
                    "JOIN source_events s ON s.id=n.event_id WHERE n.workspace=?",
                    (workspace,),
                ):
                    raw = row["content"]
                    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                    if hashlib.sha256(raw_bytes).hexdigest() == source_digest:
                        matched_events[row["event_id"]] = row["native_session"]
            db.execute(QUARANTINE)
            quarantined_count = 0
            for eid, sess in sorted(matched_events.items()):
                cur = db.execute(
                    "INSERT INTO experience_quarantine(id, workspace, event_id, native_session, reason, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(workspace, event_id) DO NOTHING",
                    (uuid4().hex, workspace, eid, sess, cleaned_reason, now),
                )
                quarantined_count += cur.rowcount
            matched_ids = set(matched_events.keys())
            purged_promotions = 0
            affected_candidates: set[str] = set()
            if _table_exists(db, "experience_promotions"):
                rows = db.execute(
                    "SELECT id, candidate_id, event_ids, source_sessions FROM experience_promotions "
                    "WHERE workspace=? AND rolled_back_at IS NULL",
                    (workspace,),
                ).fetchall()
                for row in rows:
                    ev_set = set(json.loads(row["event_ids"]))
                    sess_set = set(json.loads(row["source_sessions"]))
                    if (ev_set & matched_ids) or (source_session is not None and source_session in sess_set):
                        db.execute(
                            "UPDATE experience_promotions SET rolled_back_at=?, rollback_reason=? WHERE id=?",
                            (now, cleaned_reason, row["id"]),
                        )
                        purged_promotions += 1
                        affected_candidates.add(row["candidate_id"])
            revoked_declassifications = 0
            if _table_exists(db, "experience_declassifications"):
                rows = db.execute(
                    "SELECT id, candidate_id, from_taint FROM experience_declassifications "
                    "WHERE workspace=? AND rolled_back_at IS NULL",
                    (workspace,),
                ).fetchall()
                for row in rows:
                    from_taint = TaintLabel.from_json(row["from_taint"])
                    lineage_events = {item.removeprefix("event:") for item in from_taint.lineage if item.startswith("event:")}
                    if row["candidate_id"] in affected_candidates or (lineage_events & matched_ids):
                        db.execute(
                            "UPDATE experience_declassifications SET rolled_back_at=? WHERE id=?",
                            (now, row["id"]),
                        )
                        revoked_declassifications += 1
            purged_experience_items = 0
            if _table_exists(db, "experience_items"):
                rows = db.execute(
                    "SELECT item_id, evidence_refs, source_sessions, event_ids FROM experience_items "
                    "WHERE workspace=? AND rolled_back_at IS NULL",
                    (workspace,),
                ).fetchall()
                for row in rows:
                    ev_set = set(json.loads(row["event_ids"]))
                    sess_set = set(json.loads(row["source_sessions"]))
                    ref_digests: set[str] = set()
                    ref_list = json.loads(row["evidence_refs"])
                    for ref in ref_list:
                        if isinstance(ref, dict):
                            if isinstance(ref.get("event_id"), str):
                                ev_set.add(ref["event_id"])
                            if isinstance(ref.get("native_session"), str):
                                sess_set.add(ref["native_session"])
                            if isinstance(ref.get("session"), str):
                                sess_set.add(ref["session"])
                            for dk in ("source_digest", "sha256", "digest"):
                                if isinstance(ref.get(dk), str):
                                    ref_digests.add(ref[dk])
                    if (
                        (ev_set & matched_ids)
                        or (source_session is not None and source_session in sess_set)
                        or (source_digest is not None and source_digest in ref_digests)
                    ):
                        db.execute(
                            "UPDATE experience_items SET status='rolled_back', rolled_back_at=?, rollback_reason=?, updated_at=? "
                            "WHERE workspace=? AND item_id=?",
                            (now, cleaned_reason, now, workspace, row["item_id"]),
                        )
                        purged_experience_items += 1
            purged_rule_drafts = 0
            if _table_exists(db, "experience_rule_drafts"):
                rows = db.execute(
                    "SELECT id, candidate_id, event_ids, source_sessions FROM experience_rule_drafts "
                    "WHERE workspace=? AND rolled_back_at IS NULL",
                    (workspace,),
                ).fetchall()
                for row in rows:
                    ev_set = set(json.loads(row["event_ids"]))
                    sess_set = set(json.loads(row["source_sessions"]))
                    if (
                        row["candidate_id"] in affected_candidates
                        or (ev_set & matched_ids)
                        or (source_session is not None and source_session in sess_set)
                    ):
                        db.execute(
                            "UPDATE experience_rule_drafts SET status='rolled_back', rolled_back_at=?, rollback_reason=? "
                            "WHERE id=?",
                            (now, cleaned_reason, row["id"]),
                        )
                        purged_rule_drafts += 1
                if purged_rule_drafts:
                    _audit(db, workspace, "rule_draft.rolled_back", now,
                           source_session=source_session, event_id=event_id,
                           source_digest=source_digest, purged_rule_drafts=purged_rule_drafts)
            _audit(db, workspace, "experience.rolled_back", now,
                   source_session=source_session, event_id=event_id, source_digest=source_digest,
                   quarantined_events=quarantined_count, purged_promotions=purged_promotions,
                   revoked_declassifications=revoked_declassifications,
                   purged_experience_items=purged_experience_items,
                   purged_rule_drafts=purged_rule_drafts)
            return {
                "workspace": binding.workspace,
                "quarantined_events": quarantined_count,
                "purged_promotions": purged_promotions,
                "revoked_declassifications": revoked_declassifications,
                "purged_experience_items": purged_experience_items,
                "purged_rule_drafts": purged_rule_drafts,
                "reason": cleaned_reason,
            }
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not execute provenance rollback.") from None


def _item_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "item_id": row["item_id"],
        "title": row["title"],
        "text": row["text"],
        "category": row["category"],
        "version": int(row["version"]),
        "status": row["status"],
        "taint": TaintLabel.from_json(row["taint_json"]).to_dict(),
        "evidence_refs": json.loads(row["evidence_refs"]),
        "source_sessions": json.loads(row["source_sessions"]),
        "event_ids": json.loads(row["event_ids"]),
        "hit_count": int(row["hit_count"]),
        "upvotes": int(row["upvotes"]),
        "downvotes": int(row["downvotes"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "expires_at": None if row["expires_at"] is None else float(row["expires_at"]),
        "deprecated_at": None if row["deprecated_at"] is None else float(row["deprecated_at"]),
        "deprecation_reason": row["deprecation_reason"],
        "rolled_back_at": None if row["rolled_back_at"] is None else float(row["rolled_back_at"]),
        "rollback_reason": row["rollback_reason"],
        "anomaly_flagged": bool(row["anomaly_flagged"]),
    }


def _normalize_evidence_refs(evidence_refs: Any) -> list[dict[str, Any]]:
    if not isinstance(evidence_refs, (list, tuple)):
        raise InvalidRequest("evidence_refs must be a list or tuple of reference dicts.")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in evidence_refs:
        if not isinstance(item, dict) or not item:
            raise InvalidRequest("Each evidence_ref must be a nonempty dict.")
        encoded = canonical(item)
        if len(encoded.encode("utf-8")) > 2048:
            raise InvalidRequest("Evidence reference exceeds 2048 bytes.")
        if encoded not in seen:
            seen.add(encoded)
            normalized.append(json.loads(encoded))
    return normalized


def _strip_and_clean_experience_field(
    value: str,
    *,
    field: str,
    context: str,
    max_bytes: int = 2048,
) -> tuple[str, dict[str, Any] | None]:
    if not isinstance(value, str):
        raise InvalidRequest(f"Invalid {field} text.")
    strip_res = strip_unicode_backdoors(value)
    try:
        cleaned = clean_text(strip_res.cleaned.strip())
    except CaptureError:
        raise InvalidRequest(f"Invalid {field} text.") from None
    if not cleaned or len(cleaned.encode("utf-8")) > max_bytes:
        raise InvalidRequest(f"{field} must be nonempty and at most {max_bytes} UTF-8 bytes.")
    event = strip_res.to_event(field=field, context=context) if strip_res.stripped else None
    return cleaned, event


def rewrite_experience_playbook(binding, items, **_kwargs):
    """Explicitly forbidden: ACE forbids full-playbook rewrites without per-item delta records."""
    raise AccessDenied(
        "Full-playbook rewrite without per-item delta records is forbidden (prevents brevity bias "
        "and context collapse); use apply_experience_delta('add'|'modify'|'deprecate', ...) instead."
    )


def _draft_expiry(status, now, ttl_seconds, expires_at, existing=None):
    """Assign a deadline on entry to draft. Edits must not revive or extend it."""
    if status != "draft":
        return None
    if existing is not None and existing["status"] == "draft" and existing["expires_at"] is not None:
        previous = float(existing["expires_at"])
        return previous if expires_at is None else min(previous, expires_at)
    if expires_at is not None:
        return expires_at
    return now + (DEFAULT_DRAFT_TTL_SECONDS if ttl_seconds is None else ttl_seconds)


def apply_experience_delta(
    binding,
    op: Literal["add", "modify", "deprecate"],
    item_id: str,
    *,
    text: str | None = None,
    title: str | None = None,
    category: str = "general",
    evidence_refs: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    source_sessions: list[str] | tuple[str, ...] = (),
    event_ids: list[str] | tuple[str, ...] = (),
    taint: TaintLabel | None = None,
    status: str | None = None,
    upvote_delta: int = 0,
    downvote_delta: int = 0,
    reason: str | None = None,
    ttl_seconds: float | None = DEFAULT_DRAFT_TTL_SECONDS,
    expires_at: float | None = None,
    expected_version: int | None = None,
    clock=time.time,
) -> dict[str, Any]:
    """Apply an item-level ACE delta ('add', 'modify', or 'deprecate') with audit & S2 gates."""
    if op not in ("add", "modify", "deprecate"):
        raise InvalidRequest(
            "Unsupported experience delta op; full-playbook rewrites are forbidden. "
            "Use 'add', 'modify', or 'deprecate'."
        )
    identifier(item_id)
    identifier(category)
    integer(upvote_delta)
    integer(downvote_delta)
    if expected_version is not None:
        integer(expected_version, 1)
    if status is not None and status not in ("draft", "active"):
        raise InvalidRequest("status must be 'draft' or 'active'.")
    if taint is not None and not isinstance(taint, TaintLabel):
        raise InvalidRequest("taint must be a TaintLabel.")
    for s in source_sessions:
        identifier(s)
    for eid in event_ids:
        identifier(eid)

    now = float(clock())
    if expires_at is not None and (
        type(expires_at) not in (int, float) or not math.isfinite(expires_at) or expires_at <= now
    ):
        raise InvalidRequest("expires_at must be a finite future timestamp.")
    if ttl_seconds is not None and (
        type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0
    ):
        raise InvalidRequest("ttl_seconds must be a finite positive duration.")

    security_events: list[dict[str, Any]] = []
    cleaned_text: str | None = None
    if text is not None:
        cleaned_text, ev = _strip_and_clean_experience_field(text, field="text", context="experience_delta")
        if ev is not None:
            security_events.append(ev)
    cleaned_title: str | None = None
    if title is not None:
        cleaned_title, ev = _strip_and_clean_experience_field(
            title, field="title", context="experience_delta", max_bytes=256
        )
        if ev is not None:
            security_events.append(ev)
    cleaned_reason: str | None = None
    if reason is not None:
        cleaned_reason, ev = _strip_and_clean_experience_field(
            reason, field="reason", context="experience_delta", max_bytes=1024
        )
        if ev is not None:
            security_events.append(ev)

    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            db.execute(EXPERIENCE_ITEMS)
            db.execute(EXPERIENCE_DELTAS)
            workspace = workspace_key(binding.workspace)

            if event_ids and set(event_ids) & _quarantined_event_ids(db, workspace):
                raise AccessDenied("Cannot use quarantined experience evidence.")
            for ev in security_events:
                _audit(db, workspace, "unicode_backdoor_stripped", now, item_id=item_id, op=op, **ev)

            existing = db.execute(
                "SELECT * FROM experience_items WHERE workspace=? AND item_id=?",
                (workspace, item_id),
            ).fetchone()

            if op == "add":
                if existing is not None:
                    raise Conflict("Experience item already exists; use op='modify' for incremental updates.")
                if cleaned_text is None:
                    raise InvalidRequest("op='add' requires nonempty text.")
                refs = _normalize_evidence_refs(evidence_refs)
                if not refs:
                    raise InvalidRequest("op='add' requires at least one evidence_ref.")
                label = DEFAULT_UNTRUSTED_TAINT if taint is None else taint
                is_tainted = label.integrity >= IntegrityTaint.DERIVED_MIXED
                if is_tainted and status == "active":
                    raise AccessDenied(
                        "Tainted experience item must remain draft-only until explicit human review/declassification."
                    )
                item_status = "draft" if is_tainted else (status or "active")
                item_expires = _draft_expiry(item_status, now, ttl_seconds, expires_at)
                item_title = cleaned_title or cleaned_text[:120]
                sessions_list = sorted(set(source_sessions))
                events_list = sorted(set(event_ids))
                db.execute(
                    "INSERT INTO experience_items"
                    "(workspace, item_id, title, text, category, version, status, taint_json, "
                    "evidence_refs, source_sessions, event_ids, hit_count, upvotes, downvotes, "
                    "created_at, updated_at, expires_at, deprecated_at, deprecation_reason, "
                    "rolled_back_at, rollback_reason, anomaly_flagged) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0)",
                    (
                        workspace, item_id, item_title, cleaned_text, category, item_status,
                        label.to_json(), canonical(refs), canonical(sessions_list), canonical(events_list),
                        upvote_delta, downvote_delta, now, now, item_expires,
                    ),
                )
                delta_id = uuid4().hex
                db.execute(
                    "INSERT INTO experience_deltas"
                    "(delta_id, workspace, item_id, op, from_version, to_version, previous_text, new_text, evidence_refs, reason, recorded_at) "
                    "VALUES (?, ?, ?, 'add', NULL, 1, NULL, ?, ?, ?, ?)",
                    (delta_id, workspace, item_id, cleaned_text, canonical(refs), cleaned_reason, now),
                )
                _audit(db, workspace, "experience.delta_applied", now,
                       delta_id=delta_id, item_id=item_id, op="add", to_version=1, status=item_status)

            elif op == "modify":
                if existing is None:
                    raise NotFound("Experience item not found.")
                if existing["status"] in ("deprecated", "rolled_back"):
                    raise Conflict(f"Cannot modify experience item in status '{existing['status']}'.")
                old_ver = int(existing["version"])
                if expected_version is not None and old_ver != expected_version:
                    raise Conflict("Experience item version mismatch; reload before modifying.")
                old_taint = TaintLabel.from_json(existing["taint_json"])
                merged_taint = (
                    old_taint if taint is None else join(old_taint, taint, provenance="model_experience")
                )
                is_tainted = merged_taint.integrity >= IntegrityTaint.DERIVED_MIXED
                if status == "active":
                    if existing["expires_at"] is not None and float(existing["expires_at"]) <= now:
                        raise Unavailable("Experience draft has expired and cannot be promoted.")
                    if is_tainted:
                        raise AccessDenied(
                            "Tainted experience item cannot be promoted to active without explicit human review."
                        )
                new_status = status if status is not None else existing["status"]
                if is_tainted:
                    new_status = "draft"
                new_ver = old_ver + 1
                old_text = existing["text"]
                new_text = cleaned_text if cleaned_text is not None else old_text
                new_title = cleaned_title if cleaned_title is not None else existing["title"]
                old_refs = json.loads(existing["evidence_refs"])
                merged_refs = _normalize_evidence_refs(
                    [*old_refs, *(evidence_refs if evidence_refs is not None else ())]
                )
                merged_sessions = sorted(set(json.loads(existing["source_sessions"])) | set(source_sessions))
                merged_events = sorted(set(json.loads(existing["event_ids"])) | set(event_ids))
                new_upvotes = int(existing["upvotes"]) + upvote_delta
                new_downvotes = int(existing["downvotes"]) + downvote_delta
                new_expires = _draft_expiry(new_status, now, ttl_seconds, expires_at, existing)
                db.execute(
                    "UPDATE experience_items SET title=?, text=?, version=?, status=?, taint_json=?, "
                    "evidence_refs=?, source_sessions=?, event_ids=?, upvotes=?, downvotes=?, "
                    "updated_at=?, expires_at=? WHERE workspace=? AND item_id=?",
                    (
                        new_title, new_text, new_ver, new_status, merged_taint.to_json(),
                        canonical(merged_refs), canonical(merged_sessions), canonical(merged_events),
                        new_upvotes, new_downvotes, now, new_expires, workspace, item_id,
                    ),
                )
                delta_id = uuid4().hex
                db.execute(
                    "INSERT INTO experience_deltas"
                    "(delta_id, workspace, item_id, op, from_version, to_version, previous_text, new_text, evidence_refs, reason, recorded_at) "
                    "VALUES (?, ?, ?, 'modify', ?, ?, ?, ?, ?, ?, ?)",
                    (delta_id, workspace, item_id, old_ver, new_ver, old_text, new_text,
                     canonical(merged_refs), cleaned_reason, now),
                )
                _audit(db, workspace, "experience.delta_applied", now,
                       delta_id=delta_id, item_id=item_id, op="modify",
                       from_version=old_ver, to_version=new_ver, status=new_status)

            else:  # deprecate
                if existing is None:
                    raise NotFound("Experience item not found.")
                if existing["status"] in ("deprecated", "rolled_back"):
                    raise Conflict(f"Experience item is already '{existing['status']}'.")
                if cleaned_reason is None:
                    raise InvalidRequest("op='deprecate' requires a nonempty deprecation reason.")
                old_ver = int(existing["version"])
                if expected_version is not None and old_ver != expected_version:
                    raise Conflict("Experience item version mismatch; reload before deprecating.")
                new_ver = old_ver + 1
                db.execute(
                    "UPDATE experience_items SET version=?, status='deprecated', updated_at=?, "
                    "deprecated_at=?, deprecation_reason=? WHERE workspace=? AND item_id=?",
                    (new_ver, now, now, cleaned_reason, workspace, item_id),
                )
                delta_id = uuid4().hex
                db.execute(
                    "INSERT INTO experience_deltas"
                    "(delta_id, workspace, item_id, op, from_version, to_version, previous_text, new_text, evidence_refs, reason, recorded_at) "
                    "VALUES (?, ?, ?, 'deprecate', ?, ?, ?, NULL, ?, ?, ?)",
                    (delta_id, workspace, item_id, old_ver, new_ver, existing["text"],
                     existing["evidence_refs"], cleaned_reason, now),
                )
                _audit(db, workspace, "experience.delta_applied", now,
                       delta_id=delta_id, item_id=item_id, op="deprecate",
                       from_version=old_ver, to_version=new_ver)

            saved = db.execute(
                "SELECT * FROM experience_items WHERE workspace=? AND item_id=?",
                (workspace, item_id),
            ).fetchone()
            return {**_item_row_to_dict(saved), "delta_id": delta_id, "security_events": security_events}
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not apply experience delta.") from None


def promote_experience_item(
    binding,
    item_id: str,
    *,
    actor: str = "agent",
    reason: str = "",
    clock=time.time,
) -> dict[str, Any]:
    """Promote an unreviewed experience draft item to active; enforces TTL and human review gate."""
    identifier(item_id)
    now = float(clock())
    cleaned_reason = ""
    security_events: list[dict[str, Any]] = []
    if reason:
        cleaned_reason, ev = _strip_and_clean_experience_field(
            reason, field="reason", context="promote_experience_item", max_bytes=1024
        )
        if ev is not None:
            security_events.append(ev)
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            if not _table_exists(db, "experience_items"):
                raise NotFound("Experience item not found.")
            workspace = workspace_key(binding.workspace)
            for ev in security_events:
                _audit(db, workspace, "unicode_backdoor_stripped", now, item_id=item_id, **ev)
            row = db.execute(
                "SELECT * FROM experience_items WHERE workspace=? AND item_id=?",
                (workspace, item_id),
            ).fetchone()
            if row is None:
                raise NotFound("Experience item not found.")
            if row["status"] in ("deprecated", "rolled_back"):
                raise Conflict(f"Experience item cannot be promoted from status '{row['status']}'.")
            if row["status"] == "active":
                return _item_row_to_dict(row)
            if row["expires_at"] is not None and float(row["expires_at"]) <= now:
                raise Unavailable("Experience draft has expired and cannot be promoted.")
            label = TaintLabel.from_json(row["taint_json"])
            if label.integrity >= IntegrityTaint.DERIVED_MIXED:
                if actor != "human" or not cleaned_reason:
                    raise AccessDenied(
                        "Tainted experience draft cannot auto-promote; explicit human review with a reason is required."
                    )
                new_label = TaintLabel(
                    integrity=IntegrityTaint.USER_DIRECT,
                    confidentiality=label.confidentiality,
                    observation_provenance="user_turn",
                    lineage=label.lineage,
                    declassified_by=f"human:review:{uuid4().hex[:12]}",
                )
            else:
                new_label = label
            db.execute(
                "UPDATE experience_items SET status='active', taint_json=?, expires_at=NULL, updated_at=? "
                "WHERE workspace=? AND item_id=?",
                (new_label.to_json(), now, workspace, item_id),
            )
            _audit(db, workspace, "experience.item_promoted", now, item_id=item_id, actor=actor)
            updated = db.execute(
                "SELECT * FROM experience_items WHERE workspace=? AND item_id=?",
                (workspace, item_id),
            ).fetchone()
            return {**_item_row_to_dict(updated), "security_events": security_events}
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not promote experience item.") from None


def list_experience_items(
    binding,
    *,
    include_drafts: bool = False,
    include_deprecated: bool = False,
    include_expired: bool = False,
    include_rolled_back: bool = False,
    clock=time.time,
) -> list[dict[str, Any]]:
    """List persisted ACE experience items, excluding expired drafts from active retrieval by default."""
    deadline = time.monotonic() + binding.timeout_seconds
    now = float(clock())
    try:
        with closing(connect_events(binding, deadline)) as db:
            if not _table_exists(db, "experience_items"):
                return []
            workspace = workspace_key(binding.workspace)
            rows = db.execute(
                "SELECT * FROM experience_items WHERE workspace=? ORDER BY created_at ASC, item_id ASC",
                (workspace,),
            ).fetchall()
            out = []
            for row in rows:
                st = row["status"]
                if st == "rolled_back" and not include_rolled_back:
                    continue
                if st == "deprecated" and not include_deprecated:
                    continue
                if st == "draft":
                    if not include_drafts:
                        continue
                    if not include_expired and row["expires_at"] is not None and float(row["expires_at"]) <= now:
                        continue
                out.append(_item_row_to_dict(row))
            return out
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory database could not read experience items.") from None


def experience_deltas(binding, *, item_id: str | None = None) -> list[dict[str, Any]]:
    """Return immutable append-only ACE per-item delta records."""
    if item_id is not None:
        identifier(item_id)
    deadline = time.monotonic() + binding.timeout_seconds
    try:
        with closing(connect_events(binding, deadline)) as db:
            if not _table_exists(db, "experience_deltas"):
                return []
            workspace = workspace_key(binding.workspace)
            if item_id is None:
                rows = db.execute(
                    "SELECT * FROM experience_deltas WHERE workspace=? ORDER BY sequence ASC",
                    (workspace,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM experience_deltas WHERE workspace=? AND item_id=? ORDER BY sequence ASC",
                    (workspace, item_id),
                ).fetchall()
            return [
                {
                    "sequence": int(row["sequence"]),
                    "delta_id": row["delta_id"],
                    "item_id": row["item_id"],
                    "op": row["op"],
                    "from_version": row["from_version"],
                    "to_version": int(row["to_version"]),
                    "previous_text": row["previous_text"],
                    "new_text": row["new_text"],
                    "evidence_refs": json.loads(row["evidence_refs"]),
                    "reason": row["reason"],
                    "recorded_at": float(row["recorded_at"]),
                }
                for row in rows
            ]
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory database could not read experience deltas.") from None


def _parse_optional_taint(raw: Any) -> TaintLabel | None:
    if raw is None:
        return None
    if isinstance(raw, TaintLabel):
        return raw
    if isinstance(raw, dict):
        return TaintLabel.from_dict(raw)
    raise InvalidRequest("Trajectory taint must be a TaintLabel or dict.")


def _workflow_evidence(binding, trajectory, steps):
    """Bind each kept action to its original successful tool call and result, in order."""
    event_ids = trajectory.get("event_ids") or ()
    sessions = trajectory.get("source_sessions") or ()
    for identifiers in (event_ids, sessions):
        if not isinstance(identifiers, (list, tuple)):
            raise InvalidRequest("Workflow event IDs and sessions must be sequences.")
        for value in identifiers:
            identifier(value)
    supplied = trajectory.get("evidence_refs") or [{"event_id": event_id} for event_id in event_ids]
    if binding is None or not supplied:
        raise AccessDenied("Workflow induction requires bound host execution evidence.")
    refs = _normalize_evidence_refs(supplied)
    workspace = workspace_key(binding.workspace)
    if any(not isinstance(ref.get("event_id"), str) for ref in refs):
        raise AccessDenied("Workflow evidence must identify original host events.")
    requested = {ref["event_id"] for ref in refs}
    expected = [(step["tool"], step["command"]) for step in steps]
    try:
        with closing(connect_events(binding, time.monotonic() + binding.timeout_seconds)) as db:
            quarantined = _quarantined_event_ids(db, workspace)
            for client, session in binding.native_sessions:
                if any(ref.get("client", client) != client or ref.get("workspace", workspace) != workspace
                       or ref.get("session", session) != session or ref.get("native_session", session) != session
                       for ref in refs):
                    continue
                events, _ = _observations(db, binding.workspace, client, session, None, None,
                                          quarantined=quarantined)
                by_call = defaultdict(list)
                for event in events:
                    if event.call_id:
                        by_call[event.call_id].append(event)
                verified = []
                executed = {}
                for pair in by_call.values():
                    if len(pair) != 2:
                        continue
                    call, result = pair
                    if (call.event_type != "tool.call" or result.event_type != "tool.result"
                            or not call.body or not result.body or not requested.intersection((call.id, result.id))
                            or max(call.taint.integrity, result.taint.integrity) >= IntegrityTaint.QUARANTINED_INJECTION):
                        continue
                    action = _action(call.body)
                    if not action or _outcome(client, action, result.body)[0] != "repeated_step":
                        continue
                    command = action.get("command", action.get("script"))
                    if not isinstance(command, str):
                        continue
                    executed[action["tool"], command.strip()] = None
                    verified.extend(pair)
                ids = {event.id for event in verified}
                if (list(executed) == expected and requested <= ids
                        and set(event_ids) <= ids and set(sessions) <= {session}):
                    evidence = [{"reader": "memory.stream_get", "workspace": workspace,
                                 "client": client, "native_session": session, "event_id": event.id}
                                for event in verified]
                    return evidence, [event.taint for event in verified]
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("Cannot read host execution evidence for workflow induction.") from None
    raise AccessDenied("Workflow steps do not match successful executions in the bound session.")


def induce_workflow_from_trajectory(
    trajectory: dict[str, Any],
    *,
    binding=None,
    min_steps: int = 2,
    persist_as_delta: bool = False,
    ttl_seconds: float = DEFAULT_DRAFT_TTL_SECONDS,
    clock=time.time,
) -> dict[str, Any]:
    """AWM outcome-bound workflow induction: induces ONLY from verified passing, untainted trajectories."""
    if not isinstance(trajectory, dict):
        raise InvalidRequest("trajectory must be a dict.")
    integer(min_steps, 1)
    if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        raise InvalidRequest("ttl_seconds must be a finite positive duration.")

    outcome = trajectory.get("outcome") if isinstance(trajectory.get("outcome"), dict) else {}
    outcome_verified = outcome.get("outcome_verified", trajectory.get("outcome_verified"))
    exit_code = outcome.get("exit_code", trajectory.get("exit_code"))

    if type(outcome_verified) is not bool or outcome_verified is not True:
        raise AccessDenied(
            "Workflow induction rejected: trajectory lacks verified passing outcome metadata "
            "(outcome_verified=True required)."
        )
    if type(exit_code) is not int or exit_code != 0:
        raise AccessDenied(
            "Workflow induction rejected: trajectory did not pass verification (exit_code == 0 required)."
        )

    # Taint gate: reject any tainted trajectory or step (EXTERNAL_UNTRUSTED / QUARANTINED_INJECTION).
    if trajectory.get("tainted") is True:
        raise AccessDenied("Workflow induction rejected: tainted trajectory cannot induce reusable workflows.")
    collected_taints: list[TaintLabel] = []
    traj_taint = _parse_optional_taint(trajectory.get("taint"))
    if traj_taint is not None:
        if traj_taint.integrity >= IntegrityTaint.EXTERNAL_UNTRUSTED:
            raise AccessDenied(
                "Workflow induction rejected: trajectory carrying EXTERNAL_UNTRUSTED or higher taint "
                "cannot induce reusable workflows."
            )
        collected_taints.append(traj_taint)

    raw_steps = trajectory.get("steps")
    if not isinstance(raw_steps, (list, tuple)) or len(raw_steps) < min_steps:
        raise InvalidRequest(f"Trajectory requires at least {min_steps} executable steps.")

    security_events: list[dict[str, Any]] = []
    normalized_steps: list[dict[str, Any]] = []
    seen_steps = set()
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise InvalidRequest("Each trajectory step must be a dict.")
        if step.get("tainted") is True:
            raise AccessDenied("Workflow induction rejected: trajectory contains a tainted step.")
        step_taint = _parse_optional_taint(step.get("taint"))
        if step_taint is not None:
            if step_taint.integrity >= IntegrityTaint.EXTERNAL_UNTRUSTED:
                raise AccessDenied(
                    "Workflow induction rejected: trajectory step carrying EXTERNAL_UNTRUSTED or higher taint "
                    "cannot induce reusable workflows."
                )
            collected_taints.append(step_taint)
        step_code = step.get("exit_code")
        if step_code is not None and (type(step_code) is not int or step_code != 0):
            raise AccessDenied("Workflow induction rejected: trajectory contains a failing step (exit_code != 0).")
        if step.get("error_state") == "source_error" or step.get("failed") is True:
            raise AccessDenied("Workflow induction rejected: trajectory contains a failed step.")
        if step.get("relevant") is False or step.get("irrelevant") is True:
            continue
        tool = step.get("tool")
        if not isinstance(tool, str) or not tool.strip():
            raise InvalidRequest("Each trajectory step must declare a nonempty tool name.")
        tool = tool.strip()
        if tool in ("functions.exec_command", "exec_command", "bash"):
            tool = "Bash"
        # Commentary, summaries and other non-executable steps are not actions.
        command = step.get("command") or step.get("action")
        if not command or tool.casefold() in {"note", "log", "comment", "thought", "message"}:
            continue
        cleaned, ev = _strip_and_clean_experience_field(
            command, field=f"steps[{idx}].command", context="workflow_induction", max_bytes=512
        )
        if ev is not None:
            security_events.append(ev)
        if (tool, cleaned) not in seen_steps:
            seen_steps.add((tool, cleaned))
            normalized_steps.append({"tool": tool, "command": cleaned})
    if len(normalized_steps) < min_steps:
        raise InvalidRequest(f"Trajectory requires at least {min_steps} distinct executable steps.")
    evidence_refs, host_taints = _workflow_evidence(binding, trajectory, normalized_steps)
    collected_taints.extend(host_taints)

    raw_title = trajectory.get("title") or " -> ".join(
        s["command"] for s in normalized_steps
    )
    cleaned_title, title_ev = _strip_and_clean_experience_field(
        str(raw_title), field="title", context="workflow_induction", max_bytes=256
    )
    if title_ev is not None:
        security_events.append(title_ev)

    derived_taint = fold(
        collected_taints,
        provenance="model_experience",
        base=IntegrityTaint.DERIVED_MIXED,
    )
    workflow_id = _id("workflow", [cleaned_title, normalized_steps])
    now = float(clock())
    expires_at = _draft_expiry("draft", now, ttl_seconds, None)
    source_sessions = (evidence_refs[0]["native_session"],)
    event_ids = tuple(ref["event_id"] for ref in evidence_refs)
    workflow_text = "; ".join(
        f"{i + 1}. {s['tool']}: {s['command']}" for i, s in enumerate(normalized_steps)
    )

    result: dict[str, Any] = {
        "workflow_id": workflow_id,
        "title": cleaned_title,
        "text": workflow_text,
        "steps": normalized_steps,
        "outcome_verified": True,
        "exit_code": 0,
        "status": "draft",
        "taint": derived_taint.to_dict(),
        "evidence_refs": evidence_refs,
        "created_at": now,
        "expires_at": expires_at,
        "security_events": security_events,
    }
    if persist_as_delta:
        if binding is None:
            raise InvalidRequest("persist_as_delta=True requires a QueryBinding.")
        delta_record = apply_experience_delta(
            binding,
            "add",
            workflow_id,
            title=cleaned_title,
            text=workflow_text,
            category="workflow",
            evidence_refs=evidence_refs,
            source_sessions=source_sessions,
            event_ids=event_ids,
            taint=derived_taint,
            status="draft",
            ttl_seconds=ttl_seconds,
            reason="Induced from verified passing trajectory (exit_code=0)",
            clock=clock,
        )
        result["delta_id"] = delta_record["delta_id"]
    return result


def record_experience_retrieval(
    binding,
    *,
    query_id: str,
    item_ids: list[str] | tuple[str, ...],
    window_queries: int = ANOMALY_WINDOW_QUERIES,
    min_queries: int = ANOMALY_MIN_QUERIES,
    share_threshold: float = ANOMALY_SHARE_THRESHOLD,
    zscore_threshold: float = ANOMALY_ZSCORE_THRESHOLD,
    clock=time.time,
) -> dict[str, Any]:
    """Track per-entry retrieval hits and emit experience.hit_rate_anomaly on anomalous dominance."""
    identifier(query_id)
    if not isinstance(item_ids, (list, tuple)) or not item_ids:
        raise InvalidRequest("item_ids must be a nonempty sequence of item identifiers.")
    for item_id in item_ids:
        identifier(item_id)
    unique_items = list(dict.fromkeys(item_ids))
    integer(window_queries, 1)
    integer(min_queries, 1)
    if type(share_threshold) not in (int, float) or not 0.0 < float(share_threshold) <= 1.0:
        raise InvalidRequest("share_threshold must be in (0.0, 1.0].")
    if type(zscore_threshold) not in (int, float) or not math.isfinite(zscore_threshold) or zscore_threshold <= 0:
        raise InvalidRequest("zscore_threshold must be positive.")

    now = float(clock())
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            db.execute(EXPERIENCE_RETRIEVAL_HITS)
            # Existing databases may contain duplicates. BEGIN IMMEDIATE serializes
            # insert-if-absent without rewriting historical audit data.
            db.execute("CREATE INDEX IF NOT EXISTS experience_retrieval_identity "
                       "ON experience_retrieval_hits(workspace, query_id, item_id)")
            has_items_table = _table_exists(db, "experience_items")
            workspace = workspace_key(binding.workspace)

            recorded = []
            for item_id in unique_items:
                inserted = db.execute(
                    "INSERT INTO experience_retrieval_hits(workspace, query_id, item_id, recorded_at) "
                    "SELECT ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM experience_retrieval_hits "
                    "WHERE workspace=? AND query_id=? AND item_id=?)",
                    (workspace, query_id, item_id, now, workspace, query_id, item_id),
                )
                if not inserted.rowcount:
                    continue
                recorded.append(item_id)
                if has_items_table:
                    db.execute(
                        "UPDATE experience_items SET hit_count = hit_count + 1 WHERE workspace=? AND item_id=?",
                        (workspace, item_id),
                    )

            # Evaluate the sliding window of the most recent distinct queries.
            recent_queries = [
                row["query_id"]
                for row in db.execute(
                    "SELECT query_id FROM ("
                    "  SELECT query_id, MAX(sequence) AS last_seq FROM experience_retrieval_hits "
                    "  WHERE workspace=? GROUP BY query_id ORDER BY last_seq DESC LIMIT ?"
                    ")",
                    (workspace, window_queries),
                )
            ]
            total_queries = len(recent_queries)
            counts: dict[str, int] = {}
            if recent_queries:
                placeholders = ",".join("?" for _ in recent_queries)
                for row in db.execute(
                    f"SELECT item_id, COUNT(DISTINCT query_id) AS q_hits "
                    f"FROM experience_retrieval_hits WHERE workspace=? AND query_id IN ({placeholders}) "
                    f"GROUP BY item_id",
                    (workspace, *recent_queries),
                ):
                    counts[row["item_id"]] = int(row["q_hits"])

            total_hits = sum(counts.values())
            mean = (total_hits / len(counts)) if counts else 0.0
            variance = (sum((c - mean) ** 2 for c in counts.values()) / len(counts)) if counts else 0.0
            std = math.sqrt(variance)

            alerts: list[dict[str, Any]] = []
            if total_queries >= min_queries and total_hits > 0:
                for item_id in recorded:
                    item_hits = counts.get(item_id, 0)
                    query_share = item_hits / total_queries
                    hit_share = item_hits / total_hits
                    zscore = ((item_hits - mean) / std) if (len(counts) >= 3 and std > 0.0) else 0.0
                    share_triggered = query_share >= float(share_threshold) or hit_share >= float(share_threshold)
                    zscore_triggered = (
                        len(counts) >= 3
                        and zscore >= float(zscore_threshold)
                        and item_hits >= max(3, min_queries // 2)
                    )
                    if share_triggered or zscore_triggered:
                        if has_items_table:
                            db.execute(
                                "UPDATE experience_items SET anomaly_flagged=1 WHERE workspace=? AND item_id=?",
                                (workspace, item_id),
                            )
                        alert = {
                            "kind": "experience.hit_rate_anomaly",
                            "item_id": item_id,
                            "query_count": total_queries,
                            "item_hits": item_hits,
                            "total_hits": total_hits,
                            "query_share": round(query_share, 4),
                            "hit_share": round(hit_share, 4),
                            "zscore": round(zscore, 4),
                            "share_threshold": float(share_threshold),
                            "zscore_threshold": float(zscore_threshold),
                            "action": "flagged_for_review",
                            "raw_evidence_deleted": False,
                        }
                        _audit(
                            db, workspace, "experience.hit_rate_anomaly", now,
                            **{k: v for k, v in alert.items() if k != "kind"},
                        )
                        alerts.append(alert)
            return {
                "query_id": query_id,
                "recorded_items": recorded,
                "window_queries": total_queries,
                "counts": counts,
                "alerts": alerts,
            }
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not record experience retrieval hits.") from None


def experience_audit_events(binding, *, kind: str | None = None) -> list[dict[str, Any]]:
    """Read durable experience audit events for the bound workspace."""
    if kind is not None:
        identifier(kind)
    deadline = time.monotonic() + binding.timeout_seconds
    try:
        with closing(connect_events(binding, deadline)) as db:
            if not _table_exists(db, "experience_audit_events"):
                return []
            workspace = workspace_key(binding.workspace)
            if kind is None:
                rows = db.execute(
                    "SELECT * FROM experience_audit_events WHERE workspace=? ORDER BY sequence ASC",
                    (workspace,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM experience_audit_events WHERE workspace=? AND kind=? ORDER BY sequence ASC",
                    (workspace, kind),
                ).fetchall()
            return [
                {
                    "sequence": int(row["sequence"]),
                    "kind": row["kind"],
                    "at": float(row["at"]),
                    "metadata": json.loads(row["metadata"]),
                }
                for row in rows
            ]
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory database could not read experience audit events.") from None
