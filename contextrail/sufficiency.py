"""E8: Deterministic assembly sufficiency gate and CRAG-style auto-escalation.

Zero model calls. At packet or brief assembly time:
1. Requires all mandatory evidence, including active task and Bridge links.
2. Checks acceptance against observed, matching execution outcomes.
3. Ranks omitted/cold/L0 candidates that directly close missing gaps so callers
   with `auto_escalate=True` can promote them to L1/L2 within remaining budget
   and re-verify sufficiency. Never silently marks an incomplete packet sufficient.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re
import sqlite3
from typing import Any, Literal, Mapping, Sequence

from .errors import AccessDenied, RailError, Unavailable
from .models import Packet, Ref, Scope, ref_sort_key
from .retrieval import han_term, lexical_tokens
from .store import Store
from .taint import TaintLabel, is_eligible_for_normal_retrieval


SufficiencyStatus = Literal["sufficient", "insufficient", "unavailable_evidence"]
_RESOLUTION_ERRORS = (RailError, KeyError, ValueError, TypeError, sqlite3.Error, OSError)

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

# Do not infer execution from a path, a reference link, or a runner name.
_PLAN_RE = re.compile(r"\b(?:will\s+run|plans?\s+to\s+run|todo\s*:?\s*run|run\s+\w+\s+later)\b", re.I)
_ZERO_FAILURES = re.compile(r"\b0\s+(?:failed|failures?|errors?)\b|\b(?:failures?|errors?)\s*[:=]\s*0\b", re.I)
_FAILURE_RE = re.compile(
    r"\b(?:fail(?:ed|ures?)?|errors?|AssertionError|Traceback)\b"
    r"|\b(?:0\s+passed|Ran\s+0\s+tests?|no tests (?:ran|collected))\b"
    r"|\bexit[ _-]?code[\"']?\s*[:=]?\s*-?[1-9]\d*\b", re.I,
)
_PASS_RE = re.compile(
    r"\b[1-9]\d*\s+passed\b|\bexit[ _-]?code\s*[:=]?\s*0\b"
    r"|^\s*OK(?:\s*\([^)]*\))?\s*$"
    r"|^\s*\S+::\S+\s+PASSED\b|^\s*PASSED\s+\S+"
    r"|测试通过|验证通过|验收通过", re.I | re.M,
)
_TEST_SOURCE = re.compile(r"\b(?:def\s+test_|class\s+Test|(?:it|describe|test)\s*\()", re.I)


@dataclass(frozen=True)
class EvidenceRecord:
    """Normalized view of a loaded or candidate evidence item."""

    ref: Ref
    text: str
    tier: str = "L2"  # "directory" | "L0" | "L1" | "L2"
    required: bool = False
    media_type: str = ""
    source_bytes: int = 0
    taint: TaintLabel | None = None

    @classmethod
    def from_page(cls, store: Store, scope: Scope, page: Mapping[str, Any], *,
                  label: TaintLabel | None = None) -> "EvidenceRecord":
        ref = Ref(**page["ref"])
        if label is None:
            label = store.effective_taint_for_artifact(scope, ref.name, ref.revision)
        if not is_eligible_for_normal_retrieval(label):
            raise Unavailable("Evidence has been quarantined.")
        return cls(ref, page.get("text", ""), "directory" if page.get("masked") else page.get("tier", "L2"),
                   bool(page.get("required")), page.get("media_type", ""), page.get("source_bytes", 0), label)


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
    source_provenance: tuple[dict[str, Any], ...] = ()

    @property
    def sufficient(self) -> bool:
        return self.status == "sufficient"

    @classmethod
    def unavailable(cls) -> "SufficiencyReport":
        return cls("unavailable_evidence", (), (), (), ("unavailable_evidence",))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "sufficient": self.sufficient,
            "source_provenance": list(self.source_provenance),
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
    """Require an observed successful run. A task-state citation alone proves no outcome."""
    if not text or text.startswith("[MASKED:") or _PLAN_RE.search(text):
        return False
    if ref.name.casefold().endswith((".py", ".js", ".ts", ".tsx", ".jsx")) and _TEST_SOURCE.search(text):
        return False
    if text.lstrip().startswith("{"):
        try:
            receipt = json.loads(text)
        except ValueError:
            receipt = None
        if isinstance(receipt, dict):
            # Validate typed values. A quoted "0", a plan, or a failing stderr
            # cannot turn a failed tool result into a successful receipt.
            if "exit_code" in receipt and (type(receipt["exit_code"]) is not int or receipt["exit_code"] != 0):
                return False
            status = str(receipt.get("status", "")).casefold()
            if status in {"failed", "failure", "error", "pending", "skipped"} or receipt.get("verified") is False:
                return False
            if receipt.get("failed") or receipt.get("errors") or receipt.get("passed") == 0:
                return False
            output = "\n".join(str(receipt.get(k, "")) for k in (
                "stdout", "stderr", "output", "summary", "log", "message", "error", "traceback"))
            if _FAILURE_RE.search(_ZERO_FAILURES.sub("", output)):
                return False
            return (receipt.get("exit_code") == 0
                    or (receipt.get("verified") is True and status in {"pass", "passed", "ok", "success"})
                    or bool(_PASS_RE.search(output)))
    return not _FAILURE_RE.search(_ZERO_FAILURES.sub("", text)) and bool(_PASS_RE.search(text))


def extract_bridge_requirements(
    store: Store, scope: Scope, state: Mapping[str, Any], *, active_grants=None,
) -> list[dict[str, Any]] | None:
    """No manifest means no Bridge requirements. None means resolution failed."""
    try:
        return _read_bridge_requirements(store, scope, state, active_grants)
    except AccessDenied:
        raise
    except _RESOLUTION_ERRORS:
        return None


def _read_bridge_requirements(store, scope, state, active_grants):
    from .context import authorized_artifact

    def read_json(ref):
        artifact = authorized_artifact(store, scope, ref, active_grants=active_grants)
        obj = json.loads(artifact.content)
        if not isinstance(obj, dict):
            raise Unavailable("Malformed Bridge evidence.")
        return obj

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
    if not manifests:
        return []
    if len(manifests) != 1:
        raise Unavailable("Ambiguous Bridge manifest.")
    manifest = read_json(manifests[0])
    if manifest.get("schema") != "contextrail.bridge/v1":
        raise Unavailable("Unknown Bridge manifest.")
    ledger = read_json(Ref(**manifest["ledger_ref"]))
    sources_map = manifest["sources"]
    reqs_map = manifest["requirements"]
    required_ids = set(manifest["required_ids"])
    if not isinstance(reqs_map, dict) or not isinstance(sources_map, dict) or not isinstance(ledger["requirements"], list):
        raise Unavailable("Invalid Bridge requirements.")
    for rid, binding in reqs_map.items():
        if not isinstance(binding, dict):
            raise Unavailable("Invalid Bridge binding.")
        if binding.get("required"):
            required_ids.add(rid)
    rows: list[dict[str, Any]] = []
    for row in ledger["requirements"]:
        if not isinstance(row, dict):
            raise Unavailable("Invalid Bridge requirement.")
        rid = row["id"]
        if row.get("status") != "active" or rid not in required_ids:
            continue
        linked_refs = (Ref(**reqs_map[rid]["ref"]),)
        evidence_refs = [Ref(**sources_map[path]) for path in row.get("evidence") or ()]
        source = row.get("source") or {}
        if not isinstance(source, dict):
            raise Unavailable("Invalid Bridge source.")
        src_path = source.get("path")
        source_ref = Ref(**sources_map[src_path]) if src_path else None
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
    if {row["id"] for row in rows} != required_ids:
        raise Unavailable("Required Bridge rows could not be resolved.")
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


def _matches_target(target: str, name: str, text: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(target) + r"(?!\w)", name + "\n" + text))


def _runner_aliases(paths: set[str], loaded_refs: set[Ref]) -> dict[str, str]:
    """Resolve short runner labels only for a unique, loaded target path."""
    aliases = {}
    for path in paths:
        stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if not stem.startswith("test_"):
            continue
        matches = [r.name.replace("\\", "/").casefold() for r in loaded_refs
                   if r.name.casefold().rsplit("/", 1)[-1].rsplit(".", 1)[0] == stem]
        if matches == [path]:
            aliases[path] = stem
    return aliases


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
    aliases: Mapping[str, str] | None = None,
) -> int:
    """Return positive match score if a verification artifact supports an acceptance item."""
    if not is_verif:
        return 0
    score = 0
    if paths:
        if not all(_path_matches(p, norm_name, low_text) or (
            aliases and p in aliases and re.search(
                r"(?m)^[ \t]*passed[ \t]+" + re.escape(aliases[p]) + r"(?![\w./])", low_text)
        ) for p in paths):
            return 0
        score += 80 * len(paths)
    if ids:
        if not all(_matches_target(i, norm_name, low_text) for i in ids):
            return 0
        score += 60 * len(ids)
    if symbols:
        if not all(_matches_target(s, norm_name, low_text) for s in symbols):
            return 0
        score += 50 * len(symbols)
    term_hits = len(terms & tok_set)
    if paths or ids or symbols:
        return score + 5 * term_hits
    if terms:
        if term_hits >= 1:
            return 20 + 10 * term_hits
        return 0
    # Generic acceptance criterion (e.g. "All tests pass") satisfied by any loaded verification artifact.
    return 25


def _task_links(state):
    for item in state.get("task_state") or ():
        if not isinstance(item, Mapping) or item.get("status") != "active":
            continue
        kind = str(item.get("kind", "")).casefold()
        if kind in {"constraint", "requirement", "decision", "goal"}:
            yield kind, str(item.get("text", "")), tuple(Ref(**r) for r in item.get("sources") or ())


def _mandatory_refs(state):
    for entry in state.get("evidence") or ():
        if entry.get("required") or entry.get("cache_stable"):
            yield Ref(**entry["ref"])
    for group in state.get("selection_groups") or ():
        if group.get("required"):
            yield from (Ref(**r) for r in group["members"])


def evaluate_sufficiency(
    state: Mapping[str, Any],
    loaded_records: Sequence[EvidenceRecord],
    *,
    bridge_requirements: Sequence[Mapping[str, Any]] | None = (),
    escalated_refs: tuple[Ref, ...] = (),
    budget_blocked_refs: tuple[Ref, ...] = (),
) -> SufficiencyReport:
    """Deterministically verify requirement and acceptance evidence coverage (0 model calls)."""
    if bridge_requirements is None:
        return SufficiencyReport.unavailable()
    substantive = [r for r in loaded_records if r.tier in ("L1", "L2") and r.text.strip()
                   and not r.text.startswith("[MASKED:")]
    if any(r.taint and not is_eligible_for_normal_retrieval(r.taint) for r in substantive):
        return SufficiencyReport.unavailable()
    # A preview cannot cover an entire mandatory byte range or certify the
    # absence of later failures in the omitted part of a log.
    loaded_refs = {r.ref for r in substantive if r.tier == "L2"}
    indexed_loaded = [
        (rec, *_record_searchable(rec),
         rec.tier == "L2" and is_verification_artifact(rec.ref, rec.text, media_type=rec.media_type))
        for rec in substantive
    ]
    missing_reqs: list[str] = []
    covered_bridge_statements: set[str] = set()
    try:
        mandatory = set(_mandatory_refs(state))
        links = list(_task_links(state))
    except _RESOLUTION_ERRORS:
        return SufficiencyReport.unavailable()
    for ref in sorted(mandatory, key=ref_sort_key):
        if not _ref_covered(ref, loaded_refs):
            missing_reqs.append(f"{ref.name}@{ref.revision}[{ref.start}:{ref.end}]")
    constraints = list(state.get("constraints") or ())
    for kind, text, sources in links:
        if kind not in {"constraint", "requirement"}:
            continue
        if not sources:
            constraints.append(text)
        elif not all(_ref_covered(r, loaded_refs) for r in sources) and text not in missing_reqs:
            missing_reqs.append(text)

    # 1. Check Bridge manifest required requirements (if present).
    for brow in bridge_requirements:
        rid = str(brow["id"])
        stmt = str(brow.get("statement", ""))
        req_refs = tuple(brow.get("req_refs") or ())
        ev_refs = tuple(brow.get("evidence_refs") or ())
        src_ref = brow.get("source_ref")
        req_loaded = (all(_ref_covered(r, loaded_refs) for r in req_refs) if req_refs
                      else src_ref is not None and _ref_covered(src_ref, loaded_refs))
        ev_loaded = all(_ref_covered(r, loaded_refs) for r in ev_refs)
        if req_loaded and ev_loaded:
            if stmt:
                covered_bridge_statements.add(stmt)
        else:
            label = f"{rid}: {stmt}" if stmt else rid
            if label not in missing_reqs:
                missing_reqs.append(label)

    # 2. Check task constraints.
    for constraint in constraints:
        if not isinstance(constraint, str) or not constraint.strip():
            continue
        if constraint in covered_bridge_statements:
            continue
        ids, paths, symbols, terms = _extract_cues(constraint)
        # (a) Explicit active task_state link citing loaded evidence.
        linked = False
        for _, ts_text, ts_srcs in links:
            if not ts_srcs or not all(_ref_covered(s, loaded_refs) for s in ts_srcs):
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
        aliases = _runner_aliases(paths, loaded_refs)
        verified = any(
            _match_acceptance_record(acceptance, ids, paths, symbols, terms, is_verif, name, low_text, tok_set, aliases) > 0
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
        source_provenance=tuple(
            {"ref": asdict(rec.ref), "observation_provenance": rec.taint.observation_provenance,
             "integrity_taint": rec.taint.integrity_name}
            for rec in sorted(substantive, key=lambda r: ref_sort_key(r.ref)) if rec.taint is not None
        ),
    )


def rank_escalation_candidates(
    state: Mapping[str, Any],
    report: SufficiencyReport,
    candidate_records: Sequence[EvidenceRecord],
    *,
    bridge_requirements: Sequence[Mapping[str, Any]] = (),
) -> list[tuple[int, Ref]]:
    """Rank omitted/cold/L0 candidates that directly address remaining sufficiency gaps."""
    if report.status != "insufficient" or not candidate_records:
        return []

    missing_req_set = set(report.missing_requirements)
    missing_links = set(_mandatory_refs(state))
    for _, text, sources in _task_links(state):
        if text in missing_req_set:
            missing_links.update(sources)
    for brow in bridge_requirements:
        rid = str(brow["id"])
        stmt = str(brow.get("statement", ""))
        label = f"{rid}: {stmt}" if stmt else rid
        if label in missing_req_set or rid in missing_req_set or stmt in missing_req_set:
            missing_links.update(brow.get("req_refs") or ())
            missing_links.update(brow.get("evidence_refs") or ())
            if not brow.get("req_refs") and brow.get("source_ref") is not None:
                missing_links.add(brow["source_ref"])

    req_cues = [(item, *_extract_cues(item)) for item in report.missing_requirements]
    acc_cues = [(item, *_extract_cues(item)) for item in report.missing_acceptance]

    scored: list[tuple[int, Ref]] = []
    for rec in candidate_records:
        score = 0
        if any(_ref_covered(ref, {rec.ref}) for ref in missing_links):
            score += 120
        name, low_text, tok_set = _record_searchable(rec)
        is_verif = is_verification_artifact(rec.ref, rec.text, media_type=rec.media_type)
        for req_text, ids, paths, symbols, terms in req_cues:
            score += _match_requirement_record(req_text, ids, paths, symbols, terms, name, low_text, tok_set)
        for acc_text, ids, paths, symbols, terms in acc_cues:
            # A required path can disambiguate a short runner label. Retrieving
            # that source does not by itself satisfy the execution criterion.
            if name in paths:
                score += 10
            score += _match_acceptance_record(acc_text, ids, paths, symbols, terms, is_verif, name, low_text, tok_set)
        if score > 0:
            scored.append((score, rec.ref))

    scored.sort(key=lambda pair: (-pair[0], ref_sort_key(pair[1])))
    return scored


def check_packet_sufficiency(store: Store, scope: Scope, packet: Packet, *, active_grants=None) -> SufficiencyReport:
    """Re-evaluate against the frozen snapshot and live trust, even for a historical packet."""
    from .context import authorized_artifact

    try:
        with store.read_transaction():
            state = store.load_snapshot(scope, packet.snapshot, require_current=False)
            bridge_reqs = extract_bridge_requirements(store, scope, state, active_grants=active_grants)
            body = json.loads(packet.body)
            sections = (("required", "optional") if body.get("schema") == "contextrail.brief.v1"
                        else ("stable_evidence", "evidence"))
            records = []
            for section in sections:
                for item in body.get(section, ()):
                    artifact = authorized_artifact(store, scope, Ref(**item["ref"]), active_grants=active_grants)
                    records.append(EvidenceRecord.from_page(store, scope, item, label=artifact.taint))
            existing = body.get("sufficiency", {})
            return evaluate_sufficiency(
                state, records, bridge_requirements=bridge_reqs,
                escalated_refs=tuple(Ref(**r) for r in existing.get("escalated_refs", ())),
                budget_blocked_refs=tuple(Ref(**r) for r in existing.get("budget_blocked_refs", ())),
            )
    except _RESOLUTION_ERRORS:
        return SufficiencyReport.unavailable()
