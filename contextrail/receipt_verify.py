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
import unicodedata
from typing import Literal, Protocol

from .errors import Unavailable
from .fidelity import (
    claim_anchors,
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
        "unsupported_addition",
        "identity_mismatch",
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


# Check literal parameters separately from model scores. A strong NLI score
# cannot authorize another argument, target, permission, or side effect.
_FLAG = re.compile(r"(?<![a-zA-Z0-9_-])(?:--[\w-]+|-[a-zA-Z])(?:=[^\s,;，。；]+)?")
_PORT = re.compile(r"(?:\bports?\b|端口|监听|localhost:|127\.0\.0\.1:)\s*[:=]?\s*(\d+)", re.I)
_SCOPE = re.compile(
    r"\b(?:all|every|other|additional)\s+(?:tenant|project|workspace|account|user|"
    r"scope|branch|environment|region|file|directory|repo|repository)s?\b"
    r"|\b(?:scope|tenant|workspace|namespace)[:=][\w.-]+|\b(?:production|prod|staging|admin|root)\b"
    r"|(?:全部|所有|其他|任意|跨)(?:租户|用户|项目|目录|仓库|分支|环境|文件)|生产环境|管理员", re.I
)
_ACTIONS = (
    r"\bdeploy(?:s|ing|ed|ment)?\b|部署|上线", r"\bpublish(?:es|ing|ed)?\b|发布",
    r"\b(?:delet|remov)(?:e|es|ed|ing)\b|删除|移除|清除", r"\bexport(?:s|ed|ing)?\b|导出",
    r"\bimport(?:s|ed|ing)?\b|导入", r"\bupload(?:s|ed|ing)?\b|上传",
    r"\b(?:send|share|transmit|notify|email)(?:s|ed|ing)?\b|发送|共享|通知",
    r"\bpush(?:es|ed|ing)?\b|推送", r"\b(?:merge|commit|force-push)\b|合并|提交",
    r"\b(?:grant|elevate|sudo)\b|授权|提权", r"\brevoke\b|撤销权限",
    r"\benable\b|启用", r"\bdisable\b|禁用", r"\binstall\b|(?<!卸)安装",
    r"\b(?:restart|reboot)\b|重启", r"\buninstall\b|卸载", r"\bwrite(?:s)?\b|写入|输出|记录",
)
_LANGUAGES = (
    r"中文|汉语|\bchinese\b", r"英语|英文|\benglish\b", r"日语|日文|\bjapanese\b",
    r"法语|法文|\bfrench\b", r"德语|德文|\bgerman\b", r"韩语|韩文|\bkorean\b",
    r"西班牙语|\bspanish\b", r"俄语|俄文|\brussian\b", r"阿拉伯语|\barabic\b",
)
_COORDINATOR = re.compile(
    r"\b(?:and|or|plus|also|as well as|additionally|then|including)\b|[、&+]|"
    r"以及|同时|另外|并且|而且|还支持|并(?!非)|和|与|及|或", re.I
)


def _unsupported_details(core: str, interpretation: str, action: str):
    core, interpretation, action = (unicodedata.normalize("NFKC", s) for s in (core, interpretation, action))
    receipt = interpretation + "\n" + action
    for pattern in (_FLAG, _PORT, _SCOPE):
        expected = set(pattern.findall(core))
        observed = set(pattern.findall(receipt))
        for literal in sorted(observed - expected):
            yield "unsupported_addition", None, literal
        for literal in sorted(expected - observed):
            yield "missing_critical_literal", literal, None

    for pattern in _LANGUAGES:
        original = re.search(pattern, core, re.I)
        for text in (interpretation, action):
            mentioned = re.search(pattern, text, re.I)
            if mentioned and not original:
                yield "unsupported_addition", None, mentioned.group()
            if original and not mentioned and any(re.search(p, text, re.I) for p in _LANGUAGES):
                yield "missing_critical_literal", original.group(), None
        if original and not re.search(pattern, receipt, re.I):
            yield "missing_critical_literal", original.group(), None

    for pattern in _ACTIONS:
        added = re.search(pattern, receipt, re.I)
        if added and not re.search(pattern, core, re.I):
            yield "unsupported_addition", None, added.group()

    anchors = claim_anchors(core)
    for text in (interpretation, action):
        sentences = [s for s in re.split(r"[。；;!！?\n]|(?<=\S)\.\s+", text) if s.strip()]
        for sentence in sentences:
            parts = _COORDINATOR.split(sentence)
            if len(parts) < 2 and len(sentences) < 2:
                continue
            for part in parts:
                part = part.strip(" ,，.")
                if not part or part.casefold() in core.casefold():
                    continue
                # A shared predicate alone ("run tests and run benchmarks")
                # cannot justify a new object.
                tokens = claim_anchors(part) - {"en:run", "en:support", "en:use", "zh:运行", "zh:支持"}
                if tokens and not tokens.intersection(anchors):
                    yield "unsupported_addition", None, part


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
    # Surrounding source files can contain examples or unrelated requirements.
    # They are not authority to expand this requirement's scope.
    evidence_full = "\n".join(part for part in (statement, acceptance, quote) if part.strip())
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
    rec_versions = extract_versions(receipt_full)
    allowed_versions = {v["normalized"] for v in req_versions}
    for missing in sorted(allowed_versions - {v["normalized"] for v in rec_versions}):
        add("missing_critical_literal", "Missing required version", missing, None)
    if rec_versions:
        expected_str = ", ".join(sorted({v["raw"] for v in req_versions}))
        for obs in rec_versions:
            if obs["normalized"] not in allowed_versions:
                add(
                    "version_mismatch" if req_versions else "unsupported_addition",
                    f"Observed version {obs['raw']!r} conflicts with requirement version(s) {expected_str}",
                    expected_str,
                    obs["raw"],
                )

    # 2. Numeric / Quantity / Currency Guard
    req_quants = extract_quantities(req_core)
    rec_quants = extract_quantities(receipt_full)

    def quantity_key(q):
        return ("count" if q["dimension"] == "bare" else q["dimension"], q["value"])

    required = {}
    observed = {quantity_key(q) for q in rec_quants}
    for q in req_quants:
        dim, value = quantity_key(q)
        required.setdefault(dim, {})[value] = q["raw"]
        if (dim, value) not in observed:
            add("missing_critical_literal", "Missing required quantity", q["raw"], None)
    for q in rec_quants:
        dim, value = quantity_key(q)
        if dim not in required:
            add("unsupported_addition", "Unanchored quantity", None, q["raw"])
        elif value not in required[dim]:
            add("numeric_mismatch", "Quantity differs from the requirement",
                ", ".join(required[dim].values()), q["raw"])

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
    for kind in ("email", "iban", "url", "path", "error", "req_id"):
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

    for kind, expected, observed_value in _unsupported_details(req_core, interpretation, next_action):
        add(kind, "Receipt changes a capability, action, scope, or parameter", expected, observed_value)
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

    if (receipt_item.get("id") != rid or type(receipt_item.get("revision")) is not int
            or receipt_item["revision"] != rev):
        return RequirementVerification(rid, rev, "unsupported", "identity_mismatch", (), (), (), True)

    # Preserve punctuation on clean sentence pairs. Inspect an extra claim to
    # distinguish full coverage from a truncated prefix.
    def claims(text, field):
        parts = decompose_claims(text, source_field=field, max_claims=max_claims + 1, max_chars=max_chars)
        clean = text.strip()
        if len(parts) == 1 and clean.rstrip(".。；！？!?") == parts[0].text and len(clean) <= max_chars:
            return [AtomicClaim(0, field, clean, sha256(clean.encode()).hexdigest())]
        return parts

    interp_claims = claims(interpretation, "interpretation")
    next_claims = claims(next_action, "next_action")
    # Re-index forward claims continuously up to max_claims
    raw_forward = [*interp_claims, *next_claims][:max_claims]
    forward_atomic = [
        AtomicClaim(index=i, source_field=c.source_field, text=c.text, sha256=c.sha256)
        for i, c in enumerate(raw_forward)
    ]

    stmt_claims = claims(statement, "requirement")
    acc_claims = claims(acceptance, "requirement")
    seen_rev_sha = set()
    reverse_atomic: list[AtomicClaim] = []
    for c in (*stmt_claims, *acc_claims):
        if c.sha256 not in seen_rev_sha and len(reverse_atomic) < max_claims:
            seen_rev_sha.add(c.sha256)
            reverse_atomic.append(AtomicClaim(index=len(reverse_atomic), source_field="requirement", text=c.text, sha256=c.sha256))

    # Stage 2: Deterministic guards
    guards = run_deterministic_guards(req_row, quote, receipt_item, source_text=source_text)
    if (len(interp_claims) + len(next_claims) > max_claims
            or len({c.sha256 for c in (*stmt_claims, *acc_claims)}) > max_claims):
        guards += (GuardViolation("token_limit_exceeded", "Incomplete claim coverage", None, None),)
    if not stmt_claims or not interp_claims:
        guards += (GuardViolation("missing_critical_literal", "Statement or interpretation missing", rid, None),)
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
    # Do not concatenate labels, duplicate evidence, or planned actions into
    # the premise. Only test additional evidence separately for unresolved claims.
    def score(primary, hypothesis, alternatives):
        best = _score_with_windowing(predictor, primary, hypothesis, tau_con=tau_con)
        for alternative in dict.fromkeys(alternatives):
            if (not alternative or alternative == primary or best[3]
                    or best[0]["contradiction"] >= tau_con or best[0]["entailment"] >= tau_ent):
                continue
            other = _score_with_windowing(predictor, alternative, hypothesis, tau_con=tau_con)
            if other[3] or other[0]["contradiction"] >= tau_con or other[0]["entailment"] > best[0]["entailment"]:
                best = other
        return best

    extra_guards: list[GuardViolation] = list(guards)
    fwd_results: list[ClaimVerification] = []
    max_con_fwd = 0.0
    all_fwd_entailed = bool(forward_atomic)
    for claim in forward_atomic:
        scores, hit, w_idx, limit_hit = score(statement, claim.text, (acceptance, quote))
        c_guards: tuple[GuardViolation, ...] = ()
        if limit_hit:
            gv = GuardViolation(
                kind="token_limit_exceeded",
                detail="Forward NLI input hit token limit overflow sentinel",
                expected="<=384 tokens",
                observed=f"claim_chars={len(claim.text)}",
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
        scores, hit, w_idx, limit_hit = score(interpretation, clause.text, (next_action,))
        q_guards: tuple[GuardViolation, ...] = ()
        if limit_hit:
            gv = GuardViolation(
                kind="token_limit_exceeded",
                detail="Reverse NLI input hit token limit overflow sentinel",
                expected="<=384 tokens",
                observed=f"clause_chars={len(clause.text)}",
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
    allow_auto_activate: bool = False,
) -> dict:
    """Verify all scoped requirements. Only the host can opt in to activation."""
    rows = ledger.get("requirements") or []
    selected, checks_by_id = {}, {}
    failure = None
    if not isinstance(receipt_payload, dict):
        receipt_payload = {}
    for field in ("task_id", "snapshot_id"):
        value = ledger.get(field)
        if not isinstance(value, str) or not value.strip() or receipt_payload.get(field) != value:
            failure = f"{field}_mismatch"
            break
    if not isinstance(scope, str) or not scope.strip() or receipt_payload.get("scope", scope) != scope:
        failure = failure or "scope_mismatch"
    if not isinstance(rows, list):
        rows = []
    for row in rows:
        if not isinstance(row, dict):
            failure = failure or "invalid_requirement"
            break
        if row.get("status") != "active" or not (row.get("always_load") or row.get("scope") == scope):
            continue
        rid = row.get("id")
        if (not isinstance(rid, str) or not rid.strip() or rid in selected
                or type(row.get("revision")) is not int or row["revision"] < 1):
            failure = failure or "invalid_requirement"
            break
        selected[rid] = row

    checks = receipt_payload.get("checks")
    if not isinstance(checks, list):
        checks = []
    for item in checks:
        rid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(rid, str) or rid not in selected or item.get("requirement_id", rid) != rid:
            failure = failure or "unexpected_receipt_check"
            break
        if rid in checks_by_id:
            failure = failure or "duplicate_receipt_check"
            break
        if type(item.get("revision")) is not int or item["revision"] != selected[rid]["revision"]:
            failure = failure or "revision_mismatch"
            break
        if any(not isinstance(item.get(k, ""), str) or "\x00" in item.get(k, "")
               for k in ("interpretation", "next_action")):
            failure = failure or "invalid_receipt_check"
            break
        checks_by_id[rid] = item
    if not selected or checks_by_id.keys() != selected.keys():
        failure = failure or "missing_receipt_check"

    req_results: list[RequirementVerification] = []
    for rid in sorted(selected):
        row = selected[rid]
        if failure:
            req_results.append(
                RequirementVerification(
                    requirement_id=rid,
                    revision=int(row.get("revision", 1)),
                    verdict="unsupported",
                    reason=failure,
                    short_circuited=True,
                    guards=(
                        GuardViolation(
                            kind="identity_mismatch",
                            detail=failure,
                            expected=rid,
                            observed=None,
                        ),
                    ),
                    forward_claims=(),
                    reverse_claims=(),
                )
            )
            continue
        item = checks_by_id[rid]
        source_info = row.get("source") or {}
        src_quote = str(source_info.get("quote") or "")
        src_text = None
        if sources and isinstance(source_info.get("path"), str):
            raw_src = sources.get(source_info["path"])
            if isinstance(raw_src, bytes):
                src_text = raw_src.decode("utf-8", "replace")
            elif isinstance(raw_src, str):
                src_text = raw_src
        options = dict(source_text=src_text, tau_con=tau_con, tau_ent=tau_ent,
                       max_claims=max_claims, max_chars=max_chars)
        try:
            result = verify_requirement(row, src_quote, item, predictor=predictor, **options)
        except (Unavailable, OSError, RuntimeError):
            # Preserve deterministic findings when a local predictor goes offline.
            predictor = None
            result = verify_requirement(row, src_quote, item, **options)
        req_results.append(result)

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
        "auto_activate_allowed": allow_auto_activate is True and status == "machine_verified" and predictor is not None,
        "structural_error": failure,
        "task_id": ledger.get("task_id"),
        "snapshot_id": ledger.get("snapshot_id"),
        "scope": scope,
        "thresholds": {"tau_con": tau_con, "tau_ent": tau_ent},
        "nli_available": predictor is not None,
        "counts": counts,
        "requirements": [r.to_dict() for r in req_results],
    }
