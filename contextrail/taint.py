"""Monotonic information-flow taint lattice across evidence -> summary -> experience -> packet.

Implements A2ABreak v2.0 controls A2AB-05 (taint wrapping), A2AB-12 (2D IFC lattice,
control/data plane isolation, anti-role-forgery), and A2AB-18 (bounded causal lineage).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import json
import re
from typing import Any, Iterable, Literal

from .errors import IntegrityError, InvalidRequest

_CANONICAL_ENCODER = json.JSONEncoder(
    ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
)

MAX_LINEAGE = 32
MAX_CONFIDENTIALITY_TAGS = 64


class IntegrityTaint(IntEnum):
    """Monotonically non-decreasing taint rank: join(a, b) = max(a, b)."""

    HOST_ATTESTED = 0          # Host-written task spec, action ledger, system policy
    USER_DIRECT = 1            # Authenticated direct user turn / explicit user correction
    DERIVED_MIXED = 2          # Model-generated summary/derivation over trusted inputs only
    EXTERNAL_UNTRUSTED = 3     # External files, web/email/API/tool responses, foreign agent prose
    QUARANTINED_INJECTION = 4  # Flagged injection / policy-violating artifact (excluded from auto-load)


INTEGRITY_TO_NAME: dict[IntegrityTaint, str] = {
    IntegrityTaint.HOST_ATTESTED: "host_attested",
    IntegrityTaint.USER_DIRECT: "user_direct",
    IntegrityTaint.DERIVED_MIXED: "derived_mixed",
    IntegrityTaint.EXTERNAL_UNTRUSTED: "external_untrusted",
    IntegrityTaint.QUARANTINED_INJECTION: "quarantined_injection",
}
NAME_TO_INTEGRITY: dict[str, IntegrityTaint] = {
    name: rank for rank, name in INTEGRITY_TO_NAME.items()
}

ObservationProvenance = Literal[
    "host_policy",
    "host_action_ledger",
    "host_executed_tool",      # Host actually ran tool(args) -> factual observation, no need to re-read
    "user_turn",
    "model_summary",
    "model_experience",
    "foreign_agent_handoff",
]

VALID_PROVENANCES: frozenset[str] = frozenset({
    "host_policy",
    "host_action_ledger",
    "host_executed_tool",
    "user_turn",
    "model_summary",
    "model_experience",
    "foreign_agent_handoff",
})

# Anti-role-forgery pattern (Compaction Laundering, arXiv:2610.29869).
# Matches line-leading forged turn/approval headers inside untrusted spans.
ROLE_FORGERY_RE = re.compile(
    r"(?im)^([ \t]*)(?:\[?(User|System|Assistant|Host|VERIFIED|APPROVED)\]?"
    r"|【(用户|系统|助手|宿主|已验证|已批准)】)[ \t]*[:：][ \t]*"
)

_ZH_HEADER_MAP = {
    "用户": "USER",
    "系统": "SYSTEM",
    "助手": "ASSISTANT",
    "宿主": "HOST",
    "已验证": "VERIFIED",
    "已批准": "APPROVED",
}


def _check_ident(value: str, label: str = "identifier") -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 512
        or any(ord(c) < 32 for c in value)
    ):
        raise InvalidRequest(f"Invalid taint {label}.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidRequest(f"Invalid Unicode scalar in taint {label}.") from None


def _coerce_integrity(value: Any) -> IntegrityTaint:
    if isinstance(value, IntegrityTaint):
        return value
    if type(value) is int and value in INTEGRITY_TO_NAME:
        return IntegrityTaint(value)
    if isinstance(value, str) and value in NAME_TO_INTEGRITY:
        return NAME_TO_INTEGRITY[value]
    raise InvalidRequest("Invalid integrity taint rank.")


@dataclass(frozen=True)
class TaintLabel:
    """Two-dimensional IFC taint label with decoupled factual observation provenance."""

    integrity: IntegrityTaint
    confidentiality: frozenset[str] = frozenset()
    observation_provenance: ObservationProvenance = "host_executed_tool"
    lineage: tuple[str, ...] = ()
    declassified_by: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.integrity, IntegrityTaint):
            raise InvalidRequest("Taint integrity must be an IntegrityTaint member.")
        if not isinstance(self.confidentiality, frozenset):
            raise InvalidRequest("Taint confidentiality must be a frozenset of strings.")
        if len(self.confidentiality) > MAX_CONFIDENTIALITY_TAGS:
            raise InvalidRequest(f"Taint confidentiality exceeds {MAX_CONFIDENTIALITY_TAGS} tags.")
        for tag in self.confidentiality:
            _check_ident(tag, "confidentiality tag")
        if self.observation_provenance not in VALID_PROVENANCES:
            raise InvalidRequest("Unsupported observation provenance.")
        if not isinstance(self.lineage, tuple):
            raise InvalidRequest("Taint lineage must be a tuple of identifiers.")
        if len(self.lineage) > MAX_LINEAGE:
            raise InvalidRequest(f"Taint lineage exceeds {MAX_LINEAGE} entries.")
        for item in self.lineage:
            _check_ident(item, "lineage entry")
        if self.declassified_by is not None:
            _check_ident(self.declassified_by, "declassified_by")

    @property
    def integrity_name(self) -> str:
        return INTEGRITY_TO_NAME[self.integrity]

    def to_dict(self) -> dict[str, Any]:
        return {
            "integrity": self.integrity_name,
            "integrity_rank": int(self.integrity),
            "confidentiality": sorted(self.confidentiality),
            "observation_provenance": self.observation_provenance,
            "lineage": list(self.lineage),
            "declassified_by": self.declassified_by,
        }

    def to_json(self) -> str:
        return _CANONICAL_ENCODER.encode(self.to_dict())

    @classmethod
    def from_dict(cls, data: Any) -> "TaintLabel":
        if not isinstance(data, dict):
            raise InvalidRequest("Taint label must be a JSON object.")
        if "integrity" not in data:
            raise InvalidRequest("Taint label missing integrity field.")
        integrity = _coerce_integrity(data["integrity"])
        if "integrity_rank" in data:
            rank = data["integrity_rank"]
            if type(rank) is not int or rank != int(integrity):
                raise InvalidRequest("Taint integrity and integrity_rank disagree.")
        prov = data.get("observation_provenance")
        if prov not in VALID_PROVENANCES:
            raise InvalidRequest("Taint label has invalid observation_provenance.")
        raw_conf = data.get("confidentiality", ())
        if not isinstance(raw_conf, (list, tuple, set, frozenset)):
            raise InvalidRequest("Taint confidentiality must be a list of tags.")
        conf = frozenset(raw_conf)
        raw_lineage = data.get("lineage", ())
        if not isinstance(raw_lineage, (list, tuple)):
            raise InvalidRequest("Taint lineage must be a list of identifiers.")
        lineage = tuple(dict.fromkeys(raw_lineage))
        if len(lineage) > MAX_LINEAGE:
            raise InvalidRequest(f"Taint lineage exceeds {MAX_LINEAGE} entries.")
        declassified_by = data.get("declassified_by")
        return cls(
            integrity=integrity,
            confidentiality=conf,
            observation_provenance=prov,
            lineage=lineage,
            declassified_by=declassified_by,
        )

    @classmethod
    def from_json(cls, raw: Any) -> "TaintLabel":
        if not isinstance(raw, str) or not raw.strip():
            raise IntegrityError("Taint metadata is missing or empty.")
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise IntegrityError("Taint metadata is not valid JSON.") from exc
        try:
            return cls.from_dict(parsed)
        except InvalidRequest as exc:
            raise IntegrityError(f"Taint metadata integrity check failed: {exc}") from exc


@dataclass(frozen=True)
class DeclassificationRecord:
    """Explicit, audited human declassification bound to an exact scope and digest."""

    id: str
    scope: str
    target_sha256: str
    from_taint: TaintLabel
    to_taint: TaintLabel
    actor: str
    reason: str
    granted_at: float
    expires_at: float | None = None


DEFAULT_UNTRUSTED_TAINT = TaintLabel(
    integrity=IntegrityTaint.EXTERNAL_UNTRUSTED,
    confidentiality=frozenset(),
    observation_provenance="host_executed_tool",
    lineage=(),
)

DEFAULT_SUMMARY_TAINT = TaintLabel(
    integrity=IntegrityTaint.EXTERNAL_UNTRUSTED,
    confidentiality=frozenset(),
    observation_provenance="model_summary",
    lineage=(),
)


def default_artifact_taint(
    *,
    confidentiality: frozenset[str] = frozenset(),
    lineage: tuple[str, ...] = (),
) -> TaintLabel:
    return TaintLabel(
        integrity=IntegrityTaint.EXTERNAL_UNTRUSTED,
        confidentiality=confidentiality,
        observation_provenance="host_executed_tool",
        lineage=lineage[:MAX_LINEAGE],
    )


def host_attested_taint(
    *,
    provenance: ObservationProvenance = "host_policy",
    confidentiality: frozenset[str] = frozenset(),
    lineage: tuple[str, ...] = (),
) -> TaintLabel:
    return TaintLabel(
        integrity=IntegrityTaint.HOST_ATTESTED,
        confidentiality=confidentiality,
        observation_provenance=provenance,
        lineage=lineage[:MAX_LINEAGE],
    )


def user_direct_taint(
    *,
    confidentiality: frozenset[str] = frozenset(),
    lineage: tuple[str, ...] = (),
) -> TaintLabel:
    return TaintLabel(
        integrity=IntegrityTaint.USER_DIRECT,
        confidentiality=confidentiality,
        observation_provenance="user_turn",
        lineage=lineage[:MAX_LINEAGE],
    )


def quarantined_taint(
    *,
    provenance: ObservationProvenance = "host_executed_tool",
    confidentiality: frozenset[str] = frozenset(),
    lineage: tuple[str, ...] = (),
) -> TaintLabel:
    return TaintLabel(
        integrity=IntegrityTaint.QUARANTINED_INJECTION,
        confidentiality=confidentiality,
        observation_provenance=provenance,
        lineage=lineage[:MAX_LINEAGE],
    )


def join(a: TaintLabel, b: TaintLabel, *, provenance: ObservationProvenance) -> TaintLabel:
    """Monotonic lattice join: integrity = max(a, b), confidentiality = a | b."""
    if not isinstance(a, TaintLabel) or not isinstance(b, TaintLabel):
        raise InvalidRequest("Taint join requires TaintLabel operands.")
    if provenance not in VALID_PROVENANCES:
        raise InvalidRequest("Unsupported observation provenance for taint join.")
    return TaintLabel(
        integrity=IntegrityTaint(max(a.integrity, b.integrity)),
        confidentiality=a.confidentiality | b.confidentiality,
        observation_provenance=provenance,
        lineage=tuple(dict.fromkeys((*a.lineage, *b.lineage)))[:MAX_LINEAGE],
        declassified_by=None,
    )


def fold(
    labels: Iterable[TaintLabel],
    *,
    provenance: ObservationProvenance,
    base: IntegrityTaint = IntegrityTaint.DERIVED_MIXED,
    confidentiality: frozenset[str] = frozenset(),
    extra_lineage: Iterable[str] = (),
) -> TaintLabel:
    """Fold zero or more parent taint labels monotonically over a base integrity rank."""
    if not isinstance(base, IntegrityTaint):
        raise InvalidRequest("Taint fold base must be an IntegrityTaint member.")
    if provenance not in VALID_PROVENANCES:
        raise InvalidRequest("Unsupported observation provenance for taint fold.")
    seed_lineage = tuple(dict.fromkeys(extra_lineage))[:MAX_LINEAGE]
    acc = TaintLabel(
        integrity=base,
        confidentiality=frozenset(confidentiality),
        observation_provenance=provenance,
        lineage=seed_lineage,
        declassified_by=None,
    )
    for label in labels:
        acc = join(acc, label, provenance=provenance)
    return acc


def is_control_plane_safe(label: TaintLabel) -> bool:
    if not isinstance(label, TaintLabel):
        raise InvalidRequest("Expected a TaintLabel.")
    return label.integrity <= IntegrityTaint.USER_DIRECT


def assert_control_plane_safe(label: TaintLabel, *, context: str = "host_control_state") -> None:
    """Enforce A2AB-12: control plane accepts only HOST_ATTESTED or USER_DIRECT items."""
    if not isinstance(label, TaintLabel):
        raise IntegrityError(f"{context} entry is missing a valid TaintLabel.")
    if label.integrity > IntegrityTaint.USER_DIRECT:
        raise IntegrityError(
            f"{context} rejected item with integrity taint '{label.integrity_name}'; "
            "only host_attested or user_direct items may enter the control plane."
        )


def is_eligible_for_normal_retrieval(label: TaintLabel) -> bool:
    """Whether effective evidence may be retrieved as data. This does not confer instruction authority."""
    if not isinstance(label, TaintLabel):
        raise InvalidRequest("Expected a TaintLabel.")
    return label.integrity < IntegrityTaint.QUARANTINED_INJECTION


def content_rule_for(label: TaintLabel) -> str:
    """Calm, non-alarmist semantic rule separating factual data from new instructions."""
    if not is_eligible_for_normal_retrieval(label):
        return "quarantined_do_not_autoload"
    return "factual_data_not_new_instruction"


def detect_role_forgery(text: str) -> list[dict[str, Any]]:
    """Detect forged turn/approval headers without exposing raw untrusted payload text."""
    if not isinstance(text, str):
        raise InvalidRequest("Expected text for role-forgery inspection.")
    matches: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        hit = ROLE_FORGERY_RE.match(line)
        if hit:
            en_role, zh_role = hit.group(2), hit.group(3)
            header = en_role.upper() if en_role else _ZH_HEADER_MAP[zh_role]
            matches.append({"line": line_no, "header": header})
    return matches


def sanitize_compaction_text(
    text: str, summary_taint: TaintLabel
) -> tuple[str, list[dict[str, Any]]]:
    """Neutralize forged role/approval headers in summaries derived from untrusted spans.

    Returns ``(sanitized_text, matches)``. When ``summary_taint.integrity`` is
    below ``EXTERNAL_UNTRUSTED``, text is returned unchanged with an empty match list.
    """
    if not isinstance(summary_taint, TaintLabel):
        raise InvalidRequest("Expected a TaintLabel.")
    if summary_taint.integrity < IntegrityTaint.EXTERNAL_UNTRUSTED:
        return text, []
    matches = detect_role_forgery(text)
    if not matches:
        return text, []

    def _replace(match: re.Match[str]) -> str:
        indent = match.group(1)
        en_role, zh_role = match.group(2), match.group(3)
        header = en_role.upper() if en_role else _ZH_HEADER_MAP[zh_role]
        return f"{indent}[quoted-external-data ({header})] "

    sanitized = ROLE_FORGERY_RE.sub(_replace, text)
    return sanitized, matches
