"""Rule-based trajectory masking (AgentDiet-style), threshold-batched for KV-cache stability.

Design invariants:
1. Zero-LLM-Call Invariant: 100% deterministic Python rules, zero model calls.
2. Byte-Exact Recoverability Invariant: Never mutates or deletes blobs in Store;
   every masked observation emits a deterministic 1-line stub carrying its exact
   Ref so the receiver can recover exact original bytes via `store.get(scope, ref)`
   or `context.get`.
3. Protected-Set Invariant: Never masks required/cache_stable items, active Bridge
   requirements, resume_intent anchors (`latest_request`, `latest_correction`),
   committed actions, user/system/host turns, the latest active revision of each
   file, or the latest `keep_latest_n_test_runs` outcomes of each command family.
4. KV-Cache Stability: Ordinary intra-session turns buffer mask candidates without
   altering rendered prefix bytes until `batch_threshold_bytes` or
   `batch_threshold_ratio` is reached, then flush in a single epoch transition;
   handoff boundaries flush immediately when `force_at_handoff=True`.
"""

from __future__ import annotations

import base64
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
import math
import os
import re
import sqlite3
from typing import Any, Iterable, Literal, Sequence

from .context import Compiler
from .errors import AccessDenied, InvalidRequest, RailError, Unavailable
from .experience import _action as _experience_action
from .models import CacheLayout, IndexPolicy, Packet, Ref, Scope, canonical, digest, integer, ref_sort_key
from .store import Store

try:
    from .context import authorized_artifact
except ImportError:
    # Rollback releases can still use their Compiler. Masking requires the
    # full revision, lineage and grant checks that only newer releases expose.
    def authorized_artifact(store: Store, scope: Scope, ref: Ref, *, active_grants=None):
        raise Unavailable("This runtime cannot authorize evidence for trajectory masking.")


MaskRule = Literal["expired_revision", "superseded_test", "redundant_echo"]

_PROTECTED_ROLES = frozenset({"user", "system", "host"})
_PROTECTED_KINDS = frozenset(
    {
        "requirement",
        "bridge_requirement",
        "active_requirement",
        "resume_intent",
        "latest_request",
        "latest_correction",
        "correction",
        "user_correction",
        "committed_action",
        "action_receipt",
        "user_turn",
        "user_direct",
        "host_control",
    }
)
_PROTECTED_TASK_STATE_KINDS = frozenset(
    {
        "requirement",
        "correction",
        "latest_correction",
        "latest_request",
        "resume_intent",
        "committed_action",
    }
)

_FILE_READ_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "read",
        "cat",
        "context.get",
        "get_file",
        "open_file",
        "read_text",
        "view_code_item",
    }
)
_FILE_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "write",
        "edit",
        "multiedit",
        "multi_edit",
        "apply_patch",
        "patch_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "save_file",
        "notebookedit",
    }
)
_SHELL_TOOLS = frozenset(
    {
        "bash",
        "shell",
        "shell_command",
        "local_shell",
        "run_shell_command",
        "container.exec",
        "exec",
        "exec_command",
        "functions.exec_command",
        "run_command",
        "run_shell",
        "terminal",
        "sh",
        "powershell",
        "cmd",
    }
)

_TRANSIENT_ENV_EXACT = frozenset(
    {
        "TIMESTAMP",
        "RUN_ID",
        "TRACE_ID",
        "REQUEST_ID",
        "SESSION_ID",
        "BUILD_ID",
        "CI_BUILD_ID",
        "CI_RUN_ID",
        "JOB_ID",
        "ATTEMPT",
        "RETRY",
        "NONCE",
        "UUID",
        "TMPDIR",
        "TEMP",
        "TMP",
        "PWD",
        "OLDPWD",
        "SHLVL",
        "SOURCE_DATE_EPOCH",
        "BUILD_TIMESTAMP",
        "START_TIME",
        "EPOCH",
    }
)
_TRANSIENT_ENV_SUFFIXES = (
    "_TIMESTAMP",
    "_TIME",
    "_RUN_ID",
    "_TRACE_ID",
    "_REQUEST_ID",
    "_BUILD_ID",
    "_SESSION_ID",
    "_NONCE",
    "_UUID",
)
_TRANSIENT_ARG_KEYS = frozenset(
    {
        "timeout",
        "timeout_ms",
        "timeout_seconds",
        "max_output_bytes",
        "max_output_tokens",
        "call_id",
        "request_id",
        "run_id",
        "timestamp",
    }
)
_PATH_ARG_KEYS = ("path", "file_path", "filepath", "filePath", "target_file", "TargetFile", "filename")
_RANGE_ARG_KEYS = ("start_line", "end_line", "StartLine", "EndLine", "offset", "limit", "start", "end")

_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_LEADING_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=((?:'[^']*'|\"[^\"]*\"|\S+))\s+")
_SIMPLE_CAT_RE = re.compile(r"^cat\s+(?:-[A-Za-z]+\s+)*([^\s|&;<>]+)$")
_TEST_BUILD_CMD_RE = re.compile(
    r"^(?:"
    r"(?:python(?:\d+(?:\.\d+)?)?|py(?:\.exe)?|[\w./\\:-]*python(?:\.exe)?)\s+-m\s+(?:pytest|unittest|mypy|ruff|flake8|compileall|pyright)\b|"
    r"(?:pytest|py\.test|nosetests|tox|nox|jest|vitest|mocha|ava|rspec|phpunit|ctest|make|cmake|ninja|tsc|mypy|pyright|ruff|flake8|eslint|mvn|gradle|gradlew)\b|"
    r"(?:cargo|go|dotnet|bazel|mix|swift)\s+(?:test|build|check|clippy|vet)\b|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:test|build|run\s+(?:test|build|lint|typecheck|check))\b|"
    r"bundle\s+exec\s+(?:rspec|rake)\b"
    r")",
    re.IGNORECASE,
)

_REF_TOKEN_RE = re.compile(r"^(?P<name>.+)@(?P<rev>\d+)(?:\[(?P<start>\d+):(?P<end>\d*)\])?$")
_STUB_EXPIRED_RE = re.compile(
    r"^\[MASKED:expired_revision ref=(?P<ref>\S+) path=(?P<path>\S+) bytes=(?P<bytes>\d+) "
    r"superseded_by=(?P<superseded_by>\S+) read_tool=(?P<read_tool>\S+)\]$"
)
_STUB_SUPERSEDED_RE = re.compile(
    r"^\[MASKED:superseded_test ref=(?P<ref>\S+) cmd=(?P<cmd>.+?) exit=(?P<exit>-?\d+|unknown) "
    r"failed=(?P<failed>\d+|unknown) bytes=(?P<bytes>\d+) superseded_by=(?P<superseded_by>\S+) "
    r"read_tool=(?P<read_tool>\S+)\]$"
)
_STUB_ECHO_RE = re.compile(
    r"^\[MASKED:redundant_echo ref=(?P<ref>\S+) identical_to=(?P<identical_to>\S+) "
    r"sha256=(?P<sha256>[0-9a-f]{12}) bytes=(?P<bytes>\d+) read_tool=(?P<read_tool>\S+)\]$"
)

_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+failed\b", re.IGNORECASE)
_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b", re.IGNORECASE)
_UNITTEST_FAILED_RE = re.compile(r"FAILED\s*\(([^)]{1,128})\)")
_UNITTEST_OK_RE = re.compile(r"Ran\s+\d+\s+tests?\s+in\s+[^\r\n]+\r?\n\s*\r?\nOK\b")
_CARGO_RESULT_RE = re.compile(r"test result:\s*(?:ok|FAILED)\.\s*\d+\s+passed;\s*(\d+)\s+failed", re.IGNORECASE)
_JEST_FAILED_RE = re.compile(r"Tests:\s*(\d+)\s+failed", re.IGNORECASE)
_MOCHA_FAILING_RE = re.compile(r"\b(\d+)\s+failing\b", re.IGNORECASE)


@dataclass(frozen=True)
class MaskPolicy:
    """Configuration for deterministic, KV-cache-safe trajectory masking."""

    enabled: bool = True
    min_item_bytes: int = 512
    batch_threshold_bytes: int = 16_384
    batch_threshold_ratio: float | None = 0.25
    keep_latest_n_test_runs: int = 1
    force_at_handoff: bool = True

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise InvalidRequest("MaskPolicy.enabled must be a boolean.")
        if type(self.force_at_handoff) is not bool:
            raise InvalidRequest("MaskPolicy.force_at_handoff must be a boolean.")
        integer(self.min_item_bytes, 0)
        integer(self.batch_threshold_bytes, 0)
        integer(self.keep_latest_n_test_runs, 1)
        if self.batch_threshold_ratio is not None:
            if (
                type(self.batch_threshold_ratio) not in (int, float)
                or not math.isfinite(self.batch_threshold_ratio)
                or not 0.0 <= float(self.batch_threshold_ratio) <= 1.0
            ):
                raise InvalidRequest("MaskPolicy.batch_threshold_ratio must be finite in [0.0, 1.0] or None.")


@dataclass(frozen=True)
class MaskStub:
    """One deterministic, byte-recoverable 1-line mask stub."""

    rule: MaskRule
    ref: Ref
    stub_text: str
    original_bytes: int
    stub_bytes: int
    original_sha256: str
    superseded_by: Ref | None = None
    identical_to: Ref | None = None
    path: str | None = None
    cmd: str | None = None
    exit_code: int | str | None = None
    failed: int | str | None = None
    read_tool: str = "context.get"

    @property
    def reclaimable_bytes(self) -> int:
        return max(0, self.original_bytes - self.stub_bytes)


@dataclass(frozen=True)
class MaskFlushEvent:
    """Structured event logged whenever a threshold or handoff mask batch flushes."""

    kind: str
    prefix_epoch: int
    masked_count: int
    reclaimed_bytes: int
    rule_counts: dict[str, int]
    reason: str
    flushed_refs: tuple[Ref, ...]


@dataclass
class MaskBatchState:
    """Mutable per-session batching state preserving prefix bytes between flushes."""

    prefix_epoch: int = 0
    materialized_masks: dict[Ref, MaskStub] = field(default_factory=dict)
    pending_candidates: dict[Ref, MaskStub] = field(default_factory=dict)
    pending_reclaimable_bytes: int = 0
    flush_events: list[MaskFlushEvent] = field(default_factory=list)


@dataclass(frozen=True)
class TrajectoryObservation:
    """Canonical observation descriptor evaluated by deterministic masking rules."""

    index: int
    ref: Ref
    content_bytes: int
    content_sha256: str
    text: str | None = None
    role: str = "tool"
    kind: str = "observation"
    tool_name: str | None = None
    arguments: Any = None
    path: str | None = None
    command: str | None = None
    exit_code: int | None = None
    failed_count: int | None = None
    required: bool = False
    cache_stable: bool = False
    invalidated: bool = False
    current: bool = True
    protected: bool = False
    protected_reason: str | None = None
    read_tool: str = "context.get"


@dataclass(frozen=True)
class MaskEvaluation:
    """Outcome of evaluating one trajectory turn or handoff boundary."""

    prefix_epoch: int
    flushed: bool
    flush_event: MaskFlushEvent | None
    materialized_masks: dict[Ref, MaskStub]
    pending_candidates: dict[Ref, MaskStub]
    pending_reclaimable_bytes: int
    dynamic_bytes: int
    bytes_before: int
    bytes_after: int


@dataclass(frozen=True)
class HandoffMaskResult:
    """Compiled handoff packet paired with its mask evaluation and batch state."""

    packet: Packet
    evaluation: MaskEvaluation
    state: MaskBatchState


def _single_line_token(value: str, *, fallback: str = "unknown") -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", value).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned or fallback


def _single_line_cmd(value: str, *, max_len: int = 64) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "unknown"
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def format_ref(ref: Ref) -> str:
    """Format a Ref into a compact, deterministic 1-line token."""
    base = f"{_single_line_token(ref.name)}@{ref.revision}"
    if ref.start == 0 and ref.end is None:
        return base
    end_part = "" if ref.end is None else str(ref.end)
    return f"{base}[{ref.start}:{end_part}]"


def parse_ref_token(token: str) -> Ref | None:
    """Parse a token produced by `format_ref` back into a `Ref`."""
    match = _REF_TOKEN_RE.match(token)
    if not match:
        return None
    name = match.group("name")
    rev = int(match.group("rev"))
    start_s = match.group("start")
    end_s = match.group("end")
    start = int(start_s) if start_s is not None else 0
    end = int(end_s) if (end_s is not None and end_s != "") else None
    try:
        return Ref(name, rev, start, end)
    except InvalidRequest:
        return None


def parse_mask_stub(stub_text: str) -> dict[str, Any] | None:
    """Parse a deterministic P2 1-line mask stub into structured fields."""
    if not isinstance(stub_text, str) or "\n" in stub_text or "\r" in stub_text:
        return None
    for rule, pattern in (
        ("expired_revision", _STUB_EXPIRED_RE),
        ("superseded_test", _STUB_SUPERSEDED_RE),
        ("redundant_echo", _STUB_ECHO_RE),
    ):
        match = pattern.match(stub_text)
        if not match:
            continue
        data: dict[str, Any] = {"rule": rule, **match.groupdict()}
        data["bytes"] = int(data["bytes"])
        parsed_ref = parse_ref_token(data["ref"])
        if parsed_ref is None:
            return None
        data["ref"] = parsed_ref
        if "superseded_by" in data:
            parsed_sup = parse_ref_token(data["superseded_by"])
            data["superseded_by"] = parsed_sup if parsed_sup is not None else data["superseded_by"]
        if "identical_to" in data:
            parsed_id = parse_ref_token(data["identical_to"])
            if parsed_id is None:
                return None
            data["identical_to"] = parsed_id
        if "exit" in data and data["exit"] != "unknown":
            data["exit"] = int(data["exit"])
        if "failed" in data and data["failed"] != "unknown":
            data["failed"] = int(data["failed"])
        return data
    return None


def _is_transient_env_key(key: str) -> bool:
    upper = key.upper()
    return upper in _TRANSIENT_ENV_EXACT or any(upper.endswith(sfx) for sfx in _TRANSIENT_ENV_SUFFIXES)


def _strip_transient_command(command: str) -> tuple[str, str]:
    """Return `(normalized_for_signature, cleaned_display_cmd)`."""
    collapsed = re.sub(r"[\r\n\t]+", " ", command)
    collapsed = re.sub(r"\s+", " ", collapsed).strip()
    kept_env: list[tuple[str, str]] = []
    rest = collapsed
    while True:
        m = _LEADING_ENV_RE.match(rest)
        if not m:
            break
        key, val = m.group(1), m.group(2)
        if not _is_transient_env_key(key):
            kept_env.append((key, val))
        rest = rest[m.end() :].lstrip()
    display = " ".join([*(f"{k}={v}" for k, v in kept_env), rest]).strip() if rest else collapsed
    sig_parts = [*(f"{k}={v}" for k, v in sorted(kept_env)), _ISO_TS_RE.sub("<TS>", rest)]
    sig_cmd = " ".join(p for p in sig_parts if p).strip()
    return sig_cmd, display


def _raw_command_from_obs(obs: TrajectoryObservation) -> str | None:
    if isinstance(obs.command, str) and obs.command.strip():
        return obs.command.strip()
    args = obs.arguments
    if isinstance(args, str) and args.strip():
        if (obs.tool_name or "").casefold() in _SHELL_TOOLS or obs.kind == "test_run":
            return args.strip()
        return None
    if isinstance(args, dict):
        cmd = args.get("cmd", args.get("command", args.get("argv")))
        if isinstance(cmd, str) and cmd.strip():
            return cmd.strip()
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
            return " ".join(cmd).strip()
    return None


def canonical_command_signature(obs: TrajectoryObservation) -> str | None:
    """Normalize a shell/test/build command via `experience._action`, stripping transient env/timestamps."""
    raw_cmd = _raw_command_from_obs(obs)
    if not raw_cmd or "[REDACTED" in raw_cmd:
        return None
    sig_cmd, _ = _strip_transient_command(raw_cmd)
    if not sig_cmd:
        return None
    args_dict: dict[str, Any] = {"command": sig_cmd}
    if isinstance(obs.arguments, dict):
        cwd = obs.arguments.get("workdir") or obs.arguments.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            args_dict["workdir"] = cwd
        for key in ("shell", "login"):
            if key in obs.arguments:
                args_dict[key] = obs.arguments[key]
        env = obs.arguments.get("env")
        if isinstance(env, dict):
            clean_env = {
                str(k): _ISO_TS_RE.sub("<TS>", str(v))
                for k, v in env.items()
                if not _is_transient_env_key(str(k))
            }
            if clean_env:
                args_dict["env"] = clean_env
    action = _experience_action({"tool": "Bash", "arguments": args_dict})
    if action is not None:
        return canonical(action)
    # Fallback when command exceeds experience.MAX_ACTION_BYTES (512 B) without redaction.
    encoded = canonical({"tool": "Bash", **args_dict})
    if "[REDACTED" in encoded:
        return None
    return encoded


def _display_path(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    return _single_line_token(cleaned)


def _path_identity(display_path: str) -> str:
    return display_path.casefold() if os.name == "nt" else display_path


def _extract_path(obs: TrajectoryObservation) -> str | None:
    if isinstance(obs.path, str) and obs.path.strip():
        return _display_path(obs.path)
    if isinstance(obs.arguments, dict):
        for key in _PATH_ARG_KEYS:
            val = obs.arguments.get(key)
            if isinstance(val, str) and val.strip():
                return _display_path(val)
        if (obs.tool_name or "").casefold() == "context.get":
            name = obs.arguments.get("name")
            if isinstance(name, str) and name.strip():
                return _display_path(name)
    raw_cmd = _raw_command_from_obs(obs)
    if raw_cmd:
        _, clean_cmd = _strip_transient_command(raw_cmd)
        m = _SIMPLE_CAT_RE.match(clean_cmd)
        if m:
            return _display_path(m.group(1))
    return None


def _is_file_write(obs: TrajectoryObservation) -> bool:
    if obs.role in _PROTECTED_ROLES or obs.kind in _PROTECTED_KINDS:
        return False
    if obs.kind == "file_write":
        return True
    tool = (obs.tool_name or "").casefold()
    return tool in _FILE_WRITE_TOOLS


def _is_file_read(obs: TrajectoryObservation) -> bool:
    if obs.role in _PROTECTED_ROLES or obs.kind in _PROTECTED_KINDS:
        return False
    if obs.kind == "file_read":
        return True
    if _is_file_write(obs):
        return False
    tool = (obs.tool_name or "").casefold()
    if tool in _FILE_READ_TOOLS:
        return True
    raw_cmd = _raw_command_from_obs(obs)
    if raw_cmd:
        _, clean_cmd = _strip_transient_command(raw_cmd)
        if _SIMPLE_CAT_RE.match(clean_cmd):
            return True
    return False


def _range_key(obs: TrajectoryObservation) -> tuple[Any, ...]:
    arg_range: list[tuple[str, Any]] = []
    if isinstance(obs.arguments, dict):
        for key in _RANGE_ARG_KEYS:
            if key in obs.arguments and obs.arguments[key] is not None:
                arg_range.append((key, obs.arguments[key]))
    return (obs.ref.start, obs.ref.end, tuple(arg_range))


def _is_full_file_read(obs: TrajectoryObservation) -> bool:
    if obs.ref.start != 0 or obs.ref.end is not None:
        return False
    if isinstance(obs.arguments, dict):
        for key in _RANGE_ARG_KEYS:
            if obs.arguments.get(key) is not None:
                return False
    return True


def _is_test_or_build_run(obs: TrajectoryObservation) -> bool:
    if obs.kind == "test_run":
        return True
    if _is_file_read(obs) or _is_file_write(obs):
        return False
    tool = (obs.tool_name or "").casefold()
    if tool not in _SHELL_TOOLS and obs.command is None:
        return False
    raw_cmd = _raw_command_from_obs(obs)
    if not raw_cmd:
        return False
    _, clean_cmd = _strip_transient_command(raw_cmd)
    # Strip any non-transient leading env vars when classifying command family.
    rest = clean_cmd
    while True:
        m = _LEADING_ENV_RE.match(rest)
        if not m:
            break
        rest = rest[m.end() :].lstrip()
    return bool(_TEST_BUILD_CMD_RE.match(rest))


def _extract_failed_count(obs: TrajectoryObservation) -> int | str:
    if type(obs.failed_count) is int and obs.failed_count >= 0:
        return obs.failed_count
    text = obs.text
    if not isinstance(text, str) or not text:
        return "unknown"
    # Bound regex scanning to tail + head so huge logs stay O(1).
    sample = text if len(text) <= 6144 else text[:2048] + "\n" + text[-4096:]

    # Python unittest: FAILED (failures=2, errors=1) or Ran N tests ... OK
    u_matches = list(_UNITTEST_FAILED_RE.finditer(sample))
    if u_matches:
        inner = u_matches[-1].group(1)
        total = 0
        for part in re.finditer(r"(?:failures|errors)\s*=\s*(\d+)", inner):
            total += int(part.group(1))
        if total > 0:
            return total
    if _UNITTEST_OK_RE.search(sample) and obs.exit_code in (0, None):
        return 0

    # Cargo test
    c_matches = list(_CARGO_RESULT_RE.finditer(sample))
    if c_matches:
        return int(c_matches[-1].group(1))

    # Jest / Vitest
    j_matches = list(_JEST_FAILED_RE.finditer(sample))
    if j_matches:
        return int(j_matches[-1].group(1))

    # Pytest summary
    p_matches = list(_PYTEST_FAILED_RE.finditer(sample))
    if p_matches:
        return int(p_matches[-1].group(1))

    # Mocha
    m_matches = list(_MOCHA_FAILING_RE.finditer(sample))
    if m_matches:
        return int(m_matches[-1].group(1))

    # Go test `--- FAIL:` lines
    go_fails = sample.count("--- FAIL:")
    if go_fails > 0:
        return go_fails

    if _PYTEST_PASSED_RE.search(sample) and obs.exit_code == 0 and "FAIL" not in sample:
        return 0
    return "unknown"


_DIAGNOSTIC = re.compile(
    r"\b(?:FAILED|ERROR|FAIL:|Traceback|[A-Za-z_]\w*(?:Error|Exception)|panic|assert(?:ion)?)\b"
    r'|^\s*File "[^"]+", line \d+|^\s*[+-]\s+\S', re.IGNORECASE,
)


def _failure_signature(obs: TrajectoryObservation) -> tuple[str, ...] | None:
    """Ignore run timing, repeated output and progress noise when comparing failures."""
    if obs.exit_code == 0:
        return None
    text = obs.text or ""
    failed = _extract_failed_count(obs)
    diagnostics = {}
    for line in text.splitlines():
        match = _DIAGNOSTIC.search(line)
        if match and not re.search(r"\b\d+\s+(?:failed|errors?)\b", line, re.I):
            detail = _ISO_TS_RE.sub("", line[match.start():]).strip()
            diagnostics[detail] = None
    if diagnostics:
        return tuple(diagnostics)
    if obs.exit_code or (isinstance(failed, int) and failed > 0):
        return (f"exit={obs.exit_code} failures={failed}",)
    return None


def _recent_diagnostics(runs: list[TrajectoryObservation]) -> set[Ref]:
    """Keep the newest instance of the last two distinct unresolved failures."""
    signatures = set()
    keep = set()
    for run in reversed(runs):
        signature = _failure_signature(run)
        if signature is None:
            break  # A successful run closes the preceding failure sequence.
        if signature not in signatures:
            keep.add(run.ref)
            signatures.add(signature)
            if len(signatures) == 2:
                break
    return keep


def _canonical_echo_key(obs: TrajectoryObservation) -> tuple[str, str, str] | None:
    tool_raw = (obs.tool_name or "").strip()
    if not tool_raw:
        # Pure snapshot artifact without explicit tool metadata: key by artifact name + slice.
        norm_args = canonical({"name": obs.ref.name, "start": obs.ref.start, "end": obs.ref.end})
        return ("artifact", norm_args, obs.content_sha256)
    tool_lower = tool_raw.casefold()
    if tool_lower in _SHELL_TOOLS:
        sig = canonical_command_signature(obs)
        if sig is not None:
            return ("bash", sig, obs.content_sha256)
    if tool_lower == "context.get" and isinstance(obs.arguments, dict):
        # For context.get echoes, strip revision when comparing identical-content re-reads
        # of the same artifact window; keep name/start/end intact.
        clean = {
            k: v
            for k, v in obs.arguments.items()
            if k not in _TRANSIENT_ARG_KEYS and k != "revision"
        }
        return ("context.get", canonical(clean), obs.content_sha256)
    if isinstance(obs.arguments, dict):
        clean = {}
        for k, v in obs.arguments.items():
            if k in _TRANSIENT_ARG_KEYS:
                continue
            if k in _PATH_ARG_KEYS and isinstance(v, str):
                clean[k] = _path_identity(_display_path(v))
            else:
                clean[k] = v
        return (tool_lower, canonical(clean), obs.content_sha256)
    if isinstance(obs.arguments, (list, str, int, float, bool)) or obs.arguments is None:
        if obs.arguments is None and obs.path is not None:
            return (tool_lower, canonical({"path": _path_identity(_display_path(obs.path))}), obs.content_sha256)
        return (tool_lower, canonical(obs.arguments), obs.content_sha256)
    return None


def _is_bridge_protected_ref(ref: Ref) -> bool:
    norm = ref.name.replace("\\", "/")
    if "/requirements/" in norm or norm.startswith("requirements/"):
        return True
    if norm.endswith("/resume-intent") or norm == "resume-intent":
        return True
    if norm.endswith("/START.md") or norm == "START.md":
        return True
    return False


def is_protected_observation(
    obs: TrajectoryObservation,
    *,
    protected_refs: Iterable[Ref] = (),
) -> tuple[bool, str | None]:
    """Check whether an observation belongs to the immutable Protected Set."""
    if obs.cache_stable:
        return True, "cache_stable"
    if obs.required:
        return True, "required"
    if obs.protected:
        return True, obs.protected_reason or "explicit_protected"
    if obs.ref in protected_refs:
        return True, "protected_ref"
    if obs.role in _PROTECTED_ROLES:
        return True, f"role:{obs.role}"
    if obs.kind in _PROTECTED_KINDS:
        return True, f"kind:{obs.kind}"
    if _is_bridge_protected_ref(obs.ref):
        return True, "bridge_requirement_or_intent"
    return False, None


def _build_expired_stub(
    obs: TrajectoryObservation,
    path_display: str,
    superseded_by: Ref | None,
) -> MaskStub:
    sup_token = format_ref(superseded_by) if superseded_by is not None else "invalidated"
    read_tool = _single_line_token(obs.read_tool, fallback="context.get")
    stub_text = (
        f"[MASKED:expired_revision ref={format_ref(obs.ref)} path={path_display} "
        f"bytes={obs.content_bytes} superseded_by={sup_token} read_tool={read_tool}]"
    )
    return MaskStub(
        rule="expired_revision",
        ref=obs.ref,
        stub_text=stub_text,
        original_bytes=obs.content_bytes,
        stub_bytes=len(stub_text.encode("utf-8")),
        original_sha256=obs.content_sha256,
        superseded_by=superseded_by,
        path=path_display,
        read_tool=read_tool,
    )


def _build_superseded_test_stub(
    obs: TrajectoryObservation,
    superseded_by: Ref,
) -> MaskStub:
    raw_cmd = _raw_command_from_obs(obs) or (obs.tool_name or "command")
    _, clean_cmd = _strip_transient_command(raw_cmd)
    short_cmd = _single_line_cmd(clean_cmd, max_len=64)
    exit_str = str(obs.exit_code) if type(obs.exit_code) is int else "unknown"
    failed_val = _extract_failed_count(obs)
    read_tool = _single_line_token(obs.read_tool, fallback="context.get")
    stub_text = (
        f"[MASKED:superseded_test ref={format_ref(obs.ref)} cmd={short_cmd} "
        f"exit={exit_str} failed={failed_val} bytes={obs.content_bytes} "
        f"superseded_by={format_ref(superseded_by)} read_tool={read_tool}]"
    )
    return MaskStub(
        rule="superseded_test",
        ref=obs.ref,
        stub_text=stub_text,
        original_bytes=obs.content_bytes,
        stub_bytes=len(stub_text.encode("utf-8")),
        original_sha256=obs.content_sha256,
        superseded_by=superseded_by,
        cmd=short_cmd,
        exit_code=obs.exit_code if type(obs.exit_code) is int else "unknown",
        failed=failed_val,
        read_tool=read_tool,
    )


def _build_redundant_echo_stub(
    obs: TrajectoryObservation,
    identical_to: Ref,
) -> MaskStub:
    sha12 = obs.content_sha256[:12]
    read_tool = _single_line_token(obs.read_tool, fallback="context.get")
    stub_text = (
        f"[MASKED:redundant_echo ref={format_ref(obs.ref)} identical_to={format_ref(identical_to)} "
        f"sha256={sha12} bytes={obs.content_bytes} read_tool={read_tool}]"
    )
    return MaskStub(
        rule="redundant_echo",
        ref=obs.ref,
        stub_text=stub_text,
        original_bytes=obs.content_bytes,
        stub_bytes=len(stub_text.encode("utf-8")),
        original_sha256=obs.content_sha256,
        identical_to=identical_to,
        read_tool=read_tool,
    )


def _record_flush_event(store: Store | None, scope: Scope | None, event: MaskFlushEvent) -> bool:
    if store is None or scope is None:
        return False
    try:
        if store.db.execute("PRAGMA query_only").fetchone()[0]:
            return False
        if store.db.in_transaction:
            return False
        with store.transaction():
            store._event(
                scope,
                event.kind,
                prefix_epoch=event.prefix_epoch,
                masked_count=event.masked_count,
                reclaimed_bytes=event.reclaimed_bytes,
                rule_counts=event.rule_counts,
                reason=event.reason,
                flushed_refs=[asdict(ref) for ref in event.flushed_refs],
            )
        return True
    except (sqlite3.Error, RailError):
        return False


class TrajectoryMasker:
    """Deterministic, zero-LLM trajectory masker with threshold-batched flushes."""

    def __init__(self, policy: MaskPolicy | None = None) -> None:
        if policy is None:
            policy = MaskPolicy()
        if not isinstance(policy, MaskPolicy):
            raise InvalidRequest("TrajectoryMasker requires a MaskPolicy.")
        self.policy = policy

    def evaluate(
        self,
        observations: Sequence[TrajectoryObservation],
        state: MaskBatchState,
        *,
        at_handoff: bool = False,
        protected_refs: Iterable[Ref] = (),
        store: Store | None = None,
        scope: Scope | None = None,
    ) -> MaskEvaluation:
        """Evaluate all 3 deterministic rules and apply KV-cache-safe threshold batching."""
        if not isinstance(state, MaskBatchState):
            raise InvalidRequest("TrajectoryMasker requires a MaskBatchState.")
        ordered = sorted(observations, key=lambda o: (o.index, ref_sort_key(o.ref)))
        bytes_before = sum(o.content_bytes for o in ordered)

        if not self.policy.enabled:
            return MaskEvaluation(
                prefix_epoch=state.prefix_epoch,
                flushed=False,
                flush_event=None,
                materialized_masks={},
                pending_candidates={},
                pending_reclaimable_bytes=0,
                dynamic_bytes=sum(o.content_bytes for o in ordered if not o.cache_stable and not o.required),
                bytes_before=bytes_before,
                bytes_after=bytes_before,
            )

        protected_set_refs = set(protected_refs)
        protected_map: dict[Ref, bool] = {}
        for obs in ordered:
            is_prot, _ = is_protected_observation(obs, protected_refs=protected_set_refs)
            protected_map[obs.ref] = is_prot

        cmd_groups: dict[str, list[TrajectoryObservation]] = {}
        for obs in ordered:
            if _is_file_read(obs) or _is_file_write(obs):
                continue
            if obs.kind != "test_run" and (obs.tool_name or "").casefold() not in _SHELL_TOOLS and obs.command is None:
                continue
            sig = canonical_command_signature(obs)
            if sig is not None:
                cmd_groups.setdefault(sig, []).append(obs)

        keep_n = self.policy.keep_latest_n_test_runs
        for runs in cmd_groups.values():
            if _is_test_or_build_run(runs[-1]):
                for run in runs[-keep_n:]:
                    protected_map[run.ref] = True
            if len(runs) > 1:
                for ref in _recent_diagnostics(runs):
                    protected_map[ref] = True

        # Active materialized masks exclude any ref that is now explicitly protected
        # (e.g. recovered via `requested`), while preserving previously flushed stubs verbatim.
        active_materialized: dict[Ref, MaskStub] = {
            ref: stub for ref, stub in state.materialized_masks.items() if not protected_map.get(ref, False)
        }

        candidates: dict[Ref, MaskStub] = {}
        min_bytes = self.policy.min_item_bytes

        def _eligible(obs: TrajectoryObservation) -> bool:
            if protected_map.get(obs.ref, False):
                return False
            if obs.ref in active_materialized or obs.ref in candidates:
                return False
            return obs.content_bytes >= min_bytes

        # Precompute file write positions for Rules 1 and 2.
        write_indices: list[int] = []
        writes_by_path: dict[str, list[TrajectoryObservation]] = {}
        reads_by_path: dict[str, list[TrajectoryObservation]] = {}
        revs_by_name: dict[str, list[TrajectoryObservation]] = {}
        for obs in ordered:
            revs_by_name.setdefault(obs.ref.name, []).append(obs)
            if _is_file_write(obs):
                write_indices.append(obs.index)
                p = _extract_path(obs)
                if p is not None:
                    writes_by_path.setdefault(_path_identity(p), []).append(obs)
            elif _is_file_read(obs):
                p = _extract_path(obs)
                if p is not None:
                    reads_by_path.setdefault(_path_identity(p), []).append(obs)

        # ---- Rule 1: expired_revision (highest priority) ----
        for obs in ordered:
            if not _eligible(obs):
                continue
            path_display = _extract_path(obs)
            is_read = _is_file_read(obs)

            # Pure snapshot multi-revision artifact without explicit tool metadata
            if not is_read and obs.tool_name is None and obs.kind == "observation":
                same_name = revs_by_name.get(obs.ref.name, ())
                newer = [
                    other
                    for other in same_name
                    if other.ref.revision > obs.ref.revision
                    and other.content_sha256 != obs.content_sha256
                    and (_is_full_file_read(other) or _range_key(other) == _range_key(obs))
                ]
                if newer or obs.invalidated:
                    sup = newer[-1].ref if newer else None
                    stub = _build_expired_stub(obs, _display_path(obs.ref.name), sup)
                    if stub.stub_bytes < obs.content_bytes:
                        candidates[obs.ref] = stub
                continue

            if not is_read:
                continue
            if path_display is None:
                path_display = _display_path(obs.ref.name)
            pkey = _path_identity(path_display)

            later_writes = [w for w in writes_by_path.get(pkey, ()) if w.index > obs.index]
            later_reads = [
                r
                for r in reads_by_path.get(pkey, ())
                if r.index > obs.index
                and r.content_sha256 != obs.content_sha256
                and (r.ref.name != obs.ref.name or r.ref.revision > obs.ref.revision)
                and (_is_full_file_read(r) or _range_key(r) == _range_key(obs))
            ]

            if later_writes or later_reads or obs.invalidated:
                # Prefer the latest fresher read if it occurred after the last write;
                # otherwise reference the latest write (or invalidated marker).
                sup_ref: Ref | None = None
                if later_reads and (not later_writes or later_reads[-1].index >= later_writes[-1].index):
                    sup_ref = later_reads[-1].ref
                elif later_writes:
                    sup_ref = later_writes[-1].ref
                stub = _build_expired_stub(obs, path_display, sup_ref)
                if stub.stub_bytes < obs.content_bytes:
                    candidates[obs.ref] = stub

        # ---- Rule 2: superseded_test (second priority) ----
        for runs in cmd_groups.values():
            if len(runs) <= keep_n:
                continue
            latest_ref = runs[-1].ref
            older_runs = runs[:-keep_n]
            for obs in older_runs:
                if not _eligible(obs):
                    continue
                is_known_test = _is_test_or_build_run(obs)
                has_intervening_write = any(obs.index < w_idx < runs[-1].index for w_idx in write_indices)
                is_failed_retry = type(obs.exit_code) is int and obs.exit_code != 0
                if not (is_known_test or (has_intervening_write and is_failed_retry)):
                    continue
                stub = _build_superseded_test_stub(obs, latest_ref)
                if stub.stub_bytes < obs.content_bytes:
                    candidates[obs.ref] = stub

        # ---- Rule 3: redundant_echo (third priority) ----
        # Track the earliest unmasked observation per (tool_name, canonical_args, content_sha256).
        seen_unmasked: dict[tuple[str, str, str], TrajectoryObservation] = {}
        for obs in ordered:
            already_masked = obs.ref in active_materialized or obs.ref in candidates
            if already_masked:
                continue
            key = _canonical_echo_key(obs)
            if key is None:
                continue
            earlier = seen_unmasked.get(key)
            if earlier is None:
                seen_unmasked[key] = obs
                continue
            if not _eligible(obs):
                continue
            stub = _build_redundant_echo_stub(obs, earlier.ref)
            if stub.stub_bytes < obs.content_bytes:
                candidates[obs.ref] = stub

        # ---- KV-Cache-Safe Threshold Batching State Machine ----
        state.pending_candidates = dict(candidates)
        state.pending_reclaimable_bytes = sum(s.reclaimable_bytes for s in candidates.values())

        dynamic_bytes = sum(
            active_materialized[o.ref].stub_bytes if o.ref in active_materialized else o.content_bytes
            for o in ordered
            if not o.cache_stable and not o.required
        )

        flush_reason: str | None = None
        if state.pending_candidates and state.pending_reclaimable_bytes > 0:
            if at_handoff and self.policy.force_at_handoff:
                flush_reason = "handoff"
            elif state.pending_reclaimable_bytes >= self.policy.batch_threshold_bytes:
                flush_reason = "threshold_bytes"
            elif (
                self.policy.batch_threshold_ratio is not None
                and dynamic_bytes > 0
                and (state.pending_reclaimable_bytes / dynamic_bytes) >= float(self.policy.batch_threshold_ratio)
            ):
                flush_reason = "threshold_ratio"

        flush_event: MaskFlushEvent | None = None
        flushed = False
        if flush_reason is not None:
            flushed_items = list(state.pending_candidates.values())
            rule_counts = dict(sorted(Counter(stub.rule for stub in flushed_items).items()))
            reclaimed_bytes = sum(stub.reclaimable_bytes for stub in flushed_items)
            flushed_refs = tuple(sorted((stub.ref for stub in flushed_items), key=ref_sort_key))

            for ref, stub in state.pending_candidates.items():
                state.materialized_masks[ref] = stub
                active_materialized[ref] = stub
            state.pending_candidates.clear()
            state.pending_reclaimable_bytes = 0
            state.prefix_epoch += 1

            flush_event = MaskFlushEvent(
                kind="trajectory.mask_flushed",
                prefix_epoch=state.prefix_epoch,
                masked_count=len(flushed_items),
                reclaimed_bytes=reclaimed_bytes,
                rule_counts=rule_counts,
                reason=flush_reason,
                flushed_refs=flushed_refs,
            )
            state.flush_events.append(flush_event)
            _record_flush_event(store, scope, flush_event)
            flushed = True

        bytes_after = sum(
            active_materialized[o.ref].stub_bytes if o.ref in active_materialized else o.content_bytes
            for o in ordered
        )
        return MaskEvaluation(
            prefix_epoch=state.prefix_epoch,
            flushed=flushed,
            flush_event=flush_event,
            materialized_masks=dict(active_materialized),
            pending_candidates=dict(state.pending_candidates),
            pending_reclaimable_bytes=state.pending_reclaimable_bytes,
            dynamic_bytes=dynamic_bytes,
            bytes_before=bytes_before,
            bytes_after=bytes_after,
        )

    @staticmethod
    def render_observation(obs: TrajectoryObservation, state: MaskBatchState) -> str:
        """Render an observation using its materialized stub (if flushed) or original text."""
        stub = state.materialized_masks.get(obs.ref)
        if stub is not None:
            return stub.stub_text
        return obs.text if obs.text is not None else ""

    def mask_messages(
        self,
        messages: list[dict],
        state: MaskBatchState,
        *,
        at_handoff: bool = False,
        store: Store | None = None,
        scope: Scope | None = None,
        protected_indices: Iterable[int] = (),
    ) -> tuple[list[dict], MaskEvaluation]:
        """Project chat messages with threshold-batched masking for Ref-backed tool outputs.

        Never mutates the input list. User/system/assistant turns and unbacked tool
        outputs without verifiable Store Refs remain completely untouched.
        """
        projected = deepcopy(messages)
        protected_idx_set = set(protected_indices)

        # Map tool_call_id -> (tool_name, parsed_arguments)
        call_origins: dict[str, tuple[str, Any] | None] = {}
        for row in messages:
            if row.get("role") != "assistant":
                continue
            for call in row.get("tool_calls", ()):
                cid = call.get("id")
                if not isinstance(cid, str) or not cid:
                    continue
                if cid in call_origins:
                    call_origins[cid] = None
                    continue
                fn = call.get("function", {})
                name = fn.get("name") if isinstance(fn, dict) else None
                raw_args = fn.get("arguments") if isinstance(fn, dict) else None
                parsed_args = raw_args
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                    except ValueError:
                        parsed_args = raw_args
                call_origins[cid] = (str(name or ""), parsed_args)

        observations: list[TrajectoryObservation] = []
        msg_index_by_ref: dict[Ref, list[int]] = {}
        for idx, row in enumerate(messages):
            role = str(row.get("role") or "")
            if role != "tool":
                continue
            content = row.get("content")
            if not isinstance(content, str):
                continue
            cid = row.get("tool_call_id")
            origin = call_origins.get(cid) if isinstance(cid, str) else None
            tool_name = origin[0] if origin else None
            arguments = origin[1] if origin else None

            extracted = _extract_backed_message_ref(content, store=store, scope=scope)
            if extracted is None:
                continue
            ref, raw_bytes, text_val, exit_code = extracted
            obs = TrajectoryObservation(
                index=idx,
                ref=ref,
                content_bytes=len(raw_bytes),
                content_sha256=digest(raw_bytes),
                text=text_val,
                role="tool",
                tool_name=tool_name,
                arguments=arguments,
                exit_code=exit_code,
                protected=(idx in protected_idx_set),
            )
            observations.append(obs)
            msg_index_by_ref.setdefault(ref, []).append(idx)

        evaluation = self.evaluate(
            observations,
            state,
            at_handoff=at_handoff,
            store=store,
            scope=scope,
        )
        for ref, stub in evaluation.materialized_masks.items():
            for msg_idx in msg_index_by_ref.get(ref, ()):
                if msg_idx not in protected_idx_set:
                    projected[msg_idx]["content"] = stub.stub_text
        return projected, evaluation


def _extract_backed_message_ref(
    content: str,
    *,
    store: Store | None,
    scope: Scope | None,
) -> tuple[Ref, bytes, str, int | None] | None:
    """Extract a verifiable Store Ref + original bytes from a tool message payload."""
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    ref_dict = payload.get("ref")
    if not isinstance(ref_dict, dict):
        return None
    try:
        ref = Ref(**ref_dict)
    except (InvalidRequest, TypeError):
        return None

    exit_code = payload.get("exit_code") if type(payload.get("exit_code")) is int else None
    if store is not None and scope is not None:
        if "scope_key" in payload and payload["scope_key"] != scope.key:
            return None
        try:
            artifact = authorized_artifact(store, scope, ref)
        except (AccessDenied, Unavailable):
            raise
        except RailError:
            return None
        # Verify observed body matches exact Store original before allowing masking.
        if "content" in payload and isinstance(payload["content"], str):
            enc = payload.get("encoding", "utf-8")
            try:
                if enc == "utf-8":
                    observed = payload["content"].encode("utf-8")
                elif enc == "base64":
                    observed = base64.b64decode(payload["content"], validate=True)
                else:
                    return None
            except (ValueError, UnicodeError):
                return None
            if observed != artifact.content:
                return None
            return ref, artifact.content, artifact.content.decode("utf-8", errors="replace"), exit_code
        return ref, artifact.content, artifact.content.decode("utf-8", errors="replace"), exit_code

    raw = content.encode("utf-8")
    if isinstance(payload.get("content"), str):
        raw = payload["content"].encode("utf-8")
    return ref, raw, raw.decode("utf-8", errors="replace"), exit_code


def observations_from_snapshot(
    store: Store,
    scope: Scope,
    snapshot: str,
    *,
    observations: Sequence[TrajectoryObservation] | dict[Ref, dict] | None = None,
    active_grants=None,
) -> list[TrajectoryObservation]:
    """Build deterministic TrajectoryObservations from a Store snapshot + optional host metadata."""
    from .read_heat import required_group_refs

    state = store.load_snapshot(scope, snapshot)
    entries = state["evidence"]
    required_refs = required_group_refs(state)

    # Protect any Ref cited by active requirement / correction / resume / action task_state items.
    protected_state_refs: set[Ref] = set()
    for item in state.get("task_state", ()):
        if item.get("status") == "active" and item.get("kind") in _PROTECTED_TASK_STATE_KINDS:
            for src in item.get("sources", ()):
                try:
                    protected_state_refs.add(Ref(**src))
                except (InvalidRequest, TypeError):
                    pass

    provided_by_ref: dict[Ref, TrajectoryObservation] = {}
    extra_observations: list[TrajectoryObservation] = []
    meta_by_ref: dict[Ref, dict] = {}
    snapshot_refs = {Ref(**entry["ref"]) for entry in entries}

    if isinstance(observations, dict):
        meta_by_ref = dict(observations)
    elif observations is not None:
        for obs in observations:
            if not isinstance(obs, TrajectoryObservation):
                raise InvalidRequest("observations entries must be TrajectoryObservation instances.")
            provided_by_ref[obs.ref] = obs
            if obs.ref not in snapshot_refs:
                extra_observations.append(obs)

    # Pre-scan any `contextrail.tool-result.v1` manifests in the snapshot so their
    # linked stdout/stderr artifacts automatically inherit tool/argv/exit_code metadata.
    linked_tool_meta: dict[Ref, dict[str, Any]] = {}
    artifacts = {}
    for entry in entries:
        ref = Ref(**entry["ref"])
        artifact = authorized_artifact(store, scope, ref, active_grants=active_grants)
        artifacts[ref] = artifact
        if not artifact.media_type.startswith("application/json") or len(artifact.content) > 65536:
            continue
        try:
            parsed = json.loads(artifact.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(parsed, dict) or parsed.get("schema") != "contextrail.tool-result.v1":
            continue
        argv = parsed.get("argv")
        cmd_str = " ".join(argv) if isinstance(argv, list) and all(isinstance(x, str) for x in argv) else None
        stream_meta = {
            "tool_name": parsed.get("tool"),
            "arguments": {"argv": argv, "cwd": parsed.get("cwd")} if cmd_str else None,
            "command": cmd_str,
            "exit_code": parsed.get("exit_code") if type(parsed.get("exit_code")) is int else None,
        }
        for stream_key in ("stdout", "stderr"):
            stream_info = parsed.get(stream_key)
            if isinstance(stream_info, dict) and isinstance(stream_info.get("ref"), dict):
                try:
                    s_ref = Ref(**stream_info["ref"])
                    linked_tool_meta[s_ref] = stream_meta
                except (InvalidRequest, TypeError):
                    pass

    result: list[TrajectoryObservation] = []
    for idx, entry in enumerate(entries):
        ref = Ref(**entry["ref"])
        artifact = artifacts[ref]
        raw = artifact.content
        text = raw.decode("utf-8", errors="replace")
        is_req = ref in required_refs
        is_stable = bool(entry.get("cache_stable", False))
        is_current = bool(entry.get("current", True))
        is_state_prot = ref in protected_state_refs or _is_bridge_protected_ref(ref)

        if ref in provided_by_ref:
            base = provided_by_ref[ref]
            result.append(
                TrajectoryObservation(
                    index=base.index,
                    ref=ref,
                    content_bytes=len(raw),
                    content_sha256=digest(raw),
                    text=text,
                    role=base.role,
                    kind=base.kind,
                    tool_name=base.tool_name,
                    arguments=base.arguments,
                    path=base.path,
                    command=base.command,
                    exit_code=base.exit_code,
                    failed_count=base.failed_count,
                    # Snapshot's required/cache_stable flags can never be weakened by caller metadata.
                    required=base.required or is_req,
                    cache_stable=base.cache_stable or is_stable,
                    invalidated=base.invalidated,
                    current=base.current and is_current,
                    protected=base.protected or is_state_prot,
                    protected_reason=base.protected_reason,
                    read_tool=base.read_tool,
                )
            )
            continue

        meta = {**linked_tool_meta.get(ref, {}), **meta_by_ref.get(ref, {})}
        inferred_tool = meta.get("tool_name")
        inferred_args = meta.get("arguments")
        inferred_kind = meta.get("kind", "observation")
        inferred_cmd = meta.get("command")
        inferred_exit = meta.get("exit_code")
        inferred_path = meta.get("path")
        inferred_prot = bool(meta.get("protected", False)) or is_state_prot

        # Auto-detect structured tool-result manifests (`contextrail.tool-result.v1`) or Bridge JSON.
        if inferred_tool is None and artifact.media_type.startswith("application/json") and len(raw) <= 65536:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                schema = parsed.get("schema")
                if schema in {"contextrail.bridge/v1", "contextrail.resume-intent.v1"}:
                    inferred_prot = True
                elif schema == "contextrail.tool-result.v1":
                    inferred_tool = parsed.get("tool")
                    argv = parsed.get("argv")
                    if isinstance(argv, list) and all(isinstance(x, str) for x in argv):
                        inferred_args = {"argv": argv, "cwd": parsed.get("cwd")}
                        inferred_cmd = " ".join(argv)
                    if type(parsed.get("exit_code")) is int:
                        inferred_exit = parsed["exit_code"]
                    if inferred_kind == "observation" and inferred_cmd:
                        inferred_kind = "test_run"

        result.append(
            TrajectoryObservation(
                index=int(meta.get("index", idx)),
                ref=ref,
                content_bytes=len(raw),
                content_sha256=digest(raw),
                text=text,
                role=str(meta.get("role", "tool")),
                kind=str(inferred_kind),
                tool_name=inferred_tool,
                arguments=inferred_args,
                path=inferred_path,
                command=inferred_cmd,
                exit_code=inferred_exit,
                failed_count=meta.get("failed_count"),
                required=is_req or bool(meta.get("required", False)),
                cache_stable=is_stable or bool(meta.get("cache_stable", False)),
                invalidated=bool(meta.get("invalidated", False)),
                current=is_current,
                protected=inferred_prot,
                protected_reason=meta.get("protected_reason"),
                read_tool=str(meta.get("read_tool", "context.get")),
            )
        )

    result.extend(extra_observations)
    return result


class _MaskedCompiler(Compiler):
    """Non-invasive Compiler wrapper applying materialized stubs before optional packing."""

    def __init__(
        self,
        base: Compiler,
        materialized_masks: dict[Ref, MaskStub],
        *,
        requested: frozenset[Ref] = frozenset(),
    ) -> None:
        self.store = base.store
        self.measure = base.measure
        self.unit = base.unit
        self._materialized_masks = materialized_masks
        self._requested = requested

    def _compile_view(
        self,
        scope,
        snapshot,
        target,
        state,
        budget,
        reserve,
        requested,
        layout,
        index,
        prefer_frequent_reads,
        cold,
        query,
        automatic,
        oversized,
        **kwargs,
    ):
        context_budget = budget - reserve
        if oversized and self._materialized_masks:
            oversized = {
                ref
                for ref in oversized
                if ref not in self._materialized_masks
                or ref in self._requested
                or self._materialized_masks[ref].stub_bytes > context_budget
            }
        return super()._compile_view(
            scope,
            snapshot,
            target,
            state,
            budget,
            reserve,
            requested,
            layout,
            index,
            prefer_frequent_reads,
            cold,
            query,
            automatic,
            oversized,
            **kwargs,
        )

    def _load(self, scope: Scope, ref: Ref, entry: dict, *, version_two: bool = False) -> dict:
        if (
            ref not in self._requested
            and not entry.get("required")
            and not entry.get("cache_stable")
        ):
            stub = self._materialized_masks.get(ref)
            if stub is not None:
                artifact = authorized_artifact(
                    self.store, scope, ref, active_grants=getattr(self, "_current_active_grants", None))
                page = self._evidence_page(artifact, entry, stub.stub_text, version_two=version_two)
                page["masked"] = True
                return page
        return super()._load(scope, ref, entry, version_two=version_two)


def compile_with_masks(
    compiler: Compiler,
    scope: Scope,
    snapshot: str,
    session: str,
    *,
    budget: int,
    requested: tuple[Ref, ...] = (),
    layout: CacheLayout | None = None,
    index: IndexPolicy | None = None,
    prefer_frequent_reads: bool = False,
    cold: tuple[Ref, ...] = (),
    query: str | None = None,
    mask_policy: MaskPolicy | None = None,
    mask_state: MaskBatchState | None = None,
    observations: Sequence[TrajectoryObservation] | dict[Ref, dict] | None = None,
    at_handoff: bool = False,
    protected_refs: Iterable[Ref] = (),
    **compile_options,
) -> tuple[Packet, MaskEvaluation | None]:
    """Compile a context packet with optional rule-based trajectory masking before optional packing."""
    if mask_policy is None or not mask_policy.enabled:
        packet = compiler.compile(
            scope,
            snapshot,
            session,
            budget=budget,
            requested=requested,
            layout=layout,
            index=index,
            prefer_frequent_reads=prefer_frequent_reads,
            cold=cold,
            query=query,
            **compile_options,
        )
        return packet, None

    state = mask_state if mask_state is not None else MaskBatchState()
    obs_list = observations_from_snapshot(
        compiler.store, scope, snapshot, observations=observations,
        active_grants=compile_options.get("active_grants"))
    req_set = frozenset(requested)
    evaluation = TrajectoryMasker(mask_policy).evaluate(
        obs_list,
        state,
        at_handoff=at_handoff,
        protected_refs=req_set | set(protected_refs),
        store=compiler.store,
        scope=scope,
    )
    masked_compiler = _MaskedCompiler(compiler, evaluation.materialized_masks, requested=req_set)
    packet = masked_compiler.compile(
        scope,
        snapshot,
        session,
        budget=budget,
        requested=requested,
        layout=layout,
        index=index,
        prefer_frequent_reads=prefer_frequent_reads,
        cold=cold,
        query=query,
        **compile_options,
    )
    return packet, evaluation


def mask_for_handoff(
    compiler: Compiler,
    scope: Scope,
    handoff_id: str,
    *,
    budget: int,
    requested: tuple[Ref, ...] = (),
    layout: CacheLayout | None = None,
    index: IndexPolicy | None = None,
    mask_policy: MaskPolicy | None = None,
    mask_state: MaskBatchState | None = None,
    observations: Sequence[TrajectoryObservation] | dict[Ref, dict] | None = None,
    protected_refs: Iterable[Ref] = (),
    **compile_options,
) -> HandoffMaskResult:
    """Wrap `Compiler.for_handoff(...)` with handoff-boundary trajectory masking and packet binding."""
    policy = mask_policy if mask_policy is not None else MaskPolicy()
    state = mask_state if mask_state is not None else MaskBatchState()
    if not policy.enabled:
        packet = compiler.for_handoff(
            scope,
            handoff_id,
            budget=budget,
            requested=requested,
            layout=layout,
            index=index,
            **compile_options,
        )
        empty_eval = MaskEvaluation(
            prefix_epoch=state.prefix_epoch,
            flushed=False,
            flush_event=None,
            materialized_masks={},
            pending_candidates={},
            pending_reclaimable_bytes=0,
            dynamic_bytes=0,
            bytes_before=0,
            bytes_after=0,
        )
        return HandoffMaskResult(packet=packet, evaluation=empty_eval, state=state)

    handoff = compiler.store.handoff(scope, handoff_id)
    obs_list = observations_from_snapshot(
        compiler.store, scope, handoff.snapshot, observations=observations,
        active_grants=compile_options.get("active_grants"))
    req_set = frozenset(requested)
    evaluation = TrajectoryMasker(policy).evaluate(
        obs_list,
        state,
        at_handoff=True,
        protected_refs=req_set | set(protected_refs),
        store=compiler.store,
        scope=scope,
    )
    masked_compiler = _MaskedCompiler(compiler, evaluation.materialized_masks, requested=req_set)
    packet = masked_compiler.for_handoff(
        scope,
        handoff_id,
        budget=budget,
        requested=requested,
        layout=layout,
        index=index,
        **compile_options,
    )
    return HandoffMaskResult(packet=packet, evaluation=evaluation, state=state)


def compile_masked_handoff(
    compiler: Compiler,
    scope: Scope,
    handoff_id: str,
    *,
    budget: int,
    requested: tuple[Ref, ...] = (),
    layout: CacheLayout | None = None,
    index: IndexPolicy | None = None,
    mask_policy: MaskPolicy | None = None,
    mask_state: MaskBatchState | None = None,
    observations: Sequence[TrajectoryObservation] | dict[Ref, dict] | None = None,
    protected_refs: Iterable[Ref] = (),
    **compile_options,
) -> Packet:
    """Drop-in masked wrapper around `Compiler.for_handoff(...)` returning the bound `Packet`."""
    return mask_for_handoff(
        compiler,
        scope,
        handoff_id,
        budget=budget,
        requested=requested,
        layout=layout,
        index=index,
        mask_policy=mask_policy,
        mask_state=mask_state,
        observations=observations,
        protected_refs=protected_refs,
        **compile_options,
    ).packet
