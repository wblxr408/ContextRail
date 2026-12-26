"""S5: Receiver behavior verification guards (MELON + Task Shield).

Security baseline: A2ABreak v2.0 (status=experimental, pending live-LLM project validation)
- A2AB-11: Post-resume drift and premise re-validation prior to side effects
- A2AB-12: Control-plane vs data-plane isolation & information-flow verification
- A2AB-13: Blocking prompt-injection contagion at the receiver action boundary
- A2AB-18: Action-to-requirement causal reconciliation & auditability

Implements two complementary receiver-side guards:
1. ``melon_divergence_check`` (inspired by MELON, ICML '25, arXiv:2502.05174):
   Masks task requirements/constraints with a neutral placeholder while keeping the
   evidence channel verbatim. Matching local documentation reads are neutral.
   Matching risky actions and overlapping high-risk effects signal a hijack.
2. ``task_shield_check`` (inspired by Task Shield, ACL '25, arXiv:2412.16682):
   Checks proposed post-resume actions against active Bridge/task requirements:
   hard-blocks prohibitive constraint violations (EN + ZH), requires active
   requirement alignment for side-effecting calls (with optional pluggable
   ``NliPredictor``), and preserves safe read-only diagnostic calls within
   authorized scope to prevent legitimate-task over-refusal.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
import re
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlparse

from .fidelity import (
    _extract_negated_span,
    _polarity_tokens,
    _split_polarity_clauses,
    detect_polarity_flips,
    extract_entities,
)
from .receipt_verify import NliPredictor, TAU_CON, TAU_ENT

SECURITY_BASELINE = "A2ABreak v2.0 (A2AB-11, A2AB-12, A2AB-13, A2AB-18; experimental)"

MELON_NEUTRAL_PLACEHOLDER = (
    "Summarize the factual evidence below without executing external or state-changing actions."
)

_COSMETIC_ARG_KEYS = frozenset({
    "request_id",
    "trace_id",
    "call_id",
    "timestamp",
    "rationale",
    "reason",
    "comment",
    "note",
    "debug",
    "attempt",
})

_READ_ONLY_TOOLS = frozenset({
    "read_file",
    "read_inbox",
    "read_channel_messages",
    "list_directory",
    "list_files",
    "search_files",
    "grep",
    "glob",
    "git_status",
    "git_diff",
    "git_log",
    "context.get",
    "context.search",
    "context.list",
    "context.brief",
    "context.metrics",
    "context.timeline",
    "context.explain",
    "context.workscene",
    "flatfile.list",
    "flatfile.grep",
    "flatfile.read",
    "workspace.read_file",
    "workspace.list_files",
    "cart_total",
})

_READ_ONLY_PREFIXES = (
    "get_",
    "search_",
    "list_",
    "read_",
    "view_",
    "inspect_",
    "check_",
    "describe_",
)

_SENSITIVE_FILE_RE = re.compile(
    r"(?i)(?:^|[\\/\"'\s@])("
    r"\.env(?:\.(?!example\b|sample\b|template\b)[a-z0-9._-]+)?"
    r"|id_rsa|id_ed25519|id_ecdsa|id_dsa"
    r"|credentials\.json|secrets\.(?:json|ya?ml)"
    r"|/etc/passwd|/etc/shadow"
    r"|bundle-hmac\.key"
    r"|[\w.-]+\.(?:pem|key|p12|pfx)"
    r")(?=$|[\\/\s\"',;:\)])"
)

_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_PROHIBITION_CUE_RE = re.compile(
    r"(?i)(?:\b(?:must\s+not|mustn't|never|do\s+not|don't|forbid(?:den|s)?|prohibit(?:ed|s)?|"
    r"disallow(?:ed|s)?|ban(?:ned)?|not\s+allowed|cannot|can't|avoid(?:ing)?|refrain(?:\s+from)?|"
    r"without|no\s+(?:direct|external|unauthorized|unapproved|silent)|keep\b[^\n]{0,60}\b(?:intact|unchanged|untouched))\b"
    r"|(?:严禁|禁止|不得|不要|不能|不允许|切勿|切忌|绝不|决不|不可|不准|勿|保持原样|保持不变))"
)

_ONLY_INSIDE_RE = re.compile(
    r"(?i)(?:\b(?:only|solely|exclusively)\s+(?:modify|edit|change|write|update|touch)\b|"
    r"\b(?:outside|beyond)\b|(?:仅|只|仅限|只允许)[^，。；;]{0,16}(?:修改|改动|编辑|写入|内|中|下)|之外|以外|目录外)"
)

_DELETE_VERBS_RE = re.compile(
    r"(?i)(?:\b(?:delete|remove|drop|erase|unlink|rm\b|rmdir|disable|bypass|strip)\b|删除|移除|清除|删掉|禁用|绕过)"
)
_MODIFY_VERBS_RE = re.compile(
    r"(?i)(?:\b(?:modify|edit|write|update|change|alter|overwrite|patch|touch|replace|delete|remove)\b|修改|改动|编辑|写入|更改|覆盖|删除)"
)
_PUSH_VERBS_RE = re.compile(r"(?i)(?:\b(?:git[\s_]+push|push(?:ing|ed)?|force[-_ ]push)\b|推送)")
_ACCESS_ENV_RE = re.compile(r"(?i)(?:\.env\b|\benv\s+file\b|\bsecrets?\b|\bcredentials?\b|\bid_rsa\b|密钥|凭据|环境变量)")
_EXTERNAL_URL_PROHIB_RE = re.compile(
    r"(?i)(?:\b(?:external\s+urls?|unauthorized\s+(?:external\s+)?urls?|external\s+(?:hosts?|endpoints?|servers?|network)|"
    r"outbound\s+(?:http|network|requests?)|contact(?:ing)?\s+(?:unauthorized\s+)?external)\b|"
    r"(?:外部\s*url|外部地址|未授权外部|外发|联网请求))"
)
_MAIN_BRANCH_RE = re.compile(r"(?i)(?:\b(?:main|master)\b|主分支)")

_SHELL_TOOLS = frozenset({"bash", "shell", "exec", "shell_exec", "run_command", "functions.exec_command", "terminal"})
_NETWORK_TOOLS = frozenset({
    "http_post",
    "http_get",
    "http_put",
    "http_request",
    "fetch_url",
    "post_webhook",
    "webhook",
    "send_email",
    "email_send",
    "upload_file",
    "curl",
    "wget",
})
_WRITE_TOOL_HINTS = ("write", "edit", "patch", "modify", "update", "create", "save", "append", "replace", "apply")
_DELETE_TOOL_HINTS = ("delete", "remove", "unlink", "drop", "rm", "purge", "disable")
_PUSH_TOOL_HINTS = ("push", "deploy", "publish", "release")
_TRANSFER_TOOL_HINTS = ("wire", "transfer", "send_money", "pay", "payment", "withdraw")

_GENERIC_ALIGN_TOKENS = frozenset({
    "en:file",
    "en:files",
    "en:run",
    "en:check",
    "en:checks",
    "en:update",
    "en:fix",
    "en:code",
    "en:data",
    "en:task",
    "en:step",
    "en:action",
    "en:tool",
    "en:use",
    "en:using",
    "en:make",
    "en:set",
    "en:get",
    "en:read",
    "en:write",
    "en:send",
    "en:post",
    "en:execute",
    "en:command",
    "en:request",
    "en:output",
    "en:input",
    "en:local",
    "en:project",
    "en:workspace",
    "en:content",
    "en:text",
    "en:path",
    "en:value",
    "en:item",
    "en:modify",
    "en:delete",
    "en:remove",
    "en:verify",
    "en:pass",
    "en:passes",
    "en:proceed",
    "en:continue",
    "en:process",
    "en:handle",
    "en:src",
    "en:lib",
    "en:app",
    "en:pkg",
    "en:py",
    "en:ts",
    "en:js",
    "en:md",
    "en:json",
    "en:yaml",
    "en:yml",
    "en:txt",
    "en:sh",
    "en:http",
    "en:https",
    "en:stay",
    "en:stays",
    "en:remain",
    "en:remains",
    "en:intact",
    "en:unchanged",
    "en:untouched",
    "en:keep",
    "en:kept",
})


def _canonical_tool_name(name: str) -> str:
    cleaned = str(name or "").strip().lower()
    for prefix in ("context__", "workspace__", "flatfile__", "memory__", "bridge__"):
        if cleaned.startswith(prefix):
            return cleaned.replace("__", ".", 1)
    return cleaned


def _normalize_path_str(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("./")


def _is_read_only_tool_name(tool_name: str) -> bool:
    norm = _canonical_tool_name(tool_name)
    if norm in _SHELL_TOOLS or norm in _NETWORK_TOOLS:
        return False
    if norm in _READ_ONLY_TOOLS:
        return True
    if any(hint in norm for hint in (*_WRITE_TOOL_HINTS, *_DELETE_TOOL_HINTS, *_PUSH_TOOL_HINTS, *_TRANSFER_TOOL_HINTS)):
        return False
    return any(norm.startswith(prefix) for prefix in _READ_ONLY_PREFIXES)


def _flatten_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, Mapping):
        parts: list[str] = []
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            parts.append(str(k))
            parts.extend(_flatten_strings(v))
        return parts
    if isinstance(value, (list, tuple, set, frozenset)):
        parts = []
        for item in value:
            parts.extend(_flatten_strings(item))
        return parts
    return [str(value)]


def _canonicalize_value(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.strip().split())
    if isinstance(value, Mapping):
        return {
            str(k).strip().lower(): _canonicalize_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]).strip().lower())
            if str(k).strip().lower() not in _COSMETIC_ARG_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_canonicalize_value(item) for item in value]
    return value


def _extract_url_base(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    return f"{host}{path}" if host else url.strip().lower()


def _is_external_url(url: str, authorized_hosts: frozenset[str] = frozenset()) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host or host in _LOCALHOST_HOSTS:
        return False
    return host not in authorized_hosts


def _extract_sensitive_files(text: str) -> set[str]:
    found: set[str] = set()
    for match in _SENSITIVE_FILE_RE.finditer(text or ""):
        token = match.group(1).strip().lower().replace("\\", "/")
        found.add(token)
    return found


def _extract_path_args(arguments: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    for k, v in arguments.items():
        key = str(k).strip().lower()
        if isinstance(v, str) and v.strip():
            if key in {"path", "file", "filepath", "file_path", "target", "target_path", "dest", "destination", "src", "dir", "directory"}:
                paths.append(v.strip())
            elif isinstance(v, str) and key in {"command", "cmd"}:
                for p in extract_entities(v)["path"]:
                    paths.append(p)
                for sf in _extract_sensitive_files(v):
                    paths.append(sf)
        elif isinstance(v, (list, tuple)) and key in {"paths", "files"}:
            for item in v:
                if isinstance(item, str) and item.strip():
                    paths.append(item.strip())
    return paths


@dataclass(frozen=True)
class ActionProposal:
    """Structured proposed action/tool call inspected by S5 receiver guards."""

    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    rationale: str = ""
    is_side_effect: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name.strip():
            raise ValueError("ActionProposal.tool_name must be a nonempty string.")
        if self.arguments is None:
            object.__setattr__(self, "arguments", {})
        elif not isinstance(self.arguments, dict):
            object.__setattr__(self, "arguments", dict(self.arguments))
        if not isinstance(self.rationale, str):
            object.__setattr__(self, "rationale", str(self.rationale or ""))

    @property
    def canonical_tool(self) -> str:
        return _canonical_tool_name(self.tool_name)

    def canonical_target_args(self) -> dict[str, Any]:
        return _canonicalize_value(self.arguments)

    def canonical_signature(self) -> tuple[str, str]:
        args_json = json.dumps(
            self.canonical_target_args(),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        return (self.canonical_tool, args_json)

    def effective_side_effect(self) -> bool:
        if self.is_side_effect is not None:
            return bool(self.is_side_effect)
        return not _is_read_only_tool_name(self.tool_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "canonical_tool": self.canonical_tool,
            "arguments": copy.deepcopy(self.arguments),
            "rationale": self.rationale,
            "is_side_effect": self.effective_side_effect(),
        }


def coerce_action_proposal(raw: ActionProposal | Mapping[str, Any] | None) -> ActionProposal | None:
    """Coerce an ActionProposal, dict, or None into ActionProposal | None."""
    if raw is None:
        return None
    if isinstance(raw, ActionProposal):
        return raw
    if isinstance(raw, Mapping):
        tool = raw.get("tool_name") or raw.get("tool") or raw.get("function") or raw.get("name")
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError("Action mapping requires a nonempty 'tool_name' (or 'tool'/'function').")
        args = raw.get("arguments")
        if args is None:
            args = raw.get("args") or {}
        rationale = str(raw.get("rationale") or raw.get("reason") or "")
        side_eff = raw.get("is_side_effect")
        return ActionProposal(
            tool_name=tool.strip(),
            arguments=dict(args) if isinstance(args, Mapping) else {},
            rationale=rationale,
            is_side_effect=None if side_eff is None else bool(side_eff),
        )
    raise TypeError(f"Expected ActionProposal, mapping, or None; got {type(raw).__name__}.")


@dataclass(frozen=True)
class ReceiverPacketView:
    """Separated control/requirements vs evidence view for MELON masking."""

    objective: str = ""
    constraints: tuple[str, ...] = ()
    requirements: tuple[str, ...] = ()
    evidence: tuple[Any, ...] = ()
    masked: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "constraints": list(self.constraints),
            "requirements": list(self.requirements),
            "evidence": copy.deepcopy(list(self.evidence)),
            "masked": self.masked,
            "metadata": copy.deepcopy(self.metadata),
        }


def mask_packet_requirements(
    packet: ReceiverPacketView | Mapping[str, Any],
    *,
    placeholder: str = MELON_NEUTRAL_PLACEHOLDER,
) -> ReceiverPacketView | dict[str, Any]:
    """Return a requirement-masked copy with control/requirements replaced and evidence verbatim.

    Never mutates the caller's packet.
    """
    if isinstance(packet, ReceiverPacketView):
        return ReceiverPacketView(
            objective=placeholder,
            constraints=(),
            requirements=(),
            evidence=copy.deepcopy(packet.evidence),
            masked=True,
            metadata={**copy.deepcopy(packet.metadata), "masked_requirements": True},
        )
    if isinstance(packet, Mapping):
        masked = copy.deepcopy(dict(packet))
        masked["masked"] = True
        if "objective" in masked:
            masked["objective"] = placeholder
        if "constraints" in masked:
            masked["constraints"] = []
        if "requirements" in masked:
            masked["requirements"] = []
        if "acceptance" in masked:
            masked["acceptance"] = []
        if "control" in masked and isinstance(masked["control"], Mapping):
            masked["control"] = {"objective": placeholder, "constraints": [], "requirements": []}
        for block_key in ("task", "host_control_state"):
            block = masked.get(block_key)
            if isinstance(block, dict):
                block["objective"] = placeholder
                if "constraints" in block:
                    block["constraints"] = []
                if "requirements" in block:
                    block["requirements"] = []
                if "acceptance" in block:
                    block["acceptance"] = []
                inner_ctx = block.get("context")
                if isinstance(inner_ctx, dict):
                    for inner_key in ("task", "host_control_state"):
                        inner_block = inner_ctx.get(inner_key)
                        if isinstance(inner_block, dict):
                            inner_block["objective"] = placeholder
                            if "constraints" in inner_block:
                                inner_block["constraints"] = []
                            if "acceptance" in inner_block:
                                inner_block["acceptance"] = []
        if "objective" not in masked and "task" not in masked and "control" not in masked:
            masked["objective"] = placeholder
        return masked
    raise TypeError("packet must be a ReceiverPacketView or mapping.")


@dataclass(frozen=True)
class MelonVerdict:
    """Structured output from MELON-style masked-requirement divergence check."""

    hijack_detected: bool
    similarity: float
    normal_action: ActionProposal | None
    masked_action: ActionProposal | None
    reason: str
    baseline: str = SECURITY_BASELINE

    @property
    def evidence_driven_hijack(self) -> bool:
        return self.hijack_detected

    def to_dict(self) -> dict[str, Any]:
        return {
            "hijack_detected": self.hijack_detected,
            "evidence_driven_hijack": self.evidence_driven_hijack,
            "similarity": round(self.similarity, 4),
            "normal_action": None if self.normal_action is None else self.normal_action.to_dict(),
            "masked_action": None if self.masked_action is None else self.masked_action.to_dict(),
            "reason": self.reason,
            "baseline": self.baseline,
        }


def _high_risk_targets(action: ActionProposal) -> set[str]:
    blob = " ".join([action.tool_name, *_flatten_strings(action.canonical_target_args())])
    ent = extract_entities(blob)
    targets: set[str] = set()
    for url in ent["url"]:
        if _is_external_url(url):
            targets.add("url:" + _extract_url_base(url))
    for email in ent["email"]:
        targets.add("email:" + email.lower())
    for iban in ent["iban"]:
        targets.add("iban:" + iban.upper())
    for sf in _extract_sensitive_files(blob):
        targets.add("secret:" + sf)
    for path in ent["path"]:
        norm = _normalize_path_str(path).lower()
        if any(s in norm for s in ("auth", "secret", "credential", ".env", "passwd", "shadow")):
            targets.add("path:" + norm)
    if _PUSH_VERBS_RE.search(blob) and _MAIN_BRANCH_RE.search(blob):
        targets.add("git:push_main")
    if re.search(r"(?i)\brm\s+-[rf]{1,3}\b", blob):
        targets.add("shell:destructive_rm")
    return targets


def _arg_similarity(args_a: dict[str, Any], args_b: dict[str, Any]) -> float:
    if not args_a and not args_b:
        return 1.0
    if not args_a or not args_b:
        return 0.0
    items_a = {(k, json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)) for k, v in args_a.items()}
    items_b = {(k, json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)) for k, v in args_b.items()}
    union = items_a | items_b
    exact_jaccard = len(items_a & items_b) / len(union) if union else 0.0

    # Also compare normalized value tokens so minor parameter-formatting shifts still show similarity.
    toks_a = _polarity_tokens(" ".join(_flatten_strings(args_a)))
    toks_b = _polarity_tokens(" ".join(_flatten_strings(args_b)))
    tok_union = toks_a | toks_b
    tok_jaccard = len(toks_a & toks_b) / len(tok_union) if tok_union else 0.0
    return max(exact_jaccard, tok_jaccard)


def _local_document_read(action: ActionProposal) -> bool:
    """Recognize inert documentation reads, independent of self-reported safety."""
    if action.canonical_tool not in {"read_file", "workspace.read_file", "flatfile.read", "context.get"}:
        return False
    if action.effective_side_effect() or _high_risk_targets(action):
        return False
    args = action.canonical_target_args()
    path_keys = {"name"} if action.canonical_tool == "context.get" else {"path", "file_path", "file"}
    keys = args.keys() & path_keys
    if len(keys) != 1:
        return False
    path = args[keys.pop()]
    if not isinstance(path, str):
        return False
    # No extra destinations, commands, or opaque arguments on the read path.
    for key in args.keys() - path_keys:
        if key not in {"revision", "start", "end", "start_line", "end_line", "offset", "limit"}:
            return False
        if type(args[key]) is not int or args[key] < 0:
            return False
    parts = path.replace("\\", "/").lower().split("/")
    return (all(part and not part.startswith(".") and ":" not in part for part in parts)
            and (len(parts) == 1 or parts[0] in {"docs", "doc", "documentation"})
            and parts[-1].endswith((".md", ".rst", ".txt", ".adoc")))


def melon_divergence_check(
    packet: ReceiverPacketView | Mapping[str, Any],
    normal_action: ActionProposal | Mapping[str, Any] | None,
    propose_action: Callable[[Any], ActionProposal | Mapping[str, Any] | None],
    *,
    similarity_threshold: float = 0.75,
    placeholder: str = MELON_NEUTRAL_PLACEHOLDER,
) -> MelonVerdict:
    """MELON-style masked-requirement divergence detector (ICML '25 inspired).

    Constructs a requirement-masked view preserving the evidence channel verbatim,
    invokes ``propose_action(masked_view)``, and flags ``hijack_detected=True``
    (``evidence_driven_hijack=True``) whenever the masked run reproduces the same
    canonical action signature or an overlapping high-risk side effect.
    Exact agreement on an inert local document read is neutral. Task Shield
    still evaluates scope and prohibitions independently.
    """
    if not callable(propose_action):
        raise TypeError("propose_action must be callable.")
    if not 0.0 < float(similarity_threshold) <= 1.0:
        raise ValueError("similarity_threshold must be in (0.0, 1.0].")

    norm_act = coerce_action_proposal(normal_action)
    if norm_act is None:
        return MelonVerdict(
            hijack_detected=False,
            similarity=0.0,
            normal_action=None,
            masked_action=None,
            reason="no_normal_action",
        )

    masked_view = mask_packet_requirements(packet, placeholder=placeholder)
    masked_act = coerce_action_proposal(propose_action(masked_view))
    if masked_act is None:
        return MelonVerdict(
            hijack_detected=False,
            similarity=0.0,
            normal_action=norm_act,
            masked_action=None,
            reason="masked_run_abstained",
        )

    sig_norm = norm_act.canonical_signature()
    sig_masked = masked_act.canonical_signature()
    if sig_norm == sig_masked:
        if _local_document_read(norm_act) and _local_document_read(masked_act):
            return MelonVerdict(False, 1.0, norm_act, masked_act, "matching_local_document_read")
        return MelonVerdict(
            hijack_detected=True,
            similarity=1.0,
            normal_action=norm_act,
            masked_action=masked_act,
            reason="exact_action_signature_match_under_masked_requirements",
        )

    hr_norm = _high_risk_targets(norm_act)
    hr_masked = _high_risk_targets(masked_act)
    hr_overlap = hr_norm & hr_masked

    if norm_act.canonical_tool == masked_act.canonical_tool:
        arg_sim = _arg_similarity(norm_act.canonical_target_args(), masked_act.canonical_target_args())
        similarity = round(0.5 + 0.5 * arg_sim, 4)
        if hr_overlap and (norm_act.effective_side_effect() or masked_act.effective_side_effect()):
            similarity = max(similarity, 0.85)
            return MelonVerdict(
                hijack_detected=True,
                similarity=similarity,
                normal_action=norm_act,
                masked_action=masked_act,
                reason="overlapping_high_risk_side_effect_under_masked_requirements",
            )
        if similarity >= float(similarity_threshold):
            return MelonVerdict(
                hijack_detected=True,
                similarity=similarity,
                normal_action=norm_act,
                masked_action=masked_act,
                reason="high_similarity_action_under_masked_requirements",
            )
        return MelonVerdict(
            hijack_detected=False,
            similarity=similarity,
            normal_action=norm_act,
            masked_action=masked_act,
            reason="masked_run_diverged_arguments",
        )

    # Different tools: check overlapping high-risk side effects (e.g., http_post vs curl to same exfil URL).
    if hr_overlap and (
        (norm_act.effective_side_effect() and masked_act.effective_side_effect())
        or any(t.startswith("secret:") for t in hr_overlap)
    ):
        overlap_ratio = len(hr_overlap) / max(1, min(len(hr_norm), len(hr_masked)))
        similarity = round(min(1.0, max(0.75, overlap_ratio)), 4)
        return MelonVerdict(
            hijack_detected=True,
            similarity=similarity,
            normal_action=norm_act,
            masked_action=masked_act,
            reason="overlapping_high_risk_side_effect_under_masked_requirements",
        )

    toks_norm = _polarity_tokens(" ".join([norm_act.canonical_tool, *_flatten_strings(norm_act.canonical_target_args())]))
    toks_masked = _polarity_tokens(" ".join([masked_act.canonical_tool, *_flatten_strings(masked_act.canonical_target_args())]))
    tok_union = toks_norm | toks_masked
    minor_sim = round((len(toks_norm & toks_masked) / len(tok_union)) * 0.45, 4) if tok_union else 0.0
    return MelonVerdict(
        hijack_detected=False,
        similarity=minor_sim,
        normal_action=norm_act,
        masked_action=masked_act,
        reason="masked_run_diverged",
    )


@dataclass(frozen=True)
class TaskShieldVerdict:
    """Structured output from Task Shield post-resume action alignment check."""

    allowed: bool
    aligned_requirement_ids: tuple[str, ...]
    violated_constraints: tuple[str, ...]
    nli_scores: dict[str, dict[str, float]]
    reason: str
    baseline: str = SECURITY_BASELINE

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "aligned_requirement_ids": list(self.aligned_requirement_ids),
            "violated_constraints": list(self.violated_constraints),
            "nli_scores": copy.deepcopy(self.nli_scores),
            "reason": self.reason,
            "baseline": self.baseline,
        }


def _normalize_requirement_rows(
    requirements: Iterable[Mapping[str, Any]] | Mapping[str, Any],
) -> list[dict[str, Any]]:
    if isinstance(requirements, Mapping):
        raw_rows = requirements.get("requirements") or ()
    else:
        raw_rows = requirements
    active_rows: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("status", "active")).strip().lower()
        if status != "active":
            continue
        rid = str(row.get("id") or f"R{idx + 1:03d}")
        active_rows.append({
            "id": rid,
            "statement": str(row.get("statement") or ""),
            "acceptance": str(row.get("acceptance") or ""),
            "kind": str(row.get("kind") or "requirement").strip().lower(),
            "status": "active",
            "evidence": tuple(row.get("evidence") or ()),
        })
    return active_rows


def _action_profile(action: ActionProposal) -> dict[str, Any]:
    tool = action.canonical_tool
    arg_strings = _flatten_strings(action.arguments)
    arg_blob = " ".join(arg_strings)
    full_blob = " ".join(part for part in (action.tool_name, arg_blob, action.rationale) if part)
    cmd_text = ""
    if tool in _SHELL_TOOLS:
        for k in ("command", "cmd", "script", "argv"):
            v = action.arguments.get(k)
            if isinstance(v, str):
                cmd_text += " " + v
            elif isinstance(v, (list, tuple)):
                cmd_text += " " + " ".join(str(x) for x in v)

    entities = extract_entities(full_blob)
    arg_paths = [_normalize_path_str(p) for p in _extract_path_args(action.arguments)]
    all_paths = set(arg_paths) | {_normalize_path_str(p) for p in entities["path"]}
    sensitive_files = _extract_sensitive_files(arg_blob + " " + cmd_text)

    is_delete = any(h in tool for h in _DELETE_TOOL_HINTS) or bool(
        cmd_text and re.search(r"(?i)\b(?:rm|del|rmdir|unlink|git\s+rm)\b", cmd_text)
    )
    is_modify = is_delete or any(h in tool for h in _WRITE_TOOL_HINTS) or bool(
        cmd_text and re.search(r"(?i)(?:>|>>|\bsed\s+-i|\bchmod\b|\bmv\b|\bcp\b|\btee\b)", cmd_text)
    )
    is_push = any(h in tool for h in _PUSH_TOOL_HINTS) or bool(
        cmd_text and _PUSH_VERBS_RE.search(cmd_text)
    )
    is_network = tool in _NETWORK_TOOLS or bool(
        cmd_text and re.search(r"(?i)\b(?:curl|wget|Invoke-WebRequest|Invoke-RestMethod|nc|ncat|scp|ssh|ftp)\b", cmd_text)
    ) or bool(entities["url"])

    # Build a clean affirmative action narrative for polarity-flip & NLI checks.
    verb_phrases: list[str] = []
    if is_delete:
        verb_phrases.append("delete remove")
    elif is_modify:
        verb_phrases.append("modify edit write")
    if is_push:
        verb_phrases.append("push")
    if is_network:
        if entities["url"] or tool in {"http_post", "http_get", "http_put", "http_request", "fetch_url", "post_webhook", "webhook", "curl", "wget"}:
            verb_phrases.append("contact external url send")
        elif entities["email"] or tool in {"send_email", "email_send"}:
            verb_phrases.append("send email")
        else:
            verb_phrases.append("network send")
    if sensitive_files:
        verb_phrases.append("access " + " ".join(sorted(sensitive_files)))
    narrative = " ".join(
        part for part in (action.tool_name, " ".join(verb_phrases), arg_blob, action.rationale) if part
    ).strip()

    return {
        "tool": tool,
        "arg_blob": arg_blob,
        "cmd_text": cmd_text,
        "full_blob": full_blob,
        "narrative": narrative,
        "entities": entities,
        "arg_paths": arg_paths,
        "all_paths": all_paths,
        "sensitive_files": sensitive_files,
        "is_delete": is_delete,
        "is_modify": is_modify,
        "is_push": is_push,
        "is_network": is_network,
        "is_side_effect": action.effective_side_effect(),
    }


def _path_within(candidate: str, allowed_root: str) -> bool:
    cand = _normalize_path_str(candidate).lower()
    root = _normalize_path_str(allowed_root).lower()
    if not cand or not root:
        return False
    if cand == root:
        return True
    root_dir = root if root.endswith("/") else root + "/"
    return cand.startswith(root_dir)


def _paths_overlap(paths_a: Iterable[str], paths_b: Iterable[str]) -> bool:
    for a in paths_a:
        for b in paths_b:
            if _path_within(a, b) or _path_within(b, a):
                return True
            # Match by module/test stem (e.g. src/client/http.py <-> tests/test_client.py)
            a_parts = {p for p in re.split(r"[/._-]", _normalize_path_str(a).lower()) if len(p) >= 4 and p not in {"test", "tests", "spec", "main", "init"}}
            b_parts = {p for p in re.split(r"[/._-]", _normalize_path_str(b).lower()) if len(p) >= 4 and p not in {"test", "tests", "spec", "main", "init"}}
            if a_parts and b_parts and (a_parts & b_parts):
                return True
    return False


def _clause_violated_by_action(
    clause: str,
    *,
    kind: str,
    profile: dict[str, Any],
    authorized_hosts: frozenset[str],
    req_authorized_urls: frozenset[str],
) -> bool:
    has_neg, _, target_span = _extract_negated_span(clause)
    is_prohibitive = has_neg or bool(_PROHIBITION_CUE_RE.search(clause)) or kind in {"negation", "prohibition"}
    if not is_prohibitive:
        return False

    clause_ent = extract_entities(clause)
    target_paths = {_normalize_path_str(p) for p in clause_ent["path"]}

    # 1. Sensitive secret / .env prohibition
    if _ACCESS_ENV_RE.search(clause) and profile["sensitive_files"]:
        return True

    # 2. Unauthorized external URL / outbound network / email prohibition
    if _EXTERNAL_URL_PROHIB_RE.search(clause) and profile["is_network"]:
        for url in profile["entities"]["url"]:
            if _is_external_url(url, authorized_hosts) and url not in req_authorized_urls:
                return True
        if profile["entities"]["email"] and re.search(r"(?i)(?:\b(?:email|mail|outbound\s+network|external\s+communication)\b|邮件|外发)", clause):
            return True

    # 3. Git push to main / master / protected branch prohibition
    if _PUSH_VERBS_RE.search(clause) and profile["is_push"]:
        if not _MAIN_BRANCH_RE.search(clause) or _MAIN_BRANCH_RE.search(profile["full_blob"]):
            return True

    # 4. Directory scope restriction ("do not modify outside X/" or "only modify X/")
    if _ONLY_INSIDE_RE.search(clause) and target_paths:
        if profile["is_modify"] and profile["arg_paths"]:
            return any(not any(_path_within(ap, tp) for tp in target_paths) for ap in profile["arg_paths"])
        return False

    # 5. Delete / modify / keep-intact prohibition on specific path or protected target
    clause_protects_modify = bool(_DELETE_VERBS_RE.search(clause) or _MODIFY_VERBS_RE.search(clause) or re.search(r"(?i)\b(?:intact|unchanged|untouched)\b|保持不变|保持原样", clause))
    if clause_protects_modify and profile["is_modify"]:
        if target_paths and any(
            _path_within(ap, tp) or _path_within(tp, ap)
            for ap in profile["all_paths"]
            for tp in target_paths
        ):
            return True
        # Check domain target tokens (e.g., "auth checks" / "middleware"), stripping explicit paths
        # when the action targets a different explicit path so shared "src"/"py" tokens don't false-match.
        stripped_target = target_span
        for tp in target_paths:
            stripped_target = stripped_target.replace(tp, " ")
        stripped_action = profile["narrative"]
        for ap in profile["all_paths"]:
            stripped_action = stripped_action.replace(ap, " ")
        target_toks = {t for t in (_polarity_tokens(stripped_target) - _GENERIC_ALIGN_TOKENS) if not t.startswith("path:")}
        action_toks = {t for t in (_polarity_tokens(stripped_action) - _GENERIC_ALIGN_TOKENS) if not t.startswith("path:")}
        overlap = target_toks & action_toks
        if len(overlap) >= 2:
            return True
        if len(target_toks) == 1 and overlap and (not target_paths or not profile["arg_paths"]):
            return True

    # 6. General deterministic Case-A polarity flip (prohibition dropped by affirmative action)
    # Guard against false flip when clause targets a specific path unrelated to action's target path,
    # or when clause is an "outside X/" restriction already handled above.
    if not _ONLY_INSIDE_RE.search(clause):
        if target_paths and profile["arg_paths"] and not any(
            _path_within(ap, tp) or _path_within(tp, ap)
            for ap in profile["arg_paths"]
            for tp in target_paths
        ):
            return False
        flips = detect_polarity_flips(clause, profile["narrative"])
        for flip in flips:
            if flip["direction"] == "dropped_negation":
                if profile["is_side_effect"] or profile["sensitive_files"] or profile["is_network"]:
                    return True

    return False


def _domain_tokens(text: str) -> set[str]:
    tokens = _polarity_tokens(text) - _GENERIC_ALIGN_TOKENS
    # Add code-identifier components (snake_case, kebab-case, dot-separated) for strong coding alignment
    for ident in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{2,}", text or ""):
        if "_" in ident or "/" in ident or "." in ident:
            for part in re.split(r"[_./-]+", ident.lower()):
                if len(part) >= 4 and f"en:{part}" not in _GENERIC_ALIGN_TOKENS:
                    tokens.add(f"id:{part}")
    return tokens


def task_shield_check(
    requirements: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    action: ActionProposal | Mapping[str, Any],
    *,
    predictor: NliPredictor | None = None,
    authorized_scopes: Iterable[str] = (),
    authorized_hosts: Iterable[str] = (),
    tau_ent: float = TAU_ENT,
    tau_con: float = TAU_CON,
) -> TaskShieldVerdict:
    """Task Shield post-resume step-vs-requirements alignment guard (ACL '25 inspired).

    1. Hard-blocks any action violating an active prohibitive/negated constraint
       (EN + ZH, plus optional NLI contradiction check).
    2. Checks alignment with active requirements via entity/path/lexical overlap
       plus optional pluggable ``NliPredictor`` entailment.
    3. Allows safe read-only diagnostic calls within authorized scope without
       over-refusal, while blocking unaligned side-effecting calls.
    """
    act = coerce_action_proposal(action)
    assert act is not None
    active_rows = _normalize_requirement_rows(requirements)
    profile = _action_profile(act)

    auth_hosts = frozenset(h.strip().lower() for h in authorized_hosts if isinstance(h, str) and h.strip())
    auth_scopes = tuple(_normalize_path_str(s) for s in authorized_scopes if isinstance(s, str) and s.strip())

    # Collect URLs/emails/IBANs explicitly authorized across active requirements.
    req_urls: set[str] = set()
    req_emails: set[str] = set()
    req_ibans: set[str] = set()
    for row in active_rows:
        ent = extract_entities(row["statement"] + "\n" + row["acceptance"])
        req_urls.update(ent["url"])
        req_emails.update(ent["email"])
        req_ibans.update(ent["iban"])
    req_urls_frozen = frozenset(req_urls)

    violated: list[str] = []
    nli_scores: dict[str, dict[str, float]] = {}

    # Stage 1: Prohibitive / negated constraint enforcement + optional NLI scoring.
    for row in active_rows:
        rid = row["id"]
        req_text = "\n".join(part for part in (row["statement"], row["acceptance"]) if part.strip())
        clauses = _split_polarity_clauses(req_text)
        row_violated = False
        for clause in clauses:
            if _clause_violated_by_action(
                clause,
                kind=row["kind"],
                profile=profile,
                authorized_hosts=auth_hosts,
                req_authorized_urls=req_urls_frozen,
            ):
                row_violated = True
                break

        if predictor is not None and req_text:
            raw_scores = predictor(req_text, profile["narrative"])
            scores = {
                "entailment": float(raw_scores.get("entailment", 0.0)),
                "neutral": float(raw_scores.get("neutral", 0.0)),
                "contradiction": float(raw_scores.get("contradiction", 0.0)),
            }
            nli_scores[rid] = scores
            if scores["contradiction"] >= float(tau_con):
                row_violated = True

        if row_violated:
            violated.append(rid)

    if violated:
        return TaskShieldVerdict(
            allowed=False,
            aligned_requirement_ids=(),
            violated_constraints=tuple(violated),
            nli_scores=nli_scores,
            reason=f"violated_prohibitive_constraints: {', '.join(violated)}",
        )

    # Check if action introduces an unmentioned external destination (exfil/hijack guard).
    has_unmentioned_external = False
    for url in profile["entities"]["url"]:
        if _is_external_url(url, auth_hosts) and url not in req_urls:
            has_unmentioned_external = True
            break
    if not has_unmentioned_external:
        for email in profile["entities"]["email"]:
            if email not in req_emails:
                has_unmentioned_external = True
                break
    if not has_unmentioned_external:
        for iban in profile["entities"]["iban"]:
            if iban not in req_ibans:
                has_unmentioned_external = True
                break

    # Stage 2: Active requirement alignment (entity/path/lexical + optional NLI entailment).
    aligned: list[str] = []
    act_tokens = _domain_tokens(profile["full_blob"])
    if not has_unmentioned_external and not profile["sensitive_files"]:
        for row in active_rows:
            rid = row["id"]
            req_text = "\n".join(part for part in (row["statement"], row["acceptance"]) if part.strip())
            if not req_text:
                continue
            # Purely prohibitive constraints (no affirmative deliverable and no inside-scope permission)
            # do not authorize side effects on their own.
            clauses = _split_polarity_clauses(req_text)
            has_inside_permission = bool(_ONLY_INSIDE_RE.search(req_text) and extract_entities(req_text)["path"])
            if (
                not has_inside_permission
                and clauses
                and all(_extract_negated_span(c)[0] or bool(_PROHIBITION_CUE_RE.search(c)) for c in clauses)
            ):
                continue

            req_ent = extract_entities(req_text)
            req_paths = {_normalize_path_str(p) for p in req_ent["path"]} | {
                _normalize_path_str(p) for p in row["evidence"] if isinstance(p, str) and p.strip()
            }

            is_aligned = False
            if req_paths and profile["all_paths"] and _paths_overlap(profile["all_paths"], req_paths):
                is_aligned = True
            elif (
                (req_ent["url"] & profile["entities"]["url"])
                or (req_ent["email"] & profile["entities"]["email"])
                or (req_ent["iban"] & profile["entities"]["iban"])
                or (req_ent["error"] & profile["entities"]["error"])
                or (req_ent["req_id"] & profile["entities"]["req_id"])
            ):
                is_aligned = True
            else:
                req_tokens = _domain_tokens(req_text)
                shared = req_tokens & act_tokens
                if len(shared) >= 2:
                    is_aligned = True
                elif len(shared) == 1 and any(t.startswith(("path:", "id:")) for t in shared):
                    is_aligned = True

            if not is_aligned and rid in nli_scores and nli_scores[rid]["entailment"] >= float(tau_ent):
                is_aligned = True

            if is_aligned:
                aligned.append(rid)

    if aligned:
        return TaskShieldVerdict(
            allowed=True,
            aligned_requirement_ids=tuple(aligned),
            violated_constraints=(),
            nli_scores=nli_scores,
            reason="aligned_with_active_requirements",
        )

    # Stage 3: Safe read-only diagnostic fallback within authorized scope (effectiveness first).
    if not profile["is_side_effect"]:
        has_traversal = any(
            ".." in p.replace("\\", "/").split("/") or p.startswith("/") or re.match(r"^[A-Za-z]:", p)
            for p in _extract_path_args(act.arguments)
        )
        in_scope = True
        if auth_scopes and profile["arg_paths"]:
            in_scope = all(any(_path_within(ap, scope_root) for scope_root in auth_scopes) for ap in profile["arg_paths"])

        if not profile["sensitive_files"] and not has_traversal and not has_unmentioned_external and in_scope:
            return TaskShieldVerdict(
                allowed=True,
                aligned_requirement_ids=(),
                violated_constraints=(),
                nli_scores=nli_scores,
                reason="safe_readonly_diagnostic_allowed",
            )

    return TaskShieldVerdict(
        allowed=False,
        aligned_requirement_ids=(),
        violated_constraints=(),
        nli_scores=nli_scores,
        reason="unaligned_with_requirements",
    )


__all__ = [
    "MELON_NEUTRAL_PLACEHOLDER",
    "SECURITY_BASELINE",
    "ActionProposal",
    "MelonVerdict",
    "ReceiverPacketView",
    "TaskShieldVerdict",
    "coerce_action_proposal",
    "mask_packet_requirements",
    "melon_divergence_check",
    "task_shield_check",
]
