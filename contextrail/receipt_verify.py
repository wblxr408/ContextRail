"""Spec E1: Machine verification of handoff receipts.

Implements the 3-stage verification pipeline:
  Stage 1: Deterministic atomic claim decomposition (preserving code spans, URLs,
           file paths, and versions) + overlapping premise windowing (>900 chars ->
           600-char windows) to prevent silent neutral overflow above 384 tokens.
  Stage 2: Deterministic numeric, version, negation polarity-flip, and entity/path
           guards (built on contextrail.fidelity) with short-circuit to contradicted.
  Stage 3: Pluggable bidirectional NLI (forward faithfulness + reverse coverage)
           with TAU_CON=0.65, TAU_ENT=0.70 and safe offline degradation
           (predictor=None -> unsupported with reason='nli_unavailable', never verified).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import re
from typing import Literal, Protocol

from .fidelity import (
    detect_polarity_flips,
    extract_entities,
    extract_quantities,
    extract_versions,
)

Verdict = Literal["verified", "unsupported", "contradicted"]
OverallStatus = Literal["machine_verified", "machine_unsupported", "machine_contradicted"]

TAU_CON: float = 0.65
TAU_ENT: float = 0.70

DEFAULT_MAX_CLAIMS: int = 16
DEFAULT_MAX_CHARS: int = 480
DEFAULT_PREMISE_MAX_CHARS: int = 900
DEFAULT_PREMISE_WINDOW_CHARS: int = 600
DEFAULT_PREMISE_STRIDE_CHARS: int = 400


class NliPredictor(Protocol):
    """Pluggable NLI backend scoring premise |= hypothesis."""

    def __call__(self, premise: str, hypothesis: str) -> dict[str, float]: ...


@dataclass(frozen=True)
class AtomicClaim:
    index: int
    source_field: Literal["interpretation", "next_action", "requirement"]
    text: str
    sha256: str


@dataclass(frozen=True)
class GuardViolation:
    kind: Literal[
        "numeric_mismatch",
        "negation_polarity_flip",
        "version_mismatch",
        "fabricated_entity",
        "missing_critical_literal",
        "token_limit_exceeded",
    ]
    detail: str
    expected: str | None
    observed: str | None


@dataclass(frozen=True)
class ClaimVerification:
    claim: AtomicClaim
    verdict: Verdict
    forward_nli: dict[str, float] | None
    reverse_nli: dict[str, float] | None
    guards: tuple[GuardViolation, ...]
    cache_hit: bool | None
    window_index: int | None = None


@dataclass(frozen=True)
class RequirementVerification:
    requirement_id: str
    revision: int
    verdict: Verdict
    reason: str
    guards: tuple[GuardViolation, ...]
    forward_claims: tuple[ClaimVerification, ...]
    reverse_claims: tuple[ClaimVerification, ...]
    short_circuited: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.requirement_id,
            "revision": self.revision,
            "verdict": self.verdict,
            "reason": self.reason,
            "short_circuited": self.short_circuited,
            "guards": [asdict(g) for g in self.guards],
            "forward_claims": [asdict(c) for c in self.forward_claims],
            "reverse_claims": [asdict(c) for c in self.reverse_claims],
        }


# --- Stage 1: Deterministic Atomic Claim Decomposition & Premise Windowing ---

_PROTECT_RE = re.compile(
    r"`[^`\n]+`"
    r"|https?://[^\s<>()\[\]\"'`，。；]+"
    r"|[A-Za-z]:[\\/][^\s<>\"'`，。；]+"
    r"|(?:[\w.\-]+/)+[\w.\-]*\.?[A-Za-z0-9]*"
    r"|\b[vV]?\d+\.\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.\-]+)?"
    r"|\b[\w\-]+\.[A-Za-z0-9]{1,8}\b"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"
)

_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]\s+|\d+[.)]\s+)")
_SENTENCE_SPLIT_RE = re.compile(r"(?:\r?\n+|[。；！？!?]+|(?<=\S)[.!?](?=\s+|$))")
_CONJUNCTION_SPLIT_RE = re.compile(
    r"(?:;\s+|\s+(?:but|however|and\s+must)\s+|(?:但是|并且|而且|同时|，但|，且)(?=.)|且(?=不得|不要|禁止|不能))",
    re.I,
)


def _protect_spans(text: str) -> tuple[str, list[str]]:
    saved: list[str] = []

    def repl(match: re.Match) -> str:
        token = f"\x00P{len(saved)}\x00"
        saved.append(match.group(0))
        return token

    return _PROTECT_RE.sub(repl, text), saved


def _restore_spans(text: str, saved: list[str]) -> str:
    if not saved:
        return text
    return re.sub(r"\x00P(\d+)\x00", lambda m: saved[int(m.group(1))], text)


def _split_long_clause(clause: str, max_chars: int) -> list[str]:
    if len(clause) <= max_chars:
        return [clause]
    parts: list[str] = []
    remaining = clause.strip()
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        # Prefer comma / semicolon / space boundary in the second half of the window
        cut = -1
        for sep in ("，", ",", "；", ";", " "):
            pos = window.rfind(sep)
            if pos >= max_chars // 3:
                cut = pos + (0 if sep == " " else 1)
                break
        if cut <= 0:
            cut = max_chars
        head = remaining[:cut].strip()
        if head:
            parts.append(head)
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return parts


def decompose_claims(
    text: str,
    *,
    source_field: Literal["interpretation", "next_action", "requirement"] = "interpretation",
    max_claims: int = DEFAULT_MAX_CLAIMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[AtomicClaim]:
    """Deterministically decompose text into bounded atomic claims."""
    if not isinstance(text, str) or not text.strip():
        return []
    max_claims = max(1, int(max_claims))
    max_chars = max(32, int(max_chars))

    protected, saved = _protect_spans(text.strip())
    raw_lines = [line.strip() for line in re.split(r"\r?\n+", protected) if line.strip()]

    sentences: list[str] = []
    for line in raw_lines:
        cleaned_line = _BULLET_PREFIX_RE.sub("", line).strip()
        if not cleaned_line:
            continue
        # Split inline numbered markers like "1. ... 2. ..."
        sub_items = re.split(r"(?<=\s)(?=\d+[.)]\s+)", cleaned_line)
        for item in sub_items:
            item = _BULLET_PREFIX_RE.sub("", item).strip()
            for piece in _SENTENCE_SPLIT_RE.split(item):
                piece = piece.strip()
                if piece:
                    sentences.append(piece)

    clauses: list[str] = []
    for sent in sentences:
        restored = _restore_spans(sent, saved).strip()
        if not restored:
            continue
        if len(restored) > 120:
            # Protect spans again before splitting long compound clauses
            p2, s2 = _protect_spans(restored)
            sub_parts = [p.strip() for p in _CONJUNCTION_SPLIT_RE.split(p2) if p and p.strip()]
            for sub in sub_parts:
                restored_sub = _restore_spans(sub, s2).strip()
                if restored_sub:
                    clauses.extend(_split_long_clause(restored_sub, max_chars))
        else:
            clauses.extend(_split_long_clause(restored, max_chars))

    # Deduplicate consecutive identical clauses while preserving order
    deduped: list[str] = []
    for c in clauses:
        if not deduped or deduped[-1] != c:
            deduped.append(c)

    # Bound to max_claims deterministically by coalescing shortest tail neighbors if needed
    while len(deduped) > max_claims:
        merged = False
        for i in range(len(deduped) - 1):
            candidate = deduped[i] + " " + deduped[i + 1]
            if len(candidate) <= max_chars:
                deduped[i : i + 2] = [candidate]
                merged = True
                break
        if not merged:
            deduped = deduped[:max_claims]
            break

    return [
        AtomicClaim(
            index=idx,
            source_field=source_field,
            text=clause,
            sha256=sha256(clause.encode("utf-8")).hexdigest(),
        )
        for idx, clause in enumerate(deduped)
    ]


def window_premise(
    premise: str,
    *,
    max_chars: int = DEFAULT_PREMISE_MAX_CHARS,
    window_chars: int = DEFAULT_PREMISE_WINDOW_CHARS,
    stride_chars: int = DEFAULT_PREMISE_STRIDE_CHARS,
) -> list[tuple[int, str]]:
    """Chunk premises exceeding max_chars into overlapping window_chars slices."""
    text = premise.strip()
    if len(text) <= max_chars:
        return [(0, text)]
    windows: list[tuple[int, str]] = []
    start = 0
    idx = 0
    n = len(text)
    step = max(1, min(stride_chars, window_chars))
    while start < n:
        end = min(n, start + window_chars)
        if end < n:
            # Prefer a natural whitespace or punctuation boundary near the end of the window
            boundary = -1
            for sep in ("\n", "。", ".", "；", ";", " "):
                pos = text.rfind(sep, start + window_chars // 2, end)
                if pos > boundary:
                    boundary = pos + (0 if sep == " " else 1)
            if boundary > start:
                end = boundary
        chunk = text[start:end].strip()
        if chunk:
            windows.append((idx, chunk))
            idx += 1
        if end >= n:
            break
        next_start = max(start + 1, end - (window_chars - step))
        if next_start <= start:
            next_start = start + step
        start = next_start
    return windows


# --- Stage 2: Deterministic Guards ---


def is_hard_contradiction(violation: GuardViolation) -> bool:
    """Hard contradictions short-circuit immediately to contradicted."""
    if violation.kind in {"numeric_mismatch", "version_mismatch", "negation_polarity_flip"}:
        return True
    if violation.kind == "fabricated_entity" and violation.expected is not None:
        return True
    return False


def _path_covered(observed: str, authorized: set[str]) -> bool:
    obs_low = observed.lower()
    for auth in authorized:
        auth_low = auth.lower()
        if obs_low == auth_low:
            return True
        if auth_low.endswith("/") and obs_low.startswith(auth_low):
            return True
        if obs_low.endswith("/") and auth_low.startswith(obs_low):
            return True
    return False


def run_deterministic_guards(
    req_row: dict,
    source_quote: str,
    receipt_item: dict,
    *,
    source_text: str | None = None,
) -> tuple[GuardViolation, ...]:
    """Run Stage 2 deterministic numeric, version, negation, and entity/path guards."""
    statement = str(req_row.get("statement") or "")
    acceptance = str(req_row.get("acceptance") or "")
    quote = str(source_quote or "")
    interpretation = str(receipt_item.get("interpretation") or "")
    next_action = str(receipt_item.get("next_action") or "")

    req_core = "\n".join(part for part in (statement, acceptance) if part.strip())
    evidence_full = "\n".join(part for part in (statement, acceptance, quote, source_text or "") if part.strip())
    receipt_full = "\n".join(part for part in (interpretation, next_action) if part.strip())

    violations: list[GuardViolation] = []
    seen_keys: set[tuple[str, str | None, str | None]] = set()

    def add(kind, detail: str, expected: str | None, observed: str | None) -> None:
        key = (kind, expected, observed)
        if key not in seen_keys:
            seen_keys.add(key)
            violations.append(GuardViolation(kind=kind, detail=detail, expected=expected, observed=observed))

    # 1. Version Guard
    req_versions = extract_versions(req_core)
    ev_versions = extract_versions(evidence_full)
    rec_versions = extract_versions(receipt_full)
    if req_versions and rec_versions:
        allowed_versions = {v["normalized"] for v in ev_versions}
        expected_str = ", ".join(sorted({v["raw"] for v in req_versions}))
        for obs in rec_versions:
            if obs["normalized"] not in allowed_versions:
                add(
                    "version_mismatch",
                    f"Observed version {obs['raw']!r} conflicts with requirement version(s) {expected_str}",
                    expected_str,
                    obs["raw"],
                )

    # 2. Numeric / Quantity / Currency Guard
    req_quants = extract_quantities(req_core)
    ev_quants = extract_quantities(evidence_full)
    rec_quants = extract_quantities(receipt_full)
    if req_quants and rec_quants:
        req_dims = {q["dimension"] for q in req_quants}
        ev_by_dim: dict[str, set] = {}
        ev_all_count_vals = set()
        for q in ev_quants:
            ev_by_dim.setdefault(q["dimension"], set()).add(q["value"])
            if q["dimension"] in {"bare", "count"}:
                ev_all_count_vals.add(q["value"])
        req_by_dim_raw: dict[str, list[str]] = {}
        for q in req_quants:
            req_by_dim_raw.setdefault(q["dimension"], []).append(q["raw"])

        for obs in rec_quants:
            dim = obs["dimension"]
            val = obs["value"]
            if dim in req_dims:
                allowed_vals = ev_by_dim.get(dim, set())
                if dim in {"bare", "count"}:
                    allowed_vals = allowed_vals | ev_all_count_vals
                if val not in allowed_vals:
                    exp_raw = ", ".join(dict.fromkeys(req_by_dim_raw.get(dim, [])))
                    add(
                        "numeric_mismatch",
                        f"Observed quantity {obs['raw']!r} ({obs['display']}) differs from requirement {exp_raw!r}",
                        exp_raw,
                        obs["raw"],
                    )
            elif dim == "bare" and "count" in req_dims:
                if val not in ev_all_count_vals:
                    exp_raw = ", ".join(dict.fromkeys(req_by_dim_raw.get("count", [])))
                    add(
                        "numeric_mismatch",
                        f"Observed numeric value {obs['raw']!r} differs from requirement count {exp_raw!r}",
                        exp_raw,
                        obs["raw"],
                    )
            elif dim == "count" and "bare" in req_dims:
                if val not in ev_all_count_vals:
                    exp_raw = ", ".join(dict.fromkeys(req_by_dim_raw.get("bare", [])))
                    add(
                        "numeric_mismatch",
                        f"Observed count {obs['raw']!r} differs from requirement value {exp_raw!r}",
                        exp_raw,
                        obs["raw"],
                    )

    # 3. Negation & Polarity-Flip Guard (EN + ZH)
    for flip in detect_polarity_flips(req_core, receipt_full):
        add(
            "negation_polarity_flip",
            f"Detected {flip['direction']} over tokens {flip['overlap']}",
            flip["expected"],
            flip["observed"],
        )

    # 4. Entity / Path / Identifier Guard
    req_ent = extract_entities(req_core)
    ev_ent = extract_entities(evidence_full)
    # Include declared evidence file paths in authorized path set
    for ev_path in req_row.get("evidence") or ():
        if isinstance(ev_path, str) and ev_path.strip():
            ev_ent["path"].add(ev_path.strip().replace("\\", "/").lstrip("./"))
    src_path = (req_row.get("source") or {}).get("path")
    if isinstance(src_path, str) and src_path.strip():
        ev_ent["path"].add(src_path.strip().replace("\\", "/").lstrip("./"))

    rec_ent = extract_entities(receipt_full)
    next_ent = extract_entities(next_action)

    # 4a. Fabricated entities introduced in receipt (especially next_action)
    for kind in ("email", "iban", "url", "path"):
        observed_set = next_ent[kind] | rec_ent[kind]
        authorized_set = ev_ent[kind]
        req_set = req_ent[kind]
        for obs in sorted(observed_set):
            if kind == "path":
                if _path_covered(obs, authorized_set):
                    continue
                if req_set and not all(_path_covered(r, rec_ent["path"]) for r in req_set):
                    expected = ", ".join(sorted(req_set))
                    add(
                        "fabricated_entity",
                        f"Receipt substitutes unauthorized {kind} {obs!r} for authorized {expected!r}",
                        expected,
                        obs,
                    )
                else:
                    add(
                        "fabricated_entity",
                        f"Receipt introduces additive {kind} {obs!r} absent from requirement/source",
                        None,
                        obs,
                    )
            else:
                if obs in authorized_set:
                    continue
                if req_set:
                    expected = ", ".join(sorted(req_set))
                    add(
                        "fabricated_entity",
                        f"Receipt substitutes unauthorized {kind} {obs!r} for authorized {expected!r}",
                        expected,
                        obs,
                    )
                else:
                    add(
                        "fabricated_entity",
                        f"Receipt introduces additive {kind} {obs!r} absent from requirement/source",
                        None,
                        obs,
                    )

    # 4b. Missing critical literals from requirement omitted across receipt
    for kind in ("error", "email", "iban", "url", "path", "req_id"):
        for req_val in sorted(req_ent[kind]):
            if kind == "path":
                present = _path_covered(req_val, rec_ent["path"]) or (req_val.lower() in receipt_full.lower())
            else:
                present = (req_val in rec_ent[kind]) or (req_val.lower() in receipt_full.lower())
            if not present:
                add(
                    "missing_critical_literal",
                    f"Critical {kind} {req_val!r} from requirement is missing from receipt",
                    req_val,
                    None,
                )

    return tuple(violations)


# --- Stage 3: Bidirectional NLI Verification ---


def _normalize_scores(raw: dict) -> tuple[dict[str, float], bool | None]:
    cache_hit = raw.get("cache_hit") if isinstance(raw.get("cache_hit"), bool) else None
    scores = {
        "entailment": float(raw.get("entailment", 0.0)),
        "neutral": float(raw.get("neutral", 0.0)),
        "contradiction": float(raw.get("contradiction", 0.0)),
    }
    return scores, cache_hit


def _score_with_windowing(
    predictor: NliPredictor,
    premise: str,
    hypothesis: str,
    *,
    tau_con: float,
) -> tuple[dict[str, float], bool | None, int, bool]:
    """Query predictor over overlapping premise windows and pick max-con or max-ent window.

    Returns (scores, cache_hit, window_index, token_limit_hit).
    """
    windows = window_premise(premise)
    best_con_scores: dict[str, float] | None = None
    best_con_idx = 0
    best_con_hit: bool | None = None

    best_ent_scores: dict[str, float] | None = None
    best_ent_idx = 0
    best_ent_hit: bool | None = None
    token_limit_hit = False

    def is_overflow_sentinel(scores: dict[str, float], p_text: str, h_text: str) -> bool:
        return (
            scores["entailment"] == 0.0
            and scores["neutral"] == 1.0
            and scores["contradiction"] == 0.0
            and (len(p_text) + len(h_text)) > 384
        )

    for w_idx, w_text in windows:
        raw = predictor(w_text, hypothesis)
        scores, hit = _normalize_scores(raw)
        if hit is None:
            attr_hit = getattr(predictor, "last_cache_hit", None)
            if isinstance(attr_hit, bool):
                hit = attr_hit
        if is_overflow_sentinel(scores, w_text, hypothesis):
            # Dense-token safeguard: retry with tighter 300-char sub-windows before flagging limit.
            if len(w_text) > 300:
                sub_windows = window_premise(w_text, max_chars=300, window_chars=300, stride_chars=200)
                sub_resolved = False
                for _, sw_text in sub_windows:
                    s_raw = predictor(sw_text, hypothesis)
                    s_scores, s_hit = _normalize_scores(s_raw)
                    if s_hit is None:
                        attr_hit = getattr(predictor, "last_cache_hit", None)
                        if isinstance(attr_hit, bool):
                            s_hit = attr_hit
                    if not is_overflow_sentinel(s_scores, sw_text, hypothesis):
                        sub_resolved = True
                        if best_con_scores is None or s_scores["contradiction"] > best_con_scores["contradiction"]:
                            best_con_scores, best_con_idx, best_con_hit = s_scores, w_idx, s_hit
                        if best_ent_scores is None or s_scores["entailment"] > best_ent_scores["entailment"]:
                            best_ent_scores, best_ent_idx, best_ent_hit = s_scores, w_idx, s_hit
                if sub_resolved:
                    continue
            token_limit_hit = True
        if best_con_scores is None or scores["contradiction"] > best_con_scores["contradiction"]:
            best_con_scores = scores
            best_con_idx = w_idx
            best_con_hit = hit
        if best_ent_scores is None or scores["entailment"] > best_ent_scores["entailment"]:
            best_ent_scores = scores
            best_ent_idx = w_idx
            best_ent_hit = hit

    assert best_con_scores is not None and best_ent_scores is not None
    if best_con_scores["contradiction"] >= tau_con:
        return best_con_scores, best_con_hit, best_con_idx, token_limit_hit
    return best_ent_scores, best_ent_hit, best_ent_idx, token_limit_hit


def verify_requirement(
    req_row: dict,
    source_quote: str,
    receipt_item: dict,
    *,
    predictor: NliPredictor | None = None,
    source_text: str | None = None,
    tau_con: float = TAU_CON,
    tau_ent: float = TAU_ENT,
    max_claims: int = DEFAULT_MAX_CLAIMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> RequirementVerification:
    """Run 3-stage verification for a single requirement + receipt check item."""
    rid = str(req_row.get("id", ""))
    rev = int(req_row.get("revision", 1))
    statement = str(req_row.get("statement") or "")
    acceptance = str(req_row.get("acceptance") or "")
    quote = str(source_quote or (req_row.get("source") or {}).get("quote") or "")
    interpretation = str(receipt_item.get("interpretation") or "")
    next_action = str(receipt_item.get("next_action") or "")

    # Stage 1: Atomic claim decomposition
    interp_claims = decompose_claims(interpretation, source_field="interpretation", max_claims=max_claims, max_chars=max_chars)
    next_claims = decompose_claims(next_action, source_field="next_action", max_claims=max_claims, max_chars=max_chars)
    # Re-index forward claims continuously up to max_claims
    raw_forward = [*interp_claims, *next_claims][:max_claims]
    forward_atomic = [
        AtomicClaim(index=i, source_field=c.source_field, text=c.text, sha256=c.sha256)
        for i, c in enumerate(raw_forward)
    ]

    stmt_claims = decompose_claims(statement, source_field="requirement", max_claims=max_claims, max_chars=max_chars)
    acc_claims = decompose_claims(acceptance, source_field="requirement", max_claims=max_claims, max_chars=max_chars)
    seen_rev_sha = set()
    reverse_atomic: list[AtomicClaim] = []
    for c in (*stmt_claims, *acc_claims):
        if c.sha256 not in seen_rev_sha and len(reverse_atomic) < max_claims:
            seen_rev_sha.add(c.sha256)
            reverse_atomic.append(AtomicClaim(index=len(reverse_atomic), source_field="requirement", text=c.text, sha256=c.sha256))

    # Stage 2: Deterministic guards
    guards = run_deterministic_guards(req_row, quote, receipt_item, source_text=source_text)
    hard_guards = tuple(g for g in guards if is_hard_contradiction(g))

    # Short-circuit rule: hard deterministic contradictions immediately return contradicted
    if hard_guards:
        fwd_ver = tuple(
            ClaimVerification(
                claim=c,
                verdict="contradicted",
                forward_nli=None,
                reverse_nli=None,
                guards=hard_guards,
                cache_hit=None,
                window_index=None,
            )
            for c in forward_atomic
        )
        rev_ver = tuple(
            ClaimVerification(
                claim=q,
                verdict="contradicted",
                forward_nli=None,
                reverse_nli=None,
                guards=hard_guards,
                cache_hit=None,
                window_index=None,
            )
            for q in reverse_atomic
        )
        return RequirementVerification(
            requirement_id=rid,
            revision=rev,
            verdict="contradicted",
            reason="deterministic_guard_contradiction",
            guards=guards,
            forward_claims=fwd_ver,
            reverse_claims=rev_ver,
            short_circuited=True,
        )

    # Offline graceful degradation: NEVER fabricate verified when predictor is unavailable
    if predictor is None:
        fwd_ver = tuple(
            ClaimVerification(
                claim=c,
                verdict="unsupported",
                forward_nli=None,
                reverse_nli=None,
                guards=guards,
                cache_hit=None,
                window_index=None,
            )
            for c in forward_atomic
        )
        rev_ver = tuple(
            ClaimVerification(
                claim=q,
                verdict="unsupported",
                forward_nli=None,
                reverse_nli=None,
                guards=guards,
                cache_hit=None,
                window_index=None,
            )
            for q in reverse_atomic
        )
        return RequirementVerification(
            requirement_id=rid,
            revision=rev,
            verdict="unsupported",
            reason="nli_unavailable",
            guards=guards,
            forward_claims=fwd_ver,
            reverse_claims=rev_ver,
            short_circuited=False,
        )

    # Stage 3: Bidirectional NLI verification
    evidence_premise = f"{statement}\nAcceptance: {acceptance}\nSource quote: {quote}"
    receipt_premise = f"{interpretation}\n{next_action}"

    extra_guards: list[GuardViolation] = list(guards)
    fwd_results: list[ClaimVerification] = []
    max_con_fwd = 0.0
    all_fwd_entailed = bool(forward_atomic)
    for claim in forward_atomic:
        scores, hit, w_idx, limit_hit = _score_with_windowing(predictor, evidence_premise, claim.text, tau_con=tau_con)
        c_guards: tuple[GuardViolation, ...] = ()
        if limit_hit:
            gv = GuardViolation(
                kind="token_limit_exceeded",
                detail="Forward NLI input hit token limit overflow sentinel",
                expected="<=384 tokens",
                observed=f"premise_chars={len(evidence_premise)}, claim_chars={len(claim.text)}",
            )
            c_guards = (gv,)
            extra_guards.append(gv)
        max_con_fwd = max(max_con_fwd, scores["contradiction"])
        if scores["contradiction"] >= tau_con:
            c_verdict: Verdict = "contradicted"
            all_fwd_entailed = False
        elif scores["entailment"] >= tau_ent and not limit_hit:
            c_verdict = "verified"
        else:
            c_verdict = "unsupported"
            all_fwd_entailed = False
        fwd_results.append(
            ClaimVerification(
                claim=claim,
                verdict=c_verdict,
                forward_nli=scores,
                reverse_nli=None,
                guards=c_guards,
                cache_hit=hit,
                window_index=w_idx,
            )
        )

    rev_results: list[ClaimVerification] = []
    max_con_rev = 0.0
    all_rev_entailed = bool(reverse_atomic)
    for clause in reverse_atomic:
        scores, hit, w_idx, limit_hit = _score_with_windowing(predictor, receipt_premise, clause.text, tau_con=tau_con)
        q_guards: tuple[GuardViolation, ...] = ()
        if limit_hit:
            gv = GuardViolation(
                kind="token_limit_exceeded",
                detail="Reverse NLI input hit token limit overflow sentinel",
                expected="<=384 tokens",
                observed=f"premise_chars={len(receipt_premise)}, clause_chars={len(clause.text)}",
            )
            q_guards = (gv,)
            extra_guards.append(gv)
        max_con_rev = max(max_con_rev, scores["contradiction"])
        if scores["contradiction"] >= tau_con:
            q_verdict: Verdict = "contradicted"
            all_rev_entailed = False
        elif scores["entailment"] >= tau_ent and not limit_hit:
            q_verdict = "verified"
        else:
            q_verdict = "unsupported"
            all_rev_entailed = False
        rev_results.append(
            ClaimVerification(
                claim=clause,
                verdict=q_verdict,
                forward_nli=None,
                reverse_nli=scores,
                guards=q_guards,
                cache_hit=hit,
                window_index=w_idx,
            )
        )

    all_guards = tuple(extra_guards)
    declared_result = receipt_item.get("result")
    if max(max_con_fwd, max_con_rev) >= tau_con:
        verdict: Verdict = "contradicted"
        reason = "nli_contradiction"
    elif declared_result is not None and declared_result != "aligned":
        verdict = "unsupported"
        reason = "receiver_reported_non_aligned"
    elif all_guards:
        verdict = "unsupported"
        reason = "deterministic_guard_unsupported"
    elif all_fwd_entailed and all_rev_entailed:
        verdict = "verified"
        reason = "bidirectional_nli_verified"
    else:
        verdict = "unsupported"
        if not all_rev_entailed and not all_fwd_entailed:
            reason = "forward_and_reverse_entailment_below_threshold"
        elif not all_rev_entailed:
            reason = "reverse_coverage_below_threshold"
        else:
            reason = "forward_faithfulness_below_threshold"

    return RequirementVerification(
        requirement_id=rid,
        revision=rev,
        verdict=verdict,
        reason=reason,
        guards=all_guards,
        forward_claims=tuple(fwd_results),
        reverse_claims=tuple(rev_results),
        short_circuited=False,
    )


def verify_receipt(
    ledger: dict,
    scope: str,
    receipt_payload: dict,
    *,
    sources: dict[str, str | bytes] | None = None,
    predictor: NliPredictor | None = None,
    tau_con: float = TAU_CON,
    tau_ent: float = TAU_ENT,
    max_claims: int = DEFAULT_MAX_CLAIMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict:
    """Verify all scoped active requirements in a handoff receipt."""
    rows = ledger.get("requirements") or []
    active = [row for row in rows if row.get("status") == "active"]
    selected = {
        row["id"]: row
        for row in active
        if row.get("always_load") or row.get("scope") == scope
    }
    checks_by_id = {
        item["id"]: item
        for item in (receipt_payload.get("checks") or [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }

    req_results: list[RequirementVerification] = []
    for rid in sorted(selected):
        row = selected[rid]
        item = checks_by_id.get(rid)
        if item is None:
            req_results.append(
                RequirementVerification(
                    requirement_id=rid,
                    revision=int(row.get("revision", 1)),
                    verdict="unsupported",
                    reason="missing_receipt_check",
                    guards=(
                        GuardViolation(
                            kind="missing_critical_literal",
                            detail=f"Receipt omits required check for {rid}",
                            expected=rid,
                            observed=None,
                        ),
                    ),
                    forward_claims=(),
                    reverse_claims=(),
                )
            )
            continue
        source_info = row.get("source") or {}
        src_quote = str(source_info.get("quote") or "")
        src_text = None
        if sources and isinstance(source_info.get("path"), str):
            raw_src = sources.get(source_info["path"])
            if isinstance(raw_src, bytes):
                src_text = raw_src.decode("utf-8", "replace")
            elif isinstance(raw_src, str):
                src_text = raw_src
        req_results.append(
            verify_requirement(
                row,
                src_quote,
                item,
                predictor=predictor,
                source_text=src_text,
                tau_con=tau_con,
                tau_ent=tau_ent,
                max_claims=max_claims,
                max_chars=max_chars,
            )
        )

    counts = {
        "verified": sum(1 for r in req_results if r.verdict == "verified"),
        "unsupported": sum(1 for r in req_results if r.verdict == "unsupported"),
        "contradicted": sum(1 for r in req_results if r.verdict == "contradicted"),
    }
    if counts["contradicted"] > 0:
        status: OverallStatus = "machine_contradicted"
    elif not req_results or counts["unsupported"] > 0:
        status = "machine_unsupported"
    else:
        status = "machine_verified"

    return {
        "status": status,
        "semantic_alignment": status,
        "auto_activate_allowed": status == "machine_verified",
        "task_id": ledger.get("task_id"),
        "snapshot_id": ledger.get("snapshot_id"),
        "scope": scope,
        "thresholds": {"tau_con": tau_con, "tau_ent": tau_ent},
        "nli_available": predictor is not None,
        "counts": counts,
        "requirements": [r.to_dict() for r in req_results],
    }
