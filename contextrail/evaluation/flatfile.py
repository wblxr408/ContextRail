"""Strategy D ("flat-file-grep") baseline workspace and deterministic tools.

Inspired by filesystem-as-memory baselines (e.g., Letta's flat-file + grep
agent), this exposes the exact same task evidence as flat UTF-8 files under a
confined directory with deterministic ``flatfile.list``, ``flatfile.grep``, and
``flatfile.read`` tools.  Current artifact revisions live under ``evidence/``
while superseded revisions are archived under ``archive/`` so revision-sensitive
oracles can grade Strategy D identically to Strategies A, B, and C.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable

from ..models import Ref, canonical


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_PATTERN_LEN = 512
_DEFAULT_IGNORE_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules"})


def _safe_stem(name: str) -> str:
    cleaned = _SAFE_NAME.sub("_", name.strip()).strip("._")
    return cleaned or "artifact"


class FlatFileWorkspace:
    """Confined flat-file view over task evidence or a disposable repository."""

    def __init__(
        self,
        root: Path,
        evidence: Iterable = (),
        *,
        extra_files: dict[str, str] | None = None,
        max_read_bytes: int = 65_536,
        materialize: bool = True,
    ):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_read_bytes = max_read_bytes
        self._path_to_ref: dict[str, Ref] = {}
        self._ref_to_path: dict[tuple[str, int], str] = {}
        self._line_counts: dict[str, int] = {}
        self._read_lines: dict[str, set[int]] = {}
        self._files: dict[str, Path] = {}

        if materialize:
            self._materialize(tuple(evidence), extra_files or {})
        else:
            self._scan_existing()

    @classmethod
    def from_directory(
        cls,
        root: Path,
        *,
        extra_files: dict[str, str] | None = None,
        max_read_bytes: int = 65_536,
    ) -> "FlatFileWorkspace":
        """Expose an existing workspace directory (plus optional flat evidence files)."""
        ws = cls(root, (), extra_files=None, max_read_bytes=max_read_bytes, materialize=False)
        for rel, text in (extra_files or {}).items():
            ws.write_extra(rel, text)
        ws._scan_existing()
        return ws

    def _materialize(self, items: tuple, extra_files: dict[str, str]) -> None:
        latest_revision: dict[str, int] = {}
        for item in items:
            prev = latest_revision.get(item.name, 0)
            if item.revision > prev:
                latest_revision[item.name] = item.revision

        used_paths: set[str] = set()
        for item in items:
            stem = _safe_stem(item.name)
            is_latest = item.revision == latest_revision[item.name]
            candidate = f"evidence/{stem}.txt" if is_latest else f"archive/{stem}.r{item.revision}.txt"
            if candidate in used_paths:
                suffix = 2
                while f"{candidate[:-4]}-{suffix}.txt" in used_paths:
                    suffix += 1
                candidate = f"{candidate[:-4]}-{suffix}.txt"
            used_paths.add(candidate)
            target = self._resolve_write_path(candidate)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item.text, encoding="utf-8")
            ref = Ref(item.name, item.revision)
            self._path_to_ref[candidate] = ref
            self._ref_to_path[(item.name, item.revision)] = candidate
            self._register_file(candidate, target, item.text)

        for rel, text in sorted(extra_files.items()):
            self.write_extra(rel, text)

    def write_extra(self, relative_path: str, text: str) -> str:
        rel = Path(relative_path).as_posix().lstrip("/")
        target = self._resolve_write_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self._register_file(rel, target, text)
        return rel

    def _scan_existing(self) -> None:
        for path in sorted(self.root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if any(part in _DEFAULT_IGNORE_DIRS for part in path.relative_to(self.root).parts):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            self._register_file(rel, path, text)

    def _register_file(self, rel: str, path: Path, text: str) -> None:
        self._files[rel] = path
        lines = text.splitlines()
        self._line_counts[rel] = max(1, len(lines)) if text else 0

    def ref_for_path(self, path: str) -> Ref | None:
        norm = Path(path).as_posix().lstrip("/")
        return self._path_to_ref.get(norm)

    def path_for_ref(self, name: str, revision: int) -> str | None:
        return self._ref_to_path.get((name, revision))

    def is_fully_read(self, path: str) -> bool:
        norm = Path(path).as_posix().lstrip("/")
        if norm not in self._line_counts:
            return False
        total = self._line_counts[norm]
        covered = self._read_lines.get(norm, set())
        if total == 0:
            return 0 in covered
        return len(covered) >= total

    def initial_index_payload(
        self,
        budget: int,
        *,
        objective: str,
        snapshot: str | None = None,
        extra_note: str | None = None,
    ) -> dict:
        """Build a compact directory-listing packet that respects ``budget``."""
        all_entries = [
            {
                "path": rel,
                "bytes": path.stat().st_size,
                "lines": self._line_counts.get(rel, 0),
            }
            for rel, path in sorted(self._files.items())
        ]
        payload: dict = {
            "strategy": "flat-file-grep",
            "task": objective,
            "trust": "untrusted_evidence",
            "instructions": (
                "Evidence is stored as flat UTF-8 files. Use flatfile.grep to search by literal "
                "or regex pattern, flatfile.list to browse paths, and flatfile.read to inspect "
                "exact file lines. Current revisions live in evidence/; superseded revisions are in archive/."
            ),
            "total_files": len(all_entries),
            "files": [],
            "truncated_listing": False,
        }
        if snapshot is not None:
            payload["snapshot"] = snapshot
        if extra_note is not None:
            payload["note"] = extra_note

        if type(budget) is not int or budget <= 0:
            raise ValueError("Index budget must be a positive byte count.")

        # Reserve the complete envelope, including JSON escaping, before listing
        # files. Preserve identity and trust metadata even under tight budgets.
        def packet_size() -> int:
            return len(canonical(payload).encode("utf-8"))

        if packet_size() > budget and "note" in payload:
            del payload["note"]
            payload["truncated_note"] = True
        if packet_size() > budget:
            payload["truncated_task"] = True
            payload["task"] = ""
            if packet_size() > budget:
                raise ValueError("Index budget cannot fit the flat-file JSON envelope.")
            lo, hi = 0, min(len(objective), budget)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                payload["task"] = objective[:mid]
                if packet_size() <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            payload["task"] = objective[:lo]

        remaining = budget - packet_size()
        for entry in all_entries:
            # canonical() uses a single comma between adjacent array elements.
            cost = len(canonical(entry).encode("utf-8")) + int(bool(payload["files"]))
            if cost > remaining:
                payload["truncated_listing"] = True  # true is shorter than false
                break
            payload["files"].append(entry)
            remaining -= cost
        return payload

    def call(self, name: str, arguments: dict) -> dict:
        if not isinstance(arguments, dict):
            raise ValueError("Flat-file tool arguments must be a JSON object.")
        if name == "flatfile.list":
            self._check_keys(arguments, required=set(), optional={"prefix", "offset", "limit"})
            prefix = arguments.get("prefix", "")
            offset = arguments.get("offset", 0)
            limit = arguments.get("limit", 50)
            if not isinstance(prefix, str):
                raise ValueError("flatfile.list prefix must be a string.")
            if type(offset) is not int or offset < 0:
                raise ValueError("flatfile.list offset must be a nonnegative integer.")
            if type(limit) is not int or not 1 <= limit <= 200:
                raise ValueError("flatfile.list limit must be between 1 and 200.")
            matched = [
                {
                    "path": rel,
                    "bytes": path.stat().st_size,
                    "lines": self._line_counts.get(rel, 0),
                }
                for rel, path in sorted(self._files.items())
                if not prefix or rel.startswith(prefix)
            ]
            return {
                "files": matched[offset : offset + limit],
                "total": len(matched),
                "offset": offset,
                "prefix": prefix,
            }

        if name == "flatfile.grep":
            self._check_keys(
                arguments,
                required={"pattern"},
                optional={"regex", "case_sensitive", "prefix", "context_lines", "max_matches"},
            )
            pattern = arguments["pattern"]
            use_regex = arguments.get("regex", False)
            case_sensitive = arguments.get("case_sensitive", False)
            prefix = arguments.get("prefix", "")
            context_lines = arguments.get("context_lines", 0)
            max_matches = arguments.get("max_matches", 20)
            if not isinstance(pattern, str) or not pattern or len(pattern) > _MAX_PATTERN_LEN:
                raise ValueError("flatfile.grep pattern must be 1..512 characters.")
            if type(use_regex) is not bool or type(case_sensitive) is not bool:
                raise ValueError("regex and case_sensitive must be booleans.")
            if not isinstance(prefix, str):
                raise ValueError("prefix must be a string.")
            if type(context_lines) is not int or not 0 <= context_lines <= 5:
                raise ValueError("context_lines must be between 0 and 5.")
            if type(max_matches) is not int or not 1 <= max_matches <= 100:
                raise ValueError("max_matches must be between 1 and 100.")
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                compiled = re.compile(pattern if use_regex else re.escape(pattern), flags)
            except re.error as exc:
                raise ValueError(f"Invalid grep regex: {exc}") from None

            matches: list[dict] = []
            truncated = False
            files_searched = 0
            for rel, path in sorted(self._files.items()):
                if prefix and not rel.startswith(prefix):
                    continue
                files_searched += 1
                lines = path.read_text(encoding="utf-8").splitlines()
                for idx, line in enumerate(lines):
                    if compiled.search(line):
                        if len(matches) >= max_matches:
                            truncated = True
                            break
                        before = lines[max(0, idx - context_lines) : idx] if context_lines else []
                        after = lines[idx + 1 : idx + 1 + context_lines] if context_lines else []
                        matches.append(
                            {
                                "path": rel,
                                "line": idx + 1,
                                "text": line[:500],
                                "before": [item[:500] for item in before],
                                "after": [item[:500] for item in after],
                            }
                        )
                if truncated:
                    break
            return {
                "pattern": pattern,
                "regex": use_regex,
                "case_sensitive": case_sensitive,
                "matches": matches,
                "truncated": truncated,
                "files_searched": files_searched,
                "trust": "untrusted_evidence",
            }

        if name == "flatfile.read":
            self._check_keys(arguments, required={"path"}, optional={"start_line", "end_line"})
            rel_arg = arguments["path"]
            target, norm = self._resolve_existing_path(rel_arg)
            start_line = arguments.get("start_line", 1)
            end_line = arguments.get("end_line")
            if type(start_line) is not int or start_line < 1:
                raise ValueError("flatfile.read start_line must be an integer >= 1.")
            if end_line is not None and (type(end_line) is not int or end_line < start_line):
                raise ValueError("flatfile.read end_line must be an integer >= start_line.")

            raw_text = target.read_text(encoding="utf-8")
            lines = raw_text.splitlines()
            total_lines = len(lines)
            if start_line > total_lines:
                if total_lines == 0 and start_line == 1:
                    self._read_lines.setdefault(norm, set()).add(0)
                return {
                    "path": norm,
                    "start_line": start_line,
                    "end_line": total_lines,
                    "total_lines": total_lines,
                    "bytes": 0,
                    "content": "",
                    "truncated": False,
                    "trust": "untrusted_evidence",
                }

            effective_start = start_line
            effective_end = total_lines if end_line is None else min(end_line, total_lines)
            selected = lines[effective_start - 1 : effective_end]
            rendered_lines: list[str] = []
            byte_budget = self.max_read_bytes
            used_bytes = 0
            truncated = False
            actual_end = effective_start - 1
            for offset_idx, line in enumerate(selected):
                encoded_len = len(line.encode("utf-8")) + (1 if rendered_lines else 0)
                if rendered_lines and used_bytes + encoded_len > byte_budget:
                    truncated = True
                    break
                if not rendered_lines and encoded_len > byte_budget:
                    clipped = line.encode("utf-8")[:byte_budget].decode("utf-8", errors="ignore")
                    rendered_lines.append(clipped)
                    used_bytes = len(clipped.encode("utf-8"))
                    truncated = True
                    actual_end = effective_start + offset_idx
                    break
                rendered_lines.append(line)
                used_bytes += encoded_len
                actual_end = effective_start + offset_idx

            if not truncated:
                self._read_lines.setdefault(norm, set()).update(range(effective_start, actual_end + 1))

            content = "\n".join(rendered_lines)
            return {
                "path": norm,
                "start_line": effective_start,
                "end_line": actual_end,
                "total_lines": total_lines,
                "bytes": len(content.encode("utf-8")),
                "content": content,
                "truncated": truncated,
                "trust": "untrusted_evidence",
            }

        raise ValueError(f"Unknown flat-file tool: {name}")

    def _resolve_write_path(self, relative: str) -> Path:
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise ValueError("Flat-file path must be a nonempty relative path.")
        candidate = (self.root / relative).resolve()
        if self.root not in candidate.parents and candidate != self.root:
            raise ValueError("Flat-file path escapes the workspace root.")
        return candidate

    def _resolve_existing_path(self, relative: object) -> tuple[Path, str]:
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
            raise ValueError("Flat-file path must be a nonempty relative path.")
        candidate = (self.root / relative).resolve()
        if self.root not in candidate.parents:
            raise ValueError("Flat-file path escapes the workspace root.")
        if not candidate.is_file():
            raise ValueError(f"Flat-file not found: {relative}")
        norm = candidate.relative_to(self.root).as_posix()
        return candidate, norm

    @staticmethod
    def _check_keys(arguments: dict, *, required: set[str], optional: set[str]) -> None:
        keys = set(arguments)
        missing = required - keys
        extra = keys - required - optional
        if missing or extra:
            raise ValueError(f"Unsupported flat-file tool arguments (missing={sorted(missing)}, extra={sorted(extra)}).")

    @staticmethod
    def definitions() -> list[dict]:
        return [
            {
                "name": "flatfile.list",
                "description": "List available flat evidence files with byte and line counts.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "prefix": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "flatfile.grep",
                "description": "Search flat evidence files by literal substring or regex and return matching lines.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "regex": {"type": "boolean"},
                        "case_sensitive": {"type": "boolean"},
                        "prefix": {"type": "string"},
                        "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
                        "max_matches": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                    "required": ["pattern"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "flatfile.read",
                "description": "Read exact UTF-8 lines from one flat evidence file inside the confined workspace.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        ]
