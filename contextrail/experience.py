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
from uuid import NAMESPACE_URL, uuid4, uuid5

from .errors import AccessDenied, BudgetExceeded, Conflict, InvalidRequest, Unavailable
from .models import identifier, integer
from .query_sources import SourceFailure, connect_events
from .sanitization import CaptureError, clean_text
from .source_events import canonical, workspace_key
from .taint import DEFAULT_UNTRUSTED_TAINT, IntegrityTaint, TaintLabel, fold, user_direct_taint
from .timeline_index import classification, exec_outcomes, occurrence

MAX_EVENTS_PER_SESSION = 400
MAX_EVENT_BYTES = 65536
MAX_ACTION_BYTES = 512
MAX_WORKFLOW_GAP_SECONDS = 300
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
        auto_promotion_allowed = effective_taint.integrity < IntegrityTaint.EXTERNAL_UNTRUSTED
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
                       offset=0, limit=20, budget=65536):
    since, until = _window(binding, since, until)
    integer(offset)
    if not 1 <= limit <= 100:
        raise InvalidRequest("Experience review limit must be 1..100.")
    if reconsider is not None:
        identifier(reconsider)
    deadline = time.monotonic() + binding.timeout_seconds
    try:
        with closing(connect_events(binding, deadline)) as db:
            candidates, coverage = _candidates(db, binding, since, until)
            decisions_exist = db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='experience_rejections'""").fetchone()
            visible = []
            suppressed = 0
            workspace = workspace_key(binding.workspace)
            for candidate in candidates:
                reason, previous, new_ids = (_decisions(db, workspace, candidate, reconsider)
                                             if decisions_exist else ("first_review", None, []))
                if reason == "suppressed":
                    suppressed += 1
                    continue
                visible.append({**candidate, "review_reason": reason, "last_rejection": previous,
                                "new_evidence_event_ids": new_ids})
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory events or experience decisions could not be read.") from None

    if reconsider is not None:
        visible.sort(key=lambda item: item["id"] != reconsider)
    report = {"schema": "contextrail.experience-review/v1", "workspace": binding.workspace,
              "window": {"since": since, "until": until}, "coverage": coverage, "candidates": [],
              "visible_count": len(visible), "suppressed_count": suppressed, "next_offset": None,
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
                       since=None, until=None, reconsider=False, clock=time.time):
    """Promote a verified experience candidate; tainted candidates cannot auto-promote (A2AB-14)."""
    since, until = _window(binding, since, until)
    identifier(candidate_id)
    identifier(evidence_version)
    try:
        cleaned_rule = clean_text(rule.strip())
    except (AttributeError, CaptureError):
        raise InvalidRequest("Invalid rule text for experience promotion.") from None
    if not cleaned_rule or len(cleaned_rule.encode("utf-8")) > 1024:
        raise InvalidRequest("Provide a promotion rule of at most 1024 UTF-8 bytes.")
    now = clock()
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
            _audit(db, workspace, "experience.rolled_back", now,
                   source_session=source_session, event_id=event_id, source_digest=source_digest,
                   quarantined_events=quarantined_count, purged_promotions=purged_promotions,
                   revoked_declassifications=revoked_declassifications)
            return {
                "workspace": binding.workspace,
                "quarantined_events": quarantined_count,
                "purged_promotions": purged_promotions,
                "revoked_declassifications": revoked_declassifications,
                "reason": cleaned_reason,
            }
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not execute provenance rollback.") from None
