"""S4: Host config trust surface auditing and CVE version checks.

Security baseline: A2ABreak v2.0 (experimental, pending project validation)
- A2AB-15: Tool ecosystem, host configuration supply chain & confused-deputy defense

Enforces:
- Distribution tree audit rejecting repo-local `.claude/`, `.codex/`, `.mcp.json`,
  `.env*`, and secret files before packaging/distribution.
- Host client SemVer checks flagging Claude Code < 1.0.111 (CVE-2025-59536) and
  Codex CLI <= 0.23.0 (CVE-2025-61260).
"""

from __future__ import annotations

from pathlib import Path
import re

from .errors import AccessDenied, InvalidRequest

FORBIDDEN_HOST_CONFIG_DIRS = frozenset({".claude", ".codex"})
FORBIDDEN_HOST_CONFIG_FILES = frozenset({".mcp.json"})
SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
FORBIDDEN_SECRET_FILENAMES = frozenset(
    {
        ".env",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "bundle-hmac.key",
    }
)
FORBIDDEN_SECRET_SUFFIXES = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".secret", ".dpapi"}
)

CLAUDE_MIN_SAFE_VERSION = (1, 0, 111)
CODEX_MAX_VULNERABLE_VERSION = (0, 23, 0)

_SEMVER_RE = re.compile(
    r"(?<![0-9A-Za-z._-])v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?"
)


def _semver_key(version_str: str) -> tuple[int, int, int, int, tuple]:
    """Parse a SemVer string into a comparable tuple respecting SemVer 2.0 prerelease order."""
    if not isinstance(version_str, str) or not version_str.strip():
        raise InvalidRequest("Client version must be a nonempty string.")
    match = _SEMVER_RE.search(version_str.strip())
    if not match:
        raise InvalidRequest(f"Unable to parse semantic version: {version_str!r}")
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    pre = match.group("prerelease")
    if pre is None:
        return (major, minor, patch, 1, ())
    parts = []
    for ident in pre.split("."):
        if ident.isdigit():
            parts.append((0, int(ident), ""))
        else:
            parts.append((1, 0, ident))
    return (major, minor, patch, 0, tuple(parts))


def parse_semver(version_str: str) -> dict:
    """Parse a host client version string into normalized SemVer components."""
    key = _semver_key(version_str)
    match = _SEMVER_RE.search(version_str.strip())
    assert match is not None
    normalized = f"{key[0]}.{key[1]}.{key[2]}"
    if match.group("prerelease"):
        normalized += "-" + match.group("prerelease")
    return {
        "raw": version_str,
        "normalized": normalized,
        "major": key[0],
        "minor": key[1],
        "patch": key[2],
        "prerelease": match.group("prerelease"),
        "sort_key": key,
    }


def check_host_client_versions(
    *,
    claude_version: str | None = None,
    codex_version: str | None = None,
) -> dict:
    """Check Claude Code and Codex CLI versions against known repo-config trust CVEs.

    - Claude Code < 1.0.111: CVE-2025-59536 (repo-local hooks executed before trust dialog)
    - Codex CLI <= 0.23.0: CVE-2025-61260 (implicit trust of repo-local .codex/config.toml & MCP)
    """
    warnings: list[dict] = []
    checked: dict[str, str | None] = {"claude": None, "codex": None}

    if claude_version is not None:
        parsed = parse_semver(claude_version)
        checked["claude"] = parsed["normalized"]
        min_safe_key = (*CLAUDE_MIN_SAFE_VERSION, 1, ())
        if parsed["sort_key"] < min_safe_key:
            warnings.append(
                {
                    "client": "claude",
                    "version": parsed["normalized"],
                    "cve": "CVE-2025-59536",
                    "severity": "high",
                    "minimum_safe_version": "1.0.111",
                    "summary": (
                        "Claude Code < 1.0.111 executes repo-local hooks before the trust dialog "
                        "(CVE-2025-59536). Upgrade to >= 1.0.111 and keep Hook/MCP wiring user-level."
                    ),
                }
            )

    if codex_version is not None:
        parsed = parse_semver(codex_version)
        checked["codex"] = parsed["normalized"]
        max_vuln_key = (*CODEX_MAX_VULNERABLE_VERSION, 1, ())
        if parsed["sort_key"] <= max_vuln_key:
            warnings.append(
                {
                    "client": "codex",
                    "version": parsed["normalized"],
                    "cve": "CVE-2025-61260",
                    "severity": "high",
                    "minimum_safe_version": "0.23.1",
                    "summary": (
                        "Codex CLI <= 0.23.0 implicitly trusts repo-local .codex/config.toml and MCP "
                        "configuration (CVE-2025-61260). Upgrade past 0.23.0 and keep config user-level."
                    ),
                }
            )

    supplied = any(version is not None for version in checked.values())
    return {
        "status": "checked" if supplied else "unchecked",
        "safe": not warnings if supplied else None,
        "warnings": warnings,
        "checked": checked,
        "baseline": "A2ABreak v2.0 (A2AB-15)",
    }


def _classify_path(rel_parts: tuple[str, ...], extra_forbidden: frozenset[str]) -> dict | None:
    lowered_parts = tuple(p.lower() for p in rel_parts)
    basename = lowered_parts[-1]
    rel_posix = "/".join(rel_parts)

    if any(part in FORBIDDEN_HOST_CONFIG_DIRS for part in lowered_parts):
        return {
            "path": rel_posix,
            "category": "repo_local_host_config",
            "rule": "forbidden_host_config_dir",
            "cve": "CVE-2025-59536/CVE-2025-61260",
        }
    if basename in FORBIDDEN_HOST_CONFIG_FILES:
        return {
            "path": rel_posix,
            "category": "repo_local_host_config",
            "rule": "forbidden_repo_mcp_json",
            "cve": "CVE-2025-59536/CVE-2025-61260",
        }
    if basename == ".env" or (basename.startswith(".env.") and basename not in SAFE_ENV_TEMPLATES):
        return {
            "path": rel_posix,
            "category": "env_file",
            "rule": "forbidden_env_file",
        }
    if basename in FORBIDDEN_SECRET_FILENAMES or any(basename.endswith(sfx) for sfx in FORBIDDEN_SECRET_SUFFIXES):
        return {
            "path": rel_posix,
            "category": "secret_file",
            "rule": "forbidden_secret_artifact",
        }
    if basename in extra_forbidden or rel_posix.lower() in extra_forbidden:
        return {
            "path": rel_posix,
            "category": "custom_forbidden",
            "rule": "extra_forbidden",
        }
    return None


def audit_distribution_tree(
    root: str | Path,
    *,
    extra_forbidden: tuple[str, ...] | list[str] = (),
    strict: bool = False,
) -> dict:
    """Scan a packaging/distribution directory and fail if forbidden host configs or secrets appear."""
    base = Path(root).resolve()
    if not base.exists() or not base.is_dir():
        raise InvalidRequest(f"Distribution root must be an existing directory: {base}")

    extra_set = frozenset(str(item).lower() for item in extra_forbidden)
    findings: list[dict] = []
    checked_files = 0

    for entry in sorted(base.rglob("*")):
        rel = entry.relative_to(base)
        rel_parts = rel.parts
        if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()):
            if not entry.resolve().is_relative_to(base):
                findings.append(
                    {
                        "path": rel.as_posix(),
                        "category": "symlink_escape",
                        "rule": "symlink_outside_distribution_root",
                    }
                )
                continue
        if entry.is_dir():
            if entry.name.lower() in FORBIDDEN_HOST_CONFIG_DIRS and not any(entry.iterdir()):
                findings.append(
                    {
                        "path": rel.as_posix(),
                        "category": "repo_local_host_config",
                        "rule": "forbidden_host_config_dir",
                        "cve": "CVE-2025-59536/CVE-2025-61260",
                    }
                )
            continue
        checked_files += 1
        hit = _classify_path(rel_parts, extra_set)
        if hit is not None:
            findings.append(hit)

    ok = len(findings) == 0
    report = {
        "ok": ok,
        "status": "passed" if ok else "failed",
        "root": str(base),
        "checked_files": checked_files,
        "findings": findings,
        "baseline": "A2ABreak v2.0 (A2AB-15)",
    }
    if strict and not ok:
        offending = ", ".join(item["path"] for item in findings[:10])
        raise AccessDenied(f"Distribution audit failed; forbidden files detected: {offending}")
    return report


def assert_clean_distribution_tree(
    root: str | Path,
    *,
    extra_forbidden: tuple[str, ...] | list[str] = (),
) -> dict:
    """Strict wrapper around `audit_distribution_tree` raising `AccessDenied` on any violation."""
    return audit_distribution_tree(root, extra_forbidden=extra_forbidden, strict=True)
