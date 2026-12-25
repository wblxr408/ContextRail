"""E8: Deterministic assembly sufficiency gate and CRAG-style auto-escalation.

Zero model calls. At packet or brief assembly time:
1. Verifies every pinned/required requirement (task `constraints` and any
   Bridge manifest required items) has at least one linked/cited evidence
   artifact loaded in the compiled working set.
2. Verifies every task `acceptance` item has a corresponding test file,
   verification artifact, or command-evidence reference loaded in the working set.
3. Ranks omitted/cold/L0 candidates that directly close missing gaps so callers
   with `auto_escalate=True` can promote them to L1/L2 within remaining budget
   and re-verify sufficiency. Never silently marks an incomplete packet sufficient.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re
from typing import Any, Literal, Mapping, Sequence

from .models import Packet, Ref, Scope, ref_sort_key
from .retrieval import han_term, lexical_tokens
from .store import Store


SufficiencyStatus = Literal["sufficient", "insufficient"]

_REQ_ID_RE = re.compile(r"\b(?:REQ|REQUIRED|A2AB|BUG|ISSUE|RFC|ADR|E|R)[-_]?\d{1,6}\b")
_PATH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}"
    r"|\b[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|go|rs|java|c|cpp|h|md|json|yaml|yml|toml|sql|sh|ps1|txt|log)\b"
)
_BACKTICK_RE = re.compile(r"`([^`\r\n]{2,120})`")
_TEST_SYMBOL_RE = re.compile(r"\b(?:test_[A-Za-z0-9_]+|Test[A-Z][A-Za-z0-9_]+)\b")

_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "must", "should",
        "keep", "only", "all", "are", "was", "were", "have", "has", "not", "without",
        "every", "each", "never", "always", "when", "where", "what", "which", "ensure",
        "preserve", "retain", "pass", "passes", "passing", "check", "checks", "verify",
        "verified", "verification", "test", "tests", "run", "running", "evidence",
        "artifact", "file", "files", "item", "items", "requirement", "requirements",
        "constraint", "constraints", "acceptance", "criteria", "exact", "complete",
        "保持", "保留", "必须", "通过", "测试", "验证", "验收", "所有", "全部", "检查", "确保",
    }
)

_VERIFICATION_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|specs?|__tests__|verify|verification|checks?|receipts?|audits?|results?)/"
    r"|(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+|(?:pytest|unittest|jest|vitest|cargo[-_]?test|verify|verification|receipt|audit|check)[^/]*)$"
    r"|\.(?:log|receipt\.json)$",
    re.IGNORECASE,
)
_VERIFICATION_TEXT_RE = re.compile(
    r"(?:"
    r"\bdef\s+test_[A-Za-z0-9_]+\b"
    r"|\bclass\s+Test[A-Za-z0-9_]+\b"
    r"|\b(?:pytest|unittest|cargo\s+test|go\s+test|jest|vitest|mocha|assert(?:Equal|True|False|In|Raises)?)\b"
    r"|\b\d+\s+passed\b"
    r"|\bRan\s+\d+\s+tests?\b"
    r'|"schema"\s*:\s*"contextrail\.tool-result\.v1"'
    r'|"exit_code"\s*:\s*\d+'
    r"|测试通过|验证通过|验收通过"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EvidenceRecord:
    """Normalized view of a loaded or candidate evidence item."""

    ref: Ref
    text: str
    tier: str = "L2"  # "directory" | "L0" | "L1" | "L2"
    required: bool = False
    media_type: str = ""
    source_bytes: int = 0


@dataclass(frozen=True)
class SufficiencyReport:
    """Deterministic packet/brief assembly sufficiency report (0 model calls)."""

    status: SufficiencyStatus
    missing_requirements: tuple[str, ...]
    missing_acceptance: tuple[str, ...]
    escalated_refs: tuple[Ref, ...]
    remaining_gaps: tuple[str, ...]
    budget_blocked_refs: tuple[Ref, ...] = ()
    model_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "missing_requirements": list(self.missing_requirements),
            "missing_acceptance": list(self.missing_acceptance),
            "escalated_refs": [asdict(r) for r in self.escalated_refs],
            "remaining_gaps": list(self.remaining_gaps),
            "budget_blocked_refs": [asdict(r) for r in self.budget_blocked_refs],
            "model_calls": self.model_calls,
        }


def _extract_cues(text: str) -> tuple[set[str], set[str], set[str], set[str]]:
    """Extract (ids, paths, symbols, distinctive_terms) from a requirement/acceptance string."""
    ids = {m.group(0).casefold() for m in _REQ_ID_RE.finditer(text)}
    paths = {m.group(0).replace("\\", "/").lstrip("./").casefold() for m in _PATH_RE.finditer(text)}
    symbols = {m.group(0).casefold() for m in _TEST_SYMBOL_RE.finditer(text)}
    for m in _BACKTICK_RE.finditer(text):
        token = m.group(1).strip().casefold()
        if "/" in token or "." in token:
            paths.add(token.replace("\\", "/").lstrip("./"))
        else:
            symbols.add(token)
    terms: set[str] = set()
    for _, _, tok in lexical_tokens(text):
        if tok in _STOPWORDS:
            continue
        if han_term(tok):
            if len(tok) >= 2:
                terms.add(tok)
                for i in range(len(tok) - 1):
                    bg = tok[i : i + 2]
                    if bg not in _STOPWORDS:
                        terms.add(bg)
        elif len(tok) >= 3:
            terms.add(tok)
    return ids, paths, symbols, terms


def _record_searchable(record: EvidenceRecord) -> tuple[str, str, set[str]]:
    norm_name = record.ref.name.replace("\\", "/").lstrip("./").casefold()
    low_text = record.text.casefold()
    tok_set: set[str] = set()
    for _, _, tok in lexical_tokens(norm_name + "\n" + record.text[:32_768]):
        tok_set.add(tok)
        if han_term(tok) and len(tok) >= 2:
            for i in range(len(tok) - 1):
                tok_set.add(tok[i : i + 2])
    return norm_name, low_text, tok_set


def _path_matches(target_path: str, norm_name: str, low_text: str) -> bool:
    if target_path == norm_name or norm_name.endswith("/" + target_path) or target_path.endswith("/" + norm_name):
        return True
    return target_path in low_text


def is_verification_artifact(
    ref: Ref,
    text: str,
    *,
    media_type: str = "",
    task_state_verification_refs: frozenset[Ref] = frozenset(),
) -> bool:
    """Return True iff the artifact represents a test file, verification receipt, or command output."""
    if ref in task_state_verification_refs:
        return True
    norm_name = ref.name.replace("\\", "/").lstrip("./")
    if _VERIFICATION_PATH_RE.search(norm_name):
        return True
    if media_type.startswith("application/json") and '"contextrail.tool-result.v1"' in text:
        return True
    if _VERIFICATION_TEXT_RE.search(text[:16_384]):
        return True
    return False


def extract_bridge_requirements(store: Store, scope: Scope, state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read frozen Bridge requirement entries from snapshot evidence (read-only, 0 model calls)."""
    entries = state.get("evidence") or ()
    manifests = [
        Ref(**e["ref"])
        for e in entries
        if isinstance(e, Mapping)
        and isinstance(e.get("ref"), Mapping)
        and str(e["ref"].get("name", "")).startswith("bridge/")
        and "/exports/" in str(e["ref"].get("name", ""))
        and str(e["ref"].get("name", "")).endswith("/manifest")
    ]
    if len(manifests) != 1:
        return []
    try:
        manifest = json.loads(store.get(scope, manifests[0]).content.decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema") != "contextrail.bridge/v1":
            return []
        ledger = json.loads(store.get(scope, Ref(**manifest["ledger_ref"])).content.decode("utf-8"))
    except Exception:
        return []
    sources_map = manifest.get("sources") or {}
    reqs_map = manifest.get("requirements") or {}
    required_ids = set(manifest.get("required_ids") or ())
    rows: list[dict[str, Any]] = []
    for row in ledger.get("requirements") or ():
        if not isinstance(row, dict) or row.get("status") != "active":
            continue
        rid = row.get("id")
        if rid not in reqs_map:
            continue
        binding = reqs_map[rid]
        is_req = bool(binding.get("required")) or rid in required_ids
        if not is_req:
            continue
        linked_refs: list[Ref] = []
        if isinstance(binding.get("ref"), dict):
            linked_refs.append(Ref(**binding["ref"]))
        evidence_refs: list[Ref] = []
        for ev_path in row.get("evidence") or ():
            if ev_path in sources_map and isinstance(sources_map[ev_path], dict):
                evidence_refs.append(Ref(**sources_map[ev_path]))
        source_ref = None
        src_path = (row.get("source") or {}).get("path")
        if src_path in sources_map and isinstance(sources_map[src_path], dict):
            source_ref = Ref(**sources_map[src_path])
        rows.append(
            {
                "id": rid,
                "statement": str(row.get("statement", "")),
                "acceptance": str(row.get("acceptance", "")),
                "req_refs": tuple(linked_refs),
                "source_ref": source_ref,
                "evidence_refs": tuple(evidence_refs),
                "evidence_paths": tuple(str(p) for p in (row.get("evidence") or ())),
            }
        )
    return rows


def _ref_covered(target: Ref, loaded_refs: set[Ref]) -> bool:
    for r in loaded_refs:
        if r.name == target.name and r.revision == target.revision:
            if r.start <= target.start and (r.end is None or (target.end is not None and target.end <= r.end)):
                return True
    return False


def _match_requirement_record(
    req_text: str,
    ids: set[str],
    paths: set[str],
    symbols: set[str],
    terms: set[str],
    norm_name: str,
    low_text: str,
    tok_set: set[str],
) -> int:
    """Return positive match score if a loaded evidence artifact supports the requirement."""
    score = 0
    if ids:
        id_hits = sum(1 for item in ids if item in low_text or item in norm_name)
        if id_hits == 0:
            return 0
        score += 60 * id_hits
    if paths:
        path_hits = sum(1 for p in paths if _path_matches(p, norm_name, low_text))
        if path_hits == 0:
            return 0
        score += 80 * path_hits
    if symbols:
        sym_hits = sum(1 for s in symbols if s in low_text or s in norm_name)
        if sym_hits > 0:
            score += 40 * sym_hits
    term_hits = len(terms & tok_set)
    if ids or paths or symbols:
        return score + 5 * term_hits
    if not terms:
        return 1 if req_text.strip().casefold() in low_text else 0
    needed = 1 if len(terms) == 1 else min(2, max(1, (len(terms) + 1) // 2))
    if term_hits >= needed:
        return 10 * term_hits
    return 0


def _match_acceptance_record(
    acc_text: str,
    ids: set[str],
    paths: set[str],
    symbols: set[str],
    terms: set[str],
    is_verif: bool,
    norm_name: str,
    low_text: str,
    tok_set: set[str],
) -> int:
    """Return positive match score if a verification artifact supports an acceptance item."""
    if not is_verif:
        return 0
    score = 0
    if paths:
        path_hits = sum(1 for p in paths if _path_matches(p, norm_name, low_text))
        if path_hits == 0:
            return 0
        score += 80 * path_hits
    if ids:
        id_hits = sum(1 for item in ids if item in low_text or item in norm_name)
        if id_hits == 0:
            return 0
        score += 60 * id_hits
    if symbols:
        sym_hits = sum(1 for s in symbols if s in low_text or s in norm_name)
        if sym_hits == 0:
            return 0
        score += 50 * sym_hits
    term_hits = len(terms & tok_set)
    if paths or ids or symbols:
        return score + 5 * term_hits
    if terms:
        if term_hits >= 1:
            return 20 + 10 * term_hits
        return 0
    # Generic acceptance criterion (e.g. "All tests pass") satisfied by any loaded verification artifact.
    return 25


def evaluate_sufficiency(
    state: Mapping[str, Any],
    loaded_records: Sequence[EvidenceRecord],
    *,
    bridge_requirements: Sequence[Mapping[str, Any]] = (),
    escalated_refs: tuple[Ref, ...] = (),
    budget_blocked_refs: tuple[Ref, ...] = (),
) -> SufficiencyReport:
    """Deterministically verify requirement and acceptance evidence coverage (0 model calls)."""
    # Only L1/L2 loaded text counts as substantive working-set evidence; directory/L0 stubs do not.
    substantive = [r for r in loaded_records if r.tier in ("L1", "L2") and r.text]
    loaded_refs = {r.ref for r in substantive}

    # Index active task_state source links for constraints/requirements & verifications.
    task_state_req_sources: list[tuple[str, set[Ref]]] = []
    task_state_verif_refs: set[Ref] = set()
    for item in state.get("task_state") or ():
        if not isinstance(item, Mapping) or item.get("status") != "active":
            continue
        kind = str(item.get("kind", "")).casefold()
        srcs = set()
        for src in item.get("sources") or ():
            try:
                srcs.add(Ref(**src))
            except Exception:
                pass
        if not srcs:
            continue
        if kind in {"constraint", "requirement", "decision", "goal"}:
            task_state_req_sources.append((str(item.get("text", "")), srcs))
        if kind in {"verification", "test", "acceptance", "completed"}:
            task_state_verif_refs.update(srcs)

    frozen_verif_refs = frozenset(task_state_verif_refs)
    indexed_loaded = [
        (
            rec,
            *_record_searchable(rec),
            is_verification_artifact(
                rec.ref,
                rec.text,
                media_type=rec.media_type,
                task_state_verification_refs=frozen_verif_refs,
            ),
        )
        for rec in substantive
    ]

    missing_reqs: list[str] = []
    covered_bridge_statements: set[str] = set()

    # 1. Check Bridge manifest required requirements (if present).
    for brow in bridge_requirements:
        rid = str(brow["id"])
        stmt = str(brow.get("statement", ""))
        req_refs = tuple(brow.get("req_refs") or ())
        ev_refs = tuple(brow.get("evidence_refs") or ())
        src_ref = brow.get("source_ref")
        req_loaded = any(_ref_covered(r, loaded_refs) for r in req_refs) or (
            src_ref is not None and _ref_covered(src_ref, loaded_refs)
        )
        ev_loaded = True if not ev_refs else any(_ref_covered(r, loaded_refs) for r in ev_refs)
        if req_loaded and ev_loaded:
            if stmt:
                covered_bridge_statements.add(stmt)
        else:
            label = f"{rid}: {stmt}" if stmt else rid
            if label not in missing_reqs:
                missing_reqs.append(label)

    # 2. Check task constraints.
    for constraint in state.get("constraints") or ():
        if not isinstance(constraint, str) or not constraint.strip():
            continue
        if constraint in covered_bridge_statements:
            continue
        ids, paths, symbols, terms = _extract_cues(constraint)
        # (a) Explicit active task_state link citing loaded evidence.
        linked = False
        for ts_text, ts_srcs in task_state_req_sources:
            if not any(_ref_covered(s, loaded_refs) for s in ts_srcs):
                continue
            if constraint.casefold() in ts_text.casefold() or ts_text.casefold() in constraint.casefold():
                linked = True
                break
            if ids and any(i in ts_text.casefold() for i in ids):
                linked = True
                break
        if linked:
            continue
        # (b) Direct grounding in loaded working-set artifacts.
        grounded = any(
            _match_requirement_record(constraint, ids, paths, symbols, terms, name, low_text, tok_set) > 0
            for _, name, low_text, tok_set, _ in indexed_loaded
        )
        if not grounded and constraint not in missing_reqs:
            missing_reqs.append(constraint)

    # 3. Check task acceptance items against loaded verification/test/command evidence artifacts.
    missing_acc: list[str] = []
    for acceptance in state.get("acceptance") or ():
        if not isinstance(acceptance, str) or not acceptance.strip():
            continue
        ids, paths, symbols, terms = _extract_cues(acceptance)
        verified = any(
            _match_acceptance_record(acceptance, ids, paths, symbols, terms, is_verif, name, low_text, tok_set) > 0
            for _, name, low_text, tok_set, is_verif in indexed_loaded
        )
        if not verified and acceptance not in missing_acc:
            missing_acc.append(acceptance)

    remaining = tuple(
        [
            *(f"requirement:{item}" for item in missing_reqs),
            *(f"acceptance:{item}" for item in missing_acc),
        ]
    )
    status: SufficiencyStatus = "sufficient" if not remaining else "insufficient"
    return SufficiencyReport(
        status=status,
        missing_requirements=tuple(missing_reqs),
        missing_acceptance=tuple(missing_acc),
        escalated_refs=tuple(escalated_refs),
        remaining_gaps=remaining,
        budget_blocked_refs=tuple(budget_blocked_refs),
        model_calls=0,
    )


def rank_escalation_candidates(
    state: Mapping[str, Any],
    report: SufficiencyReport,
    candidate_records: Sequence[EvidenceRecord],
    *,
    bridge_requirements: Sequence[Mapping[str, Any]] = (),
) -> list[tuple[int, Ref]]:
    """Rank omitted/cold/L0 candidates that directly address remaining sufficiency gaps."""
    if report.status == "sufficient" or not candidate_records:
        return []

    task_state_verif_refs: set[Ref] = set()
    for item in state.get("task_state") or ():
        if isinstance(item, Mapping) and item.get("status") == "active":
            if str(item.get("kind", "")).casefold() in {"verification", "test", "acceptance", "completed"}:
                for src in item.get("sources") or ():
                    try:
                        task_state_verif_refs.add(Ref(**src))
                    except Exception:
                        pass
    frozen_verif_refs = frozenset(task_state_verif_refs)

    missing_bridge_refs: set[Ref] = set()
    missing_req_set = set(report.missing_requirements)
    for brow in bridge_requirements:
        rid = str(brow["id"])
        stmt = str(brow.get("statement", ""))
        label = f"{rid}: {stmt}" if stmt else rid
        if label in missing_req_set or rid in missing_req_set or stmt in missing_req_set:
            missing_bridge_refs.update(brow.get("req_refs") or ())
            missing_bridge_refs.update(brow.get("evidence_refs") or ())
            if brow.get("source_ref") is not None:
                missing_bridge_refs.add(brow["source_ref"])

    req_cues = [(item, *_extract_cues(item)) for item in report.missing_requirements]
    acc_cues = [(item, *_extract_cues(item)) for item in report.missing_acceptance]

    scored: list[tuple[int, Ref]] = []
    for rec in candidate_records:
        score = 0
        if rec.ref in missing_bridge_refs:
            score += 120
        name, low_text, tok_set = _record_searchable(rec)
        is_verif = is_verification_artifact(
            rec.ref,
            rec.text,
            media_type=rec.media_type,
            task_state_verification_refs=frozen_verif_refs,
        )
        for req_text, ids, paths, symbols, terms in req_cues:
            score += _match_requirement_record(req_text, ids, paths, symbols, terms, name, low_text, tok_set)
        for acc_text, ids, paths, symbols, terms in acc_cues:
            score += _match_acceptance_record(acc_text, ids, paths, symbols, terms, is_verif, name, low_text, tok_set)
        if score > 0:
            scored.append((score, rec.ref))

    scored.sort(key=lambda pair: (-pair[0], ref_sort_key(pair[1])))
    return scored


def check_packet_sufficiency(store: Store, scope: Scope, packet: Packet) -> SufficiencyReport:
    """Inspect any compiled context packet or brief and return a SufficiencyReport (0 model calls)."""
    body = json.loads(packet.body)
    schema = body.get("schema", "")
    state = dict(body.get("task") or {})
    if "host_control_state" in body and isinstance(body["host_control_state"], dict):
        ctrl = body["host_control_state"]
        state.setdefault("constraints", ctrl.get("constraints", []))
        state.setdefault("acceptance", ctrl.get("acceptance", []))
        state.setdefault("objective", ctrl.get("objective", ""))

    # Reload snapshot state to inspect Bridge manifests & full constraints/acceptance cleanly.
    try:
        snap_state = store.load_snapshot(scope, packet.snapshot, require_current=False)
        bridge_reqs = extract_bridge_requirements(store, scope, snap_state)
        state.setdefault("constraints", snap_state.get("constraints", []))
        state.setdefault("acceptance", snap_state.get("acceptance", []))
        state.setdefault("task_state", snap_state.get("task_state", []))
    except Exception:
        bridge_reqs = []

    records: list[EvidenceRecord] = []
    if schema == "contextrail.brief.v1":
        for section in ("required", "optional"):
            for item in body.get(section) or ():
                if not isinstance(item, dict) or "ref" not in item:
                    continue
                records.append(
                    EvidenceRecord(
                        ref=Ref(**item["ref"]),
                        text=str(item.get("text", "")),
                        tier=str(item.get("tier", "directory")),
                        required=bool(item.get("required", False)),
                        media_type=str(item.get("media_type", "")),
                        source_bytes=int(item.get("source_bytes", 0)),
                    )
                )
    else:
        for section in ("stable_evidence", "evidence"):
            for item in body.get(section) or ():
                if not isinstance(item, dict) or "ref" not in item:
                    continue
                records.append(
                    EvidenceRecord(
                        ref=Ref(**item["ref"]),
                        text=str(item.get("text", "")),
                        tier="L2",
                        required=bool(item.get("required", False)),
                        media_type=str(item.get("media_type", "")),
                    )
                )

    existing_suff = body.get("sufficiency") if isinstance(body.get("sufficiency"), dict) else {}
    escalated = tuple(Ref(**r) for r in existing_suff.get("escalated_refs", ()) if isinstance(r, dict))
    blocked = tuple(Ref(**r) for r in existing_suff.get("budget_blocked_refs", ()) if isinstance(r, dict))
    return evaluate_sufficiency(
        state,
        records,
        bridge_requirements=bridge_reqs,
        escalated_refs=escalated,
        budget_blocked_refs=blocked,
    )
