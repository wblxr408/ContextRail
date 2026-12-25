"""Prepare a small, source-bound project rule patch for explicit review."""

from contextlib import closing
from difflib import unified_diff
from hashlib import sha256
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .directory_sync import _read_file
from .errors import AccessDenied, BudgetExceeded, Conflict, InvalidRequest, NotFound, Unavailable
from .experience import (
    DEFAULT_DRAFT_TTL_SECONDS,
    EXPERIENCE_RULE_DRAFTS,
    _active_experience_declassifications,
    _audit,
    _event_ids,
    _quarantined_event_ids,
    _table_exists,
    experience_for_rule,
)
from .models import canonical, identifier
from .query_sources import SourceFailure, connect_events
from .retrieval import _terms
from .sanitization import CaptureError, clean_text, detect_unicode_backdoors, strip_unicode_backdoors
from .source_events import workspace_key
from .taint import IntegrityTaint, TaintLabel


POLICY_FILES = {"AGENTS.md", "CLAUDE.md", "SKILL.md"}
MAX_POLICY_BYTES = 65536
HEADING = "## Reviewed project practices"
NEGATIVE = re.compile(r"\b(?:never|forbid(?:den)?|must not|do not|don't|only)\b|禁止|不得|不要|仅限|只能", re.I)
FENCE = re.compile(r"^\s{0,3}(\x60{3,}|~{3,})")


def _target(workspace, supplied):
    path = PurePosixPath(supplied)
    if (path.is_absolute() or "\\" in supplied or ":" in supplied or ".." in path.parts
            or not path.parts or path.name not in POLICY_FILES or len(supplied) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in supplied)):
        raise InvalidRequest("Target an existing project AGENTS.md, CLAUDE.md or SKILL.md by relative path.")
    return workspace.joinpath(*path.parts)


def _policies(workspace, target):
    paths = [target]
    for parent in (target.parent, *target.parent.parents):
        if not parent.is_relative_to(workspace):
            break
        paths.extend(parent / name for name in ("AGENTS.md", "CLAUDE.md"))
    if len(set(paths)) > 24:
        raise InvalidRequest("Rule draft target exceeds the bounded project instruction depth.")
    for path in dict.fromkeys(paths):
        try:
            data, _ = _read_file(path, workspace, MAX_POLICY_BYTES)
            text = data.decode("utf-8")
        except FileNotFoundError:
            if path == target:
                raise InvalidRequest("Create or select the intended project rule file before drafting.") from None
            continue
        except (OSError, UnicodeError, InvalidRequest):
            raise InvalidRequest("A relevant project rule file could not be read safely.") from None
        yield path.relative_to(workspace).as_posix(), text


def _policy_lines(text):
    fence = None
    comment = False
    for number, line in enumerate(text.splitlines(), 1):
        marker = FENCE.match(line)
        if fence is not None:
            if marker and marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = None
            continue
        if comment or "<!--" in line:
            comment = "-->" not in line
            continue
        if marker:
            fence = marker[1]
            continue
        yield number, line
    if fence is not None or comment:
        raise InvalidRequest("Close the unfinished Markdown block before drafting a rule.")


def _comparable(text):
    return text.lstrip().removeprefix("\ufeff").lstrip("-* ").strip().casefold()


def _conflicts(policies, target, rule):
    terms = set(_terms(rule))
    negative = bool(NEGATIVE.search(rule))
    matches = []
    for path, body in policies:
        for number, line in _policy_lines(body):
            comparable = _comparable(line)
            if not comparable or comparable.startswith("#"):
                continue
            if comparable == _comparable(rule):
                kind = "duplicate"
            else:
                existing = set(_terms(line))
                shared = len(terms & existing)
                if shared < 2 or shared / max(1, min(len(terms), len(existing))) < 0.5:
                    continue
                kind = "possible_conflict" if negative != bool(NEGATIVE.search(line)) else "related"
            matches.append({"path": path, "line": number, "kind": kind, "text": clean_text(line, 400)})
    priority = {"possible_conflict": 0, "duplicate": 1, "related": 2}
    matches.sort(key=lambda item: (priority[item["kind"]], item["path"] != target, item["path"], item["line"]))
    return matches


def _append_rule(text, rule):
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    heading = next((number for number, line in _policy_lines(text) if line.strip() == HEADING), None)
    bullet = f"- {rule}{newline}"
    if heading is not None:
        if not lines[heading - 1].endswith(("\n", "\r")):
            lines[heading - 1] += newline
        while heading < len(lines) and not lines[heading].strip():
            heading += 1
        lines.insert(heading, bullet)
        return "".join(lines)
    separator = "" if not text else newline if text.endswith(("\n", "\r")) else newline * 2
    return text + separator + HEADING + newline + newline + bullet


def _patch(relative, before, after):
    if before == after:
        return ""
    lines = []
    for line in unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                             fromfile="a/" + relative + "\t", tofile="b/" + relative + "\t", n=3):
        lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines)


def rule_draft(binding, candidate_id, evidence_version, target, rule, *, since=None, until=None,
               reconsider=False, budget=65536, ttl_seconds=DEFAULT_DRAFT_TTL_SECONDS, clock=time.time):
    if not isinstance(rule, str):
        raise InvalidRequest("Provide one short rule sentence without Markdown block markers.")
    if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
        raise InvalidRequest("Draft TTL must be a finite positive duration in seconds.")
    strip_result = strip_unicode_backdoors(rule)
    cleaned_rule = strip_result.cleaned
    if (not cleaned_rule.strip() or len(cleaned_rule.encode("utf-8")) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in cleaned_rule)
            or cleaned_rule.lstrip().startswith(("#", "-", "*", "\x60", "~~~", "<!--"))):
        raise InvalidRequest("Provide one short rule sentence without Markdown block markers.")
    cleaned_rule = cleaned_rule.strip()
    try:
        if clean_text(cleaned_rule) != cleaned_rule:
            raise InvalidRequest("Remove secrets and invisible control characters from the proposed rule.")
    except CaptureError:
        raise InvalidRequest("Invalid proposed rule text.") from None

    security_events: list[dict[str, Any]] = []
    if strip_result.stripped:
        security_events.append(strip_result.to_event(field="rule", context="rule_draft"))

    candidate = experience_for_rule(binding, candidate_id, evidence_version, since=since, until=until,
                                    reconsider=reconsider, clock=clock)
    workspace = Path(binding.workspace)
    path = _target(workspace, target)
    relative = path.relative_to(workspace).as_posix()
    policies = list(_policies(workspace, path))
    before = policies[0][1]
    conflicts = _conflicts(policies, relative, cleaned_rule)
    duplicates = any(item["kind"] == "duplicate" for item in conflicts)
    after = before if duplicates else _append_rule(before, cleaned_rule)
    diff, reverse = _patch(relative, before, after), _patch(relative, after, before)
    # Existing instructions may include secrets. A human can review a location
    # without exporting the surrounding unprocessed policy lines.
    try:
        if any(clean_text(line) != line for patch in (diff, reverse) for line in patch.splitlines()):
            raise Conflict("The patch context contains restricted text. Review the proposed rule locally.")
    except CaptureError:
        raise Conflict("The patch context could not be exported safely.") from None

    baseline_sha = sha256(before.encode("utf-8")).hexdigest()
    now = float(clock())
    expires_at = now + float(ttl_seconds)
    draft_id = uuid4().hex
    draft_status = "already_present" if duplicates else "review_required"
    auto_promotion_allowed = bool(candidate.get("auto_promotion_allowed", False))
    requires_human_review = not auto_promotion_allowed
    event_ids = sorted(_event_ids(candidate))
    source_sessions = sorted({item["native_session"] for item in candidate["evidence"]})

    # Persist draft record & security audit events atomically for TTL expiry and provenance rollback.
    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            db.execute(EXPERIENCE_RULE_DRAFTS)
            ws_id = workspace_key(binding.workspace)
            db.execute(
                "INSERT INTO experience_rule_drafts"
                "(id, workspace, candidate_id, evidence_version, target, rule, baseline, status, "
                "taint_json, auto_promotion_allowed, event_ids, source_sessions, created_at, expires_at, "
                "promoted_at, rolled_back_at, rollback_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                (
                    draft_id, ws_id, candidate_id, evidence_version, relative, cleaned_rule, baseline_sha,
                    draft_status, candidate["taint_json"], int(auto_promotion_allowed),
                    canonical(event_ids), canonical(source_sessions), now, expires_at,
                ),
            )
            for ev in security_events:
                _audit(db, ws_id, "unicode_backdoor_stripped", now,
                       draft_id=draft_id, candidate_id=candidate_id,
                       evidence_version=evidence_version, **ev)
            target_unicode = detect_unicode_backdoors(before)
            if target_unicode.stripped:
                _audit(db, ws_id, "rule_draft.target_unicode_detected", now,
                       draft_id=draft_id, target=relative,
                       **target_unicode.to_event(field="target_file", context="rule_draft"))
            _audit(db, ws_id, "rule_draft.created", now,
                   draft_id=draft_id, candidate_id=candidate_id,
                   evidence_version=evidence_version, target=relative,
                   expires_at=expires_at, auto_promotion_allowed=auto_promotion_allowed)
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not record the rule draft.") from None

    result = {
        "schema": "contextrail.experience-rule-draft/v1", "workspace": binding.workspace, "target": relative,
        "draft_id": draft_id, "status": draft_status, "rule": cleaned_rule,
        "baseline": baseline_sha, "source": candidate,
        "conflicts": conflicts[:12], "conflicts_omitted": max(0, len(conflicts) - 12),
        "conflict_basis": "local_instruction_line_overlap_for_human_review",
        "files_reviewed": [path for path, _ in policies], "diff": diff, "reverse_diff": reverse,
        "apply": "review_and_apply_diff_to_the_same_baseline",
        "undo": "apply_reverse_diff_if_the_adopted_lines_are_unchanged",
        "created_at": now, "expires_at": expires_at,
        "draft_only": True, "auto_promotion_allowed": auto_promotion_allowed,
        "requires_human_review": requires_human_review,
        "security_events": security_events,
        "unicode_backdoor_stripped": security_events[0] if security_events else None,
    }
    if len(canonical(result).encode("utf-8")) > budget:
        raise BudgetExceeded("Rule draft and source evidence exceed the response budget.")
    return result


def _draft_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "candidate_id": row["candidate_id"],
        "evidence_version": row["evidence_version"],
        "target": row["target"],
        "rule": row["rule"],
        "baseline": row["baseline"],
        "status": row["status"],
        "taint": TaintLabel.from_json(row["taint_json"]).to_dict(),
        "auto_promotion_allowed": bool(row["auto_promotion_allowed"]),
        "event_ids": json.loads(row["event_ids"]),
        "source_sessions": json.loads(row["source_sessions"]),
        "created_at": float(row["created_at"]),
        "expires_at": float(row["expires_at"]),
        "promoted_at": None if row["promoted_at"] is None else float(row["promoted_at"]),
        "rolled_back_at": None if row["rolled_back_at"] is None else float(row["rolled_back_at"]),
        "rollback_reason": row["rollback_reason"],
    }


def active_rule_drafts(binding, *, clock=time.time) -> list[dict[str, Any]]:
    """Return unreviewed, non-expired, non-rolled-back rule drafts for active retrieval."""
    deadline = time.monotonic() + binding.timeout_seconds
    now = float(clock())
    try:
        with closing(connect_events(binding, deadline)) as db:
            if not _table_exists(db, "experience_rule_drafts"):
                return []
            ws_id = workspace_key(binding.workspace)
            quarantined = _quarantined_event_ids(db, ws_id)
            rows = db.execute(
                "SELECT * FROM experience_rule_drafts "
                "WHERE workspace=? AND status IN ('review_required','already_present') "
                "AND rolled_back_at IS NULL AND expires_at > ? "
                "ORDER BY created_at ASC, id ASC",
                (ws_id, now),
            ).fetchall()
            out = []
            for row in rows:
                ev_ids = set(json.loads(row["event_ids"]))
                if ev_ids & quarantined:
                    continue
                out.append(_draft_row_to_dict(row))
            return out
    except (sqlite3.Error, SourceFailure):
        raise Unavailable("The bound memory database could not read active rule drafts.") from None


def promote_rule_draft(
    binding,
    draft_id: str,
    *,
    actor: str = "agent",
    auto: bool = False,
    reason: str = "",
    require_declassified: bool = False,
    clock=time.time,
) -> dict[str, Any]:
    """Promote an unreviewed rule draft; enforces TTL expiry, rollback/quarantine, and human-review gates."""
    identifier(draft_id)
    now = float(clock())
    cleaned_reason = ""
    security_events: list[dict[str, Any]] = []
    if reason:
        if not isinstance(reason, str):
            raise InvalidRequest("Invalid promotion reason.")
        strip_res = strip_unicode_backdoors(reason)
        if strip_res.stripped:
            security_events.append(strip_res.to_event(field="reason", context="promote_rule_draft"))
        try:
            cleaned_reason = clean_text(strip_res.cleaned.strip())
        except CaptureError:
            raise InvalidRequest("Invalid promotion reason.") from None
        if len(cleaned_reason.encode("utf-8")) > 1024:
            raise InvalidRequest("Promotion reason must be at most 1024 UTF-8 bytes.")

    try:
        uri = (binding.memory_home / "state.sqlite").as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db, db:
            db.row_factory = sqlite3.Row
            deadline = time.monotonic() + binding.timeout_seconds
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            db.execute("BEGIN IMMEDIATE")
            if not _table_exists(db, "experience_rule_drafts"):
                raise NotFound("Rule draft not found.")
            ws_id = workspace_key(binding.workspace)
            for ev in security_events:
                _audit(db, ws_id, "unicode_backdoor_stripped", now, draft_id=draft_id, **ev)
            row = db.execute(
                "SELECT * FROM experience_rule_drafts WHERE workspace=? AND id=?",
                (ws_id, draft_id),
            ).fetchone()
            if row is None:
                raise NotFound("Rule draft not found.")
            if row["status"] == "rolled_back" or row["rolled_back_at"] is not None:
                raise Conflict("Rule draft was rolled back due to compromised source provenance.")
            if row["status"] == "promoted":
                raise Conflict("Rule draft was already promoted.")
            quarantined = _quarantined_event_ids(db, ws_id)
            if set(json.loads(row["event_ids"])) & quarantined:
                raise Conflict("Rule draft source evidence has been quarantined.")
            if float(row["expires_at"]) <= now:
                raise Unavailable("Rule draft has expired and cannot be promoted.")

            base_taint = TaintLabel.from_json(row["taint_json"])
            declassified = _active_experience_declassifications(db, ws_id, now)
            override = declassified.get((row["candidate_id"], row["evidence_version"]))
            effective_integrity = override[1].integrity if override is not None else base_taint.integrity
            is_declassified = override is not None or base_taint.declassified_by is not None

            if auto and (effective_integrity >= IntegrityTaint.DERIVED_MIXED or not is_declassified):
                raise AccessDenied(
                    "Automatic promotion of rule drafts derived from untrusted or derived sources is forbidden."
                )
            if effective_integrity >= IntegrityTaint.EXTERNAL_UNTRUSTED:
                if require_declassified and not is_declassified:
                    raise AccessDenied(
                        "Tainted rule draft requires explicit human declassification before promotion."
                    )
                if actor != "human" or not cleaned_reason:
                    raise AccessDenied(
                        "Tainted rule draft stays draft-only until explicit human review with a reason."
                    )

            db.execute(
                "UPDATE experience_rule_drafts SET status='promoted', promoted_at=? WHERE id=?",
                (now, draft_id),
            )
            _audit(db, ws_id, "rule_draft.promoted", now,
                   draft_id=draft_id, candidate_id=row["candidate_id"],
                   evidence_version=row["evidence_version"], actor=actor,
                   declassified=is_declassified)
            updated = db.execute(
                "SELECT * FROM experience_rule_drafts WHERE workspace=? AND id=?",
                (ws_id, draft_id),
            ).fetchone()
            return {**_draft_row_to_dict(updated), "security_events": security_events}
    except sqlite3.Error:
        raise Unavailable("The bound memory database could not promote the rule draft.") from None
