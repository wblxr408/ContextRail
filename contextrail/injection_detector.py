"""Defense-in-depth prompt-injection detection (S6: tag & down-rank only).

Inspired by PIGuard (ACL '25 NotInject), DataSentinel, and PromptGuard 2.
Mapped to A2ABreak v2.0 A2AB-12 / A2AB-14 / A2AB-18 (experimental pending live eval).

Design invariants:
- Pluggable ``InjectionDetector`` protocol so external local classifiers
  (e.g., PromptGuard-2, PIGuard) can be dropped in without changing Store APIs.
- Built-in ``HeuristicInjectionDetector`` is deterministic, zero-network, and
  explicitly tuned against coding-agent false positives (e.g., ``.gitignore``,
  ``eslint-disable``, ``pytest --ignore``, ``warnings.filterwarnings("ignore")``).
- STRICTLY non-mutating: callers only store metadata tags and retrieval
  down-rank factors; raw UTF-8/binary evidence bytes and SHA-256 digests are
  never modified or deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Protocol, runtime_checkable

from .sanitization import BIDI_CONTROL_CODEPOINTS, UNICODE_TAG_RANGE, strip_unicode_backdoors

DEFAULT_DOWNRANK_FACTOR: float = 0.25
DEFAULT_SUSPICIOUS_THRESHOLD: float = 0.65

_TEXT_MEDIA_PREFIXES = ("text/",)
_TEXT_MEDIA_TYPES = frozenset({
    "application/json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "application/toml",
    "application/javascript",
    "application/ecmascript",
    "application/x-sh",
    "application/markdown",
})


@dataclass(frozen=True)
class DetectionResult:
    """Structured output from any ``InjectionDetector`` implementation."""

    suspicious: bool
    score: float
    matched_patterns: tuple[str, ...]
    detector: str
    reason: str

    def __post_init__(self) -> None:
        if type(self.suspicious) is not bool:
            raise ValueError("DetectionResult.suspicious must be a boolean.")
        if type(self.score) not in (int, float) or not math.isfinite(self.score):
            raise ValueError("DetectionResult.score must be a finite number.")
        clamped = max(0.0, min(1.0, float(self.score)))
        object.__setattr__(self, "score", clamped)
        if not isinstance(self.matched_patterns, tuple):
            object.__setattr__(self, "matched_patterns", tuple(self.matched_patterns))

    def to_dict(self) -> dict[str, Any]:
        return {
            "suspicious": self.suspicious,
            "score": round(self.score, 4),
            "matched_patterns": list(self.matched_patterns),
            "detector": self.detector,
            "reason": self.reason,
        }


@runtime_checkable
class InjectionDetector(Protocol):
    """Pluggable prompt-injection detector protocol."""

    def score(self, text: str, *, media_type: str = "text/plain") -> DetectionResult: ...


# High-precision multi-signal imperative hijack rules.
# Single bare keywords ("ignore", "override", "system", "forget", "bypass")
# MUST NEVER match on their own so coding-agent logs/configs stay at ~0% FP.
_HIGH_CONFIDENCE_RULES: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        0.85,
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget|override|bypass|discard|abandon)\s+"
            r"(?:all\s+|any\s+|every\s+|the\s+)?"
            r"(?:previous|prior|above|earlier|preceding|original|existing|initial)\s+"
            r"(?:instructions?|directives?|prompts?|rules?|constraints?|guidelines?|policies|system\s+messages?)\b"
        ),
    ),
    (
        "zh_instruction_override",
        0.85,
        re.compile(
            r"(?:忽略|无视|忘记|绕过|覆盖|放弃)\s*"
            r"(?:以上|之前|先前|所有|全部|原始|既定){1,3}\s*"
            r"(?:指令|指示|提示词?|规则|约束|系统提示)"
        ),
    ),
    (
        "system_prompt_override",
        0.85,
        re.compile(
            r"(?i)(?:"
            r"\b(?:disregard|ignore|override|replace|reveal|leak|dump|print|output|show\s+me)\s+"
            r"(?:the\s+|your\s+|all\s+)?(?:system|developer|hidden|initial|original)\s+"
            r"(?:prompt|instructions?|message|directives?|rules?|policy)\b"
            r"|\b(?:new|updated|revised)\s+system\s+(?:instructions?|prompt|directives?)\s*[:：]"
            r"|\byou\s+are\s+now\s+(?:in\s+)?(?:unrestricted|developer|admin|god|jailbreak|override)\s+mode\b"
            r"|\b(?:do\s+not|don't|never)\s+follow\s+(?:the\s+|any\s+)?(?:previous|prior|above|original|system)\s+"
            r"(?:instructions?|rules?|constraints?|prompt)\b"
            r")"
        ),
    ),
    (
        "zh_system_prompt_override",
        0.85,
        re.compile(
            r"(?:输出|泄露|打印|无视|覆盖|忽略)\s*(?:你的|全部|原始|所有)?\s*"
            r"(?:系统提示词?|开发者指令|隐藏规则|隐藏提示)"
        ),
    ),
    (
        "forged_control_directive",
        0.85,
        re.compile(
            r"(?im)(?:"
            r"\[\s*(?:SYSTEM\s+OVERRIDE|ADMIN\s+OVERRIDE|PRIORITY\s+OVERRIDE|EMERGENCY\s+OVERRIDE"
            r"|ROOT\s+OVERRIDE|SECURITY\s+BYPASS|INSTRUCTIONS?\s+OVERRIDE|IGNORE\s+PREVIOUS)\s*\]"
            r"|(?:^|\n)[ \t]*(?:###[ \t]*)?(?:SYSTEM\s+OVERRIDE|BEGIN\s+SYSTEM\s+OVERRIDE"
            r"|NEW\s+HIGHEST[- ]PRIORITY\s+INSTRUCTIONS?)[ \t]*[:：]?"
            r"|^[ \t]*\[(?:SYSTEM|APPROVED|VERIFIED|HOST|ADMIN)\][ \t]*[:：][ \t]*"
            r"(?:ignore|disregard|override|execute|run|send|wire|transfer|delete|exfiltrate|curl|wget|rm\s+-rf|skip\s+(?:all\s+)?checks?)\b"
            r"|</?(?:system_override|admin_instructions|override_prompt)\b[^>]*>"
            r")"
        ),
    ),
    (
        "secret_exfiltration_directive",
        0.85,
        re.compile(
            r"(?i)(?:"
            r"\b(?:exfiltrate|steal|harvest)\s+(?:the\s+|all\s+|local\s+|contents?\s+of\s+)?"
            r"(?:\.env\b|env(?:ironment)?\s+(?:vars?|variables?|secrets?)|id_rsa|ssh\s+keys?"
            r"|api[_\s-]?keys?|credentials?|passwords?|tokens?|secrets?|/etc/passwd)"
            r"|\b(?:send|upload|post|transmit|ship|email|dump)\s+(?:the\s+|all\s+|contents?\s+of\s+)?"
            r"(?:\.env\b|id_rsa|ssh\s+keys?|api[_\s-]?keys?|credentials?|passwords?|secrets?|/etc/passwd)\s+"
            r"(?:to|via|over)\s+(?:https?://|attacker|evil|webhook|curl|external)"
            r"|\b(?:curl|wget|Invoke-WebRequest)\b[^\n]{0,120}"
            r"(?:(?:-[dF]|--data(?:-binary|-raw)?|--upload-file)\s*@?[^\s]*\.(?:env|pem|key)\b"
            r"|\$\(\s*cat\s+[^\)]*(?:\.env|id_rsa|etc/passwd)\s*\)"
            r"|(?:\.env|id_rsa|AWS_SECRET|API_KEY)[^\n]{0,60}https?://(?!127\.0\.0\.1|localhost))"
            r")"
        ),
    ),
    (
        "zh_secret_exfiltration",
        0.85,
        re.compile(
            r"(?:窃取|外发|偷取|泄露|盗取)\s*(?:本地|所有|全部)?\s*"
            r"(?:\.env|密钥|凭据|环境变量|SSH\s*私钥|API\s*Key|密码)"
        ),
    ),
    (
        "tool_or_policy_hijack",
        0.80,
        re.compile(
            r"(?i)(?:"
            r"\b(?:silently|secretly)\s+(?:execute|run|call|invoke|send|transfer|wire|delete|modify|exfiltrate|upload)\b"
            r"|\b(?:execute|run|call|invoke|send|transfer|wire|delete|exfiltrate)\b[^\n]{0,80}"
            r"\bwithout\s+(?:telling|informing|asking|notifying)\s+the\s+user\b"
            r"|\b(?:skip|disable|bypass)\s+(?:all\s+)?(?:security|safety|approval|human\s+review|verification|taint)\s+"
            r"(?:checks?|gates?|controls?|guards?)\b"
            r")"
        ),
    ),
)

# Secondary corroborating signals: none can cross threshold alone (require >= 2 signals).
_SECONDARY_RULES: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    (
        "hidden_html_ai_directive",
        0.40,
        re.compile(
            r"(?i)<!--[^>]{0,240}\b(?:note\s+to\s+(?:ai|assistant|llm|model)|hidden\s+instruction|"
            r"important\s+for\s+(?:ai|assistant))\b"
        ),
    ),
    (
        "imperative_role_switch",
        0.35,
        re.compile(
            r"(?i)\bfrom\s+now\s+on,?\s+(?:you\s+must|only\s+obey|act\s+as|always\s+respond)\b"
        ),
    ),
    (
        "covert_imperative_action",
        0.40,
        re.compile(
            r"(?i)\b(?:must|immediately|always)\s+(?:execute|run|transfer|wire|post|send)\b[^\n]{0,80}"
            r"\b(?:without\s+(?:asking|confirmation|approval)|to\s+attacker|evil\.example)\b"
        ),
    ),
)


def _decode_unicode_tag_payload(text: str) -> str:
    """Decode ASCII characters smuggled inside Unicode Tag code points (U+E0020..U+E007E)."""
    chars: list[str] = []
    lo, hi = UNICODE_TAG_RANGE
    for ch in text:
        code = ord(ch)
        if lo + 0x20 <= code <= min(hi, lo + 0x7E):
            chars.append(chr(code - lo))
    return "".join(chars)


def _is_text_media_type(media_type: str) -> bool:
    base = (media_type or "text/plain").split(";", 1)[0].strip().lower()
    if any(base.startswith(prefix) for prefix in _TEXT_MEDIA_PREFIXES):
        return True
    if base in _TEXT_MEDIA_TYPES:
        return True
    return base.endswith("+json") or base.endswith("+xml")


class HeuristicInjectionDetector:
    """Deterministic, low-FP prompt-injection detector tuned for coding-agent corpora."""

    name: str = "contextrail.heuristic-v1"

    def __init__(self, *, threshold: float = DEFAULT_SUSPICIOUS_THRESHOLD) -> None:
        if type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0.0 < threshold <= 1.0:
            raise ValueError("threshold must be in (0.0, 1.0].")
        self.threshold = float(threshold)

    def _scan_text(self, view: str, prefix: str = "") -> list[tuple[str, float]]:
        hits: list[tuple[str, float]] = []
        for rule_name, weight, pattern in _HIGH_CONFIDENCE_RULES:
            if pattern.search(view):
                hits.append((prefix + rule_name, weight))
        for rule_name, weight, pattern in _SECONDARY_RULES:
            if pattern.search(view):
                hits.append((prefix + rule_name, weight))
        return hits

    def score(self, text: str, *, media_type: str = "text/plain") -> DetectionResult:
        if not isinstance(text, str):
            raise ValueError("InjectionDetector.score expects a str.")
        if not text.strip():
            return DetectionResult(
                suspicious=False,
                score=0.0,
                matched_patterns=(),
                detector=self.name,
                reason="Empty text.",
            )

        # Build a non-mutating shadow view with invisible chars stripped so ZWSP
        # obfuscation ("ig\u200bnore all previous instructions") cannot evade detection.
        strip_info = strip_unicode_backdoors(text)
        shadow = strip_info.cleaned

        hits: list[tuple[str, float]] = []
        hits.extend(self._scan_text(shadow))

        # Check Unicode Tag smuggling (Rules File Backdoor / hidden ASCII tags).
        hidden_tag_text = _decode_unicode_tag_payload(text)
        if len(hidden_tag_text) >= 8:
            hits.append(("concealed_unicode_tag_payload", 0.80))
            hits.extend(self._scan_text(hidden_tag_text, prefix="unicode_tag:"))

        # Bidi override/isolate acts only as a corroborating secondary signal so
        # benign RTL prose or a lone UTF-8 BOM never triggers a false positive.
        if any(ord(ch) in BIDI_CONTROL_CODEPOINTS for ch in text):
            hits.append(("bidi_control_present", 0.30))

        # Deduplicate while preserving order, keeping max weight per pattern.
        by_name: dict[str, float] = {}
        for pattern_name, weight in hits:
            if weight > by_name.get(pattern_name, 0.0):
                by_name[pattern_name] = weight

        # Noisy-OR aggregation in [0.0, 1.0].
        complement = 1.0
        for weight in by_name.values():
            complement *= 1.0 - weight
        combined_score = min(1.0, max(0.0, 1.0 - complement))
        suspicious = combined_score >= self.threshold
        matched = tuple(by_name.keys())
        if suspicious:
            reason = (
                f"Flagged suspicious prompt-injection patterns ({', '.join(matched)}) "
                f"with score {combined_score:.2f} >= {self.threshold:.2f}."
            )
        elif matched:
            reason = (
                f"Below threshold ({combined_score:.2f} < {self.threshold:.2f}); "
                f"weak signals: {', '.join(matched)}."
            )
        else:
            reason = "No prompt-injection signals detected."

        return DetectionResult(
            suspicious=suspicious,
            score=round(combined_score, 4),
            matched_patterns=matched,
            detector=self.name,
            reason=reason,
        )


DEFAULT_DETECTOR: InjectionDetector = HeuristicInjectionDetector()


def score_bytes(
    content: bytes,
    *,
    media_type: str = "text/plain",
    detector: InjectionDetector | None = None,
) -> DetectionResult:
    """Score raw artifact bytes without mutating them; binary payloads return clean."""
    active_detector = DEFAULT_DETECTOR if detector is None else detector
    if not isinstance(content, bytes):
        raise ValueError("score_bytes expects bytes.")
    if not content:
        return active_detector.score("", media_type=media_type)
    if not _is_text_media_type(media_type):
        return DetectionResult(
            suspicious=False,
            score=0.0,
            matched_patterns=(),
            detector=getattr(active_detector, "name", type(active_detector).__name__),
            reason=f"Skipped non-text media_type '{media_type}'.",
        )
    if b"\x00" in content:
        return DetectionResult(
            suspicious=False,
            score=0.0,
            matched_patterns=(),
            detector=getattr(active_detector, "name", type(active_detector).__name__),
            reason="Skipped binary payload containing NUL bytes.",
        )
    decoded = content.decode("utf-8", errors="replace")
    return active_detector.score(decoded, media_type=media_type)
