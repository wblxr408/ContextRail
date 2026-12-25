"""Structure-aware, byte-accurate evidence chunking for deterministic retrieval.

Chunks are references into immutable artifact revisions; this module never
copies, rewrites, or summarizes source evidence.  Hosts can therefore compile
selected chunks with the existing ``Selection`` and recover the exact original
bytes through ``context.get``.

Implements cAST-inspired (arXiv:2506.15655) split-and-merge structural chunking
bounded by a non-whitespace character budget, with deterministic stable chunk
IDs ``(path, symbol, revision)`` formatted as ``f"{path}::{symbol}@{revision}"``.
"""

from __future__ import annotations

from dataclasses import dataclass
import ast
import re

from .errors import InvalidRequest
from .models import Ref, Selection, integer


CHUNKER_VERSION = "structural-v3"
DEFAULT_MAX_NON_WS_CHARS = 2000

_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_FENCE = re.compile(r"^\s*(```+|~~~+)")
_BRACE_EXTENSIONS = (
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".go", ".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".kt",
)
_BRACE_MEDIA_TYPES = frozenset({
    "text/javascript", "application/javascript",
    "text/typescript", "application/typescript",
    "text/x-go", "text/x-rust", "text/x-java", "text/x-c", "text/x-c++",
})
_BRACE_IMPORT = re.compile(r"^\s*(?:import\b|using\b|use\b|#include\b)")
_BRACE_SYMBOL_PATTERNS = (
    re.compile(r"\b(?:class|interface|struct|enum|trait|record)\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
    re.compile(r"\bimpl(?:<[^>]*>)?\s+(?:[A-Za-z0-9_:]+\s+for\s+)?([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"\b(?:function|func|fn)\s*(?:\([^)]*\)\s*)?([A-Za-z_$][A-Za-z0-9_$]*)"),
    re.compile(r"\b(?:export\s+)?(?:default\s+)?(?:const|let|var|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*="),
    re.compile(r"^\s*(?:public|private|protected|static|async|override|export|\s)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*(?::[^{;]+)?\{"),
)


def stable_chunk_id(path: str, symbol: str, revision: int) -> str:
    """Build a deterministic stable chunk ID for ``(path, symbol, revision)``."""
    integer(revision, 1)
    if not isinstance(path, str) or not path or not isinstance(symbol, str) or not symbol:
        raise InvalidRequest("Stable chunk ID requires nonempty path and symbol.")
    return f"{path}::{symbol}@{revision}"


def non_whitespace_len(text: str) -> int:
    """Count non-whitespace characters (cAST budget metric)."""
    return len("".join(text.split()))


def _slice_non_ws(lines: list[str], start_idx: int, end_idx: int) -> int:
    return sum(non_whitespace_len(lines[i]) for i in range(start_idx, end_idx))


@dataclass(frozen=True)
class EvidenceChunk:
    """A structured, source-verifiable section of one artifact revision."""

    ref: Ref
    source_sha256: str
    kind: str
    path: str
    dependencies: tuple[Ref, ...] = ()
    chunker_version: str = CHUNKER_VERSION
    chunk_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.ref, Ref) or not isinstance(self.dependencies, tuple) or any(
                not isinstance(ref, Ref) for ref in self.dependencies):
            raise InvalidRequest("Chunk references must be evidence references.")
        if not isinstance(self.source_sha256, str) or len(self.source_sha256) != 64:
            raise InvalidRequest("Chunk source hash must be a SHA-256 digest.")
        try:
            int(self.source_sha256, 16)
        except ValueError:
            raise InvalidRequest("Chunk source hash must be a SHA-256 digest.") from None
        if not self.kind or not self.path or not self.chunker_version:
            raise InvalidRequest("Chunk metadata must be nonempty.")
        if not self.chunk_id:
            object.__setattr__(self, "chunk_id", stable_chunk_id(self.ref.name, self.path, self.ref.revision))


class StructuralChunker:
    """Produce semantic spans without cutting through UTF-8 characters.

    Python files split into imports and AST classes/functions (recursively
    splitting oversized AST nodes and merging small siblings within
    ``max_non_ws_chars``); JS/TS/Go/Rust/Java/C-like files split on lexer-aware
    brace blocks; Markdown splits at fence-aware headings; other text splits at
    blank-line event/paragraph boundaries.
    """

    def __init__(self, *, max_non_ws_chars: int = DEFAULT_MAX_NON_WS_CHARS, merge_small_siblings: bool = False):
        integer(max_non_ws_chars, 1)
        if type(merge_small_siblings) is not bool:
            raise InvalidRequest("merge_small_siblings must be a boolean.")
        self.max_non_ws_chars = max_non_ws_chars
        self.merge_small_siblings = merge_small_siblings

    def chunk(self, ref: Ref, content: bytes, *, source_sha256: str, media_type: str = "text/plain") -> tuple[EvidenceChunk, ...]:
        if not isinstance(ref, Ref) or not isinstance(content, bytes):
            raise InvalidRequest("Chunking requires a reference and byte content.")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            return ()
        if not text:
            return ()
        lines = text.splitlines(keepends=True)
        # Include the end sentinel. All offsets are absolute even for a recovery window.
        offsets = [ref.start]
        for line in lines:
            offsets.append(offsets[-1] + (len(line) if line.isascii() else len(line.encode("utf-8"))))
        lower_name = ref.name.casefold()
        base_media = media_type.split(";", 1)[0].strip().casefold()
        if lower_name.endswith(".py") or base_media in {"text/x-python", "application/x-python"}:
            chunks = self._python(ref, text, lines, offsets, source_sha256)
            if chunks:
                return chunks
        if lower_name.endswith(_BRACE_EXTENSIONS) or base_media in _BRACE_MEDIA_TYPES:
            chunks = self._brace_code(ref, lines, offsets, source_sha256)
            if chunks:
                return chunks
        if lower_name.endswith((".md", ".markdown", ".mdx")) or base_media in {"text/markdown", "text/x-markdown"}:
            chunks = self._markdown(ref, lines, offsets, source_sha256)
            if chunks:
                return chunks
        return self._paragraphs(ref, lines, offsets, source_sha256, "log_event" if "log" in lower_name else "paragraph")

    @staticmethod
    def merge(chunks: tuple[EvidenceChunk, ...]) -> tuple[EvidenceChunk, ...]:
        """Coalesce overlapping or adjacent selections from the same revision."""
        if any(not isinstance(chunk, EvidenceChunk) for chunk in chunks):
            raise InvalidRequest("Expected evidence chunks.")
        ordered = sorted(chunks, key=lambda item: (item.ref.name, item.ref.revision, item.ref.start,
                                                    item.ref.end if item.ref.end is not None else 2**63 - 1))
        merged: list[EvidenceChunk] = []
        for chunk in ordered:
            if not merged:
                merged.append(chunk)
                continue
            prior = merged[-1]
            prior_end = prior.ref.end if prior.ref.end is not None else 2**63 - 1
            end = chunk.ref.end if chunk.ref.end is not None else 2**63 - 1
            if (prior.ref.name, prior.ref.revision, prior.source_sha256) == (chunk.ref.name, chunk.ref.revision, chunk.source_sha256) and chunk.ref.start <= prior_end:
                merged[-1] = EvidenceChunk(Ref(prior.ref.name, prior.ref.revision, prior.ref.start,
                                                None if prior_end == 2**63 - 1 or end == 2**63 - 1 else max(prior_end, end)),
                                           prior.source_sha256, "merged", prior.path,
                                           tuple(dict.fromkeys(prior.dependencies + chunk.dependencies)))
            else:
                merged.append(chunk)
        return tuple(merged)

    @staticmethod
    def _node_line_bounds(node: ast.AST) -> tuple[int, int]:
        decorators = getattr(node, "decorator_list", ())
        first = min([node.lineno, *(item.lineno for item in decorators)])
        return first - 1, node.end_lineno  # 0-based inclusive start, exclusive end

    def _split_ast_children(
        self,
        parent_name: str,
        parent_kind: str,
        parent_start: int,
        children: list[ast.AST],
        lines: list[str],
        offsets: list[int],
        ref: Ref,
        sha: str,
        deps: tuple[Ref, ...],
    ) -> list[EvidenceChunk]:
        """cAST recursive split + greedy sibling merge over AST child statements."""
        pieces = self._collect_split_spans(parent_name, parent_kind, parent_start, children, lines)
        merged_spans = self._greedy_merge_line_spans(pieces, lines, parent_name)
        result: list[EvidenceChunk] = []
        for s_line, e_line, label, kind in merged_spans:
            span_ref = Ref(ref.name, ref.revision, offsets[s_line], offsets[e_line])
            result.append(EvidenceChunk(span_ref, sha, kind, label, deps, CHUNKER_VERSION,
                                        stable_chunk_id(ref.name, label, ref.revision)))
        return result

    def _collect_split_spans(
        self,
        parent_name: str,
        parent_kind: str,
        parent_start: int,
        children: list[ast.AST],
        lines: list[str],
    ) -> list[tuple[int, int, str, str]]:
        definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        pieces: list[tuple[int, int, str, str]] = []
        if children:
            first_child_start, _ = self._node_line_bounds(children[0])
            if first_child_start > parent_start:
                pieces.append((parent_start, first_child_start, f"{parent_name}.<header>", f"{parent_kind}_header"))
        for idx, child in enumerate(children):
            c_start, c_end = self._node_line_bounds(child)
            c_name = f"{parent_name}.{child.name}" if isinstance(child, definitions) else f"{parent_name}.stmt{idx + 1}"
            c_kind = (
                "class" if isinstance(child, ast.ClassDef)
                else "method" if parent_kind == "class" and isinstance(child, definitions)
                else "function" if isinstance(child, definitions)
                else "statement"
            )
            c_size = _slice_non_ws(lines, c_start, c_end)
            child_body = getattr(child, "body", None)
            if c_size > self.max_non_ws_chars and isinstance(child_body, list) and len(child_body) > 1:
                pieces.extend(self._collect_split_spans(c_name, c_kind, c_start, child_body, lines))
            else:
                pieces.append((c_start, c_end, c_name, c_kind))
        return pieces

    def _greedy_merge_line_spans(
        self,
        pieces: list[tuple[int, int, str, str]],
        lines: list[str],
        parent_name: str,
    ) -> list[tuple[int, int, str, str]]:
        """Greedily pack consecutive sibling line spans up to ``max_non_ws_chars``."""
        if not pieces:
            return []
        groups: list[list[tuple[int, int, str, str]]] = [[pieces[0]]]
        for piece in pieces[1:]:
            cur = groups[-1]
            # Contiguous span from first line of group to end line of candidate piece
            combined_size = _slice_non_ws(lines, cur[0][0], piece[1])
            if combined_size <= self.max_non_ws_chars:
                cur.append(piece)
            else:
                groups.append([piece])
        merged: list[tuple[int, int, str, str]] = []
        used_labels: dict[str, int] = {}
        for group in groups:
            s_line = group[0][0]
            e_line = group[-1][1]
            non_header = [item for item in group if not item[2].endswith(".<header>")]
            if len(group) == 1:
                base_label = group[0][2]
                kind = group[0][3]
            elif len(non_header) == 1:
                base_label = non_header[0][2]
                kind = non_header[0][3]
            elif non_header:
                first_leaf = non_header[0][2].split(".")[-1]
                last_leaf = non_header[-1][2].split(".")[-1]
                base_label = f"{parent_name}.{first_leaf}..{last_leaf}"
                kind = non_header[0][3]
            else:
                base_label = group[0][2]
                kind = group[0][3]
            count = used_labels.get(base_label, 0) + 1
            used_labels[base_label] = count
            label = base_label if count == 1 else f"{base_label}#{count}"
            merged.append((s_line, e_line, label, kind))
        return merged

    def _merge_top_level_chunks(
        self,
        items: list[tuple[int, int, EvidenceChunk]],
        lines: list[str],
        offsets: list[int],
        ref: Ref,
        sha: str,
    ) -> tuple[EvidenceChunk, ...]:
        """Optional cAST sibling merge across small adjacent top-level chunks."""
        if not self.merge_small_siblings or len(items) <= 1:
            return tuple(chunk for _, _, chunk in items)
        groups: list[list[tuple[int, int, EvidenceChunk]]] = [[items[0]]]
        for item in items[1:]:
            cur = groups[-1]
            prev_kind = cur[-1][2].kind
            next_kind = item[2].kind
            # Keep imports grouped with imports and definitions/statements grouped with compatible siblings
            compatible = (prev_kind == "imports") == (next_kind == "imports")
            combined_size = _slice_non_ws(lines, cur[0][0], item[1])
            if compatible and combined_size <= self.max_non_ws_chars:
                cur.append(item)
            else:
                groups.append([item])
        result: list[EvidenceChunk] = []
        used: dict[str, int] = {}
        for group in groups:
            if len(group) == 1:
                result.append(group[0][2])
                continue
            s_line = group[0][0]
            e_line = group[-1][1]
            first_c = group[0][2]
            last_c = group[-1][2]
            span_ref = Ref(ref.name, ref.revision, offsets[s_line], offsets[e_line])
            group_refs = {c.ref for _, _, c in group}
            deps = tuple(dict.fromkeys(
                dep for _, _, c in group for dep in c.dependencies if dep not in group_refs
            ))
            if first_c.kind == "imports":
                base_path = "<module.imports>"
                kind = "imports"
            else:
                base_path = f"{first_c.path}..{last_c.path}"
                kind = first_c.kind
            count = used.get(base_path, 0) + 1
            used[base_path] = count
            path = base_path if count == 1 else f"{base_path}#{count}"
            result.append(EvidenceChunk(span_ref, sha, kind, path, deps, CHUNKER_VERSION,
                                        stable_chunk_id(ref.name, path, ref.revision)))
        return tuple(result)

    def _python(self, ref: Ref, text: str, lines: list[str], offsets: list[int], sha: str) -> tuple[EvidenceChunk, ...]:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return ()
        definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        spans, bounds, bindings, imports = [], [], {}, set()
        for index, node in enumerate(tree.body):
            s_line, e_line = self._node_line_bounds(node)
            bounds.append((s_line, e_line))
            spans.append(Ref(ref.name, ref.revision, offsets[s_line], offsets[e_line]))
            if isinstance(node, definitions):
                names = {node.name}
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                imports.add(index)
                names = {alias.asname or alias.name.split('.')[0] for alias in node.names}
            else:
                names = {item.id for item in ast.walk(node) if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}
                names.update(item.name for item in ast.walk(node) if isinstance(item, definitions))
            for name in names:
                bindings.setdefault(name, set()).add(index)
        dependencies = []
        for index, node in enumerate(tree.body):
            needed = set(imports) if isinstance(node, definitions) else set()
            for item in ast.walk(node):
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load):
                    needed.update(bindings.get(item.id, ()))
            needed.discard(index)
            dependencies.append(needed)

        emitted: list[tuple[int, int, EvidenceChunk]] = []
        import_seen = 0
        used_paths: dict[str, int] = {}
        for index, node in enumerate(tree.body):
            seen, pending = {index}, list(dependencies[index])
            while pending:
                dep = pending.pop()
                if dep not in seen:
                    seen.add(dep)
                    pending.extend(dependencies[dep] - seen)
            deps = tuple(spans[dep] for dep in sorted(seen - {index}))
            kind = ('class' if isinstance(node, ast.ClassDef) else 'function' if isinstance(node, definitions)
                    else 'imports' if index in imports else 'module_statement')
            s_line, e_line = bounds[index]
            if isinstance(node, definitions):
                base_path = node.name
            elif kind == 'imports':
                import_seen += 1
                base_path = '<module.imports>' if import_seen == 1 else f'<module.imports:{import_seen}>'
            else:
                base_path = f'<module.{kind}:{index + 1}>'

            node_non_ws = _slice_non_ws(lines, s_line, e_line)
            if isinstance(node, definitions) and node_non_ws > self.max_non_ws_chars and len(node.body) > 1:
                sub_chunks = self._split_ast_children(
                    base_path, kind, s_line, node.body, lines, offsets, ref, sha, deps
                )
                for sub in sub_chunks:
                    # Find matching line indices from offsets
                    emitted.append((s_line, e_line, sub))
                continue

            count = used_paths.get(base_path, 0) + 1
            used_paths[base_path] = count
            cid = stable_chunk_id(ref.name, base_path if count == 1 else f"{base_path}#{count}", ref.revision)
            chunk = EvidenceChunk(spans[index], sha, kind, base_path, deps, CHUNKER_VERSION, cid)
            emitted.append((s_line, e_line, chunk))

        # Only run top-level merge on non-split consecutive top-level siblings
        if self.merge_small_siblings:
            top_items: list[tuple[int, int, EvidenceChunk]] = []
            offset_to_line = {off: idx for idx, off in enumerate(offsets)}
            for _, _, chunk in emitted:
                sl = offset_to_line.get(chunk.ref.start)
                el = offset_to_line.get(chunk.ref.end)
                if sl is not None and el is not None:
                    top_items.append((sl, el, chunk))
            if len(top_items) == len(emitted):
                return self._merge_top_level_chunks(top_items, lines, offsets, ref, sha)
        return tuple(chunk for _, _, chunk in emitted)

    @staticmethod
    def _scan_brace_depths(lines: list[str]) -> list[tuple[int, int, bool]]:
        """Return ``(depth_before, depth_after, saw_brace)`` per line, ignoring strings & comments."""
        depth = 0
        in_block_comment = False
        in_template = False
        result: list[tuple[int, int, bool]] = []
        for line in lines:
            start_depth = depth
            saw_brace = False
            i = 0
            n = len(line)
            in_single = False
            in_double = False
            while i < n:
                ch = line[i]
                nxt = line[i + 1] if i + 1 < n else ""
                if in_block_comment:
                    if ch == "*" and nxt == "/":
                        in_block_comment = False
                        i += 2
                        continue
                    i += 1
                    continue
                if in_single:
                    if ch == "\\":
                        i += 2
                        continue
                    if ch == "'":
                        in_single = False
                    i += 1
                    continue
                if in_double:
                    if ch == "\\":
                        i += 2
                        continue
                    if ch == '"':
                        in_double = False
                    i += 1
                    continue
                if in_template:
                    if ch == "\\":
                        i += 2
                        continue
                    if ch == "`":
                        in_template = False
                    i += 1
                    continue
                if ch == "/" and nxt == "/":
                    break
                if ch == "/" and nxt == "*":
                    in_block_comment = True
                    i += 2
                    continue
                if ch == "'":
                    in_single = True
                    i += 1
                    continue
                if ch == '"':
                    in_double = True
                    i += 1
                    continue
                if ch == "`":
                    in_template = True
                    i += 1
                    continue
                if ch == "{":
                    depth += 1
                    saw_brace = True
                elif ch == "}":
                    depth = max(0, depth - 1)
                    saw_brace = True
                i += 1
            result.append((start_depth, depth, saw_brace))
        return result

    @staticmethod
    def _brace_symbol(block_lines: list[str], fallback: str) -> tuple[str, str]:
        header = "\n".join(line.strip() for line in block_lines[:4] if line.strip() and not line.strip().startswith(("//", "/*", "*")))
        for idx, pattern in enumerate(_BRACE_SYMBOL_PATTERNS):
            match = pattern.search(header)
            if match:
                name = match.group(1)
                kind = "class" if idx in (0, 1) else "function" if idx in (2, 4) else "declaration"
                return name, kind
        return fallback, "block"

    def _brace_code(self, ref: Ref, lines: list[str], offsets: list[int], sha: str) -> tuple[EvidenceChunk, ...]:
        depths = self._scan_brace_depths(lines)
        raw_blocks: list[tuple[int, int, bool]] = []  # (start_line, end_line_excl, is_import)
        n = len(lines)
        i = 0
        while i < n:
            if not lines[i].strip():
                i += 1
                continue
            start = i
            if _BRACE_IMPORT.match(lines[i]) and depths[i][1] == 0:
                while i + 1 < n and _BRACE_IMPORT.match(lines[i + 1]) and depths[i + 1][1] == 0:
                    i += 1
                raw_blocks.append((start, i + 1, True))
                i += 1
                continue
            saw_brace = depths[i][2]
            end_depth = depths[i][1]
            # Capture decorators / leading signature lines before opening '{'
            while not saw_brace and i + 1 < n and lines[i + 1].strip() and not _BRACE_IMPORT.match(lines[i + 1]):
                if lines[i].rstrip().endswith(";"):
                    break
                i += 1
                saw_brace = saw_brace or depths[i][2]
                end_depth = depths[i][1]
                if saw_brace:
                    break
            while end_depth > 0 and i + 1 < n:
                i += 1
                end_depth = depths[i][1]
            raw_blocks.append((start, i + 1, False))
            i += 1

        if not raw_blocks:
            return ()

        import_refs = tuple(
            Ref(ref.name, ref.revision, offsets[s], offsets[e])
            for s, e, is_imp in raw_blocks if is_imp
        )
        emitted: list[tuple[int, int, EvidenceChunk]] = []
        used: dict[str, int] = {}
        imp_idx = 0
        blk_idx = 0
        for s_line, e_line, is_imp in raw_blocks:
            if is_imp:
                imp_idx += 1
                base_path = "<module.imports>" if imp_idx == 1 else f"<module.imports:{imp_idx}>"
                kind = "imports"
                deps: tuple[Ref, ...] = ()
            else:
                blk_idx += 1
                base_path, kind = self._brace_symbol(lines[s_line:e_line], f"<block:{blk_idx}>")
                deps = import_refs

            block_size = _slice_non_ws(lines, s_line, e_line)
            if not is_imp and block_size > self.max_non_ws_chars and (e_line - s_line) > 3:
                # Split oversized brace block at inner depth-1 returns or blank lines
                sub_starts = [s_line]
                for ln in range(s_line + 1, e_line - 1):
                    d_before, d_after, saw = depths[ln]
                    if (saw and d_after == 1 and d_before >= 1) or (not lines[ln].strip() and d_after <= 1):
                        if ln + 1 < e_line and _slice_non_ws(lines, sub_starts[-1], ln + 1) >= max(40, self.max_non_ws_chars // 3):
                            sub_starts.append(ln + 1)
                if len(sub_starts) > 1:
                    sub_starts.append(e_line)
                    for part_idx, (ps, pe) in enumerate(zip(sub_starts, sub_starts[1:]), 1):
                        if ps >= pe:
                            continue
                        part_path = base_path if part_idx == 1 else f"{base_path}#part{part_idx}"
                        part_ref = Ref(ref.name, ref.revision, offsets[ps], offsets[pe])
                        emitted.append((ps, pe, EvidenceChunk(
                            part_ref, sha, kind, part_path, deps, CHUNKER_VERSION,
                            stable_chunk_id(ref.name, part_path, ref.revision),
                        )))
                    continue

            count = used.get(base_path, 0) + 1
            used[base_path] = count
            cid = stable_chunk_id(ref.name, base_path if count == 1 else f"{base_path}#{count}", ref.revision)
            span_ref = Ref(ref.name, ref.revision, offsets[s_line], offsets[e_line])
            emitted.append((s_line, e_line, EvidenceChunk(span_ref, sha, kind, base_path, deps, CHUNKER_VERSION, cid)))

        return self._merge_top_level_chunks(emitted, lines, offsets, ref, sha)

    def _markdown(self, ref: Ref, lines: list[str], offsets: list[int], sha: str) -> tuple[EvidenceChunk, ...]:
        headings: list[tuple[int, str]] = []
        in_fence = False
        fence_char = ""
        for i, line in enumerate(lines):
            fence_match = _FENCE.match(line)
            if fence_match:
                marker = fence_match.group(1)[0]
                if not in_fence:
                    in_fence = True
                    fence_char = marker
                elif marker == fence_char:
                    in_fence = False
                    fence_char = ""
                continue
            if not in_fence:
                match = _HEADING.match(line)
                if match:
                    headings.append((i, match[1]))
        if not headings:
            return ()

        emitted: list[tuple[int, int, EvidenceChunk]] = []
        used: dict[str, int] = {}
        first = headings[0][0]
        if any(lines[i].strip() for i in range(first)):
            emitted.append((0, first, EvidenceChunk(
                Ref(ref.name, ref.revision, ref.start, offsets[first]),
                sha, "markdown_preamble", "<document.preamble>", (), CHUNKER_VERSION,
                stable_chunk_id(ref.name, "<document.preamble>", ref.revision),
            )))
        for index, (start, title) in enumerate(headings):
            end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
            sec_size = _slice_non_ws(lines, start, end)
            if sec_size > self.max_non_ws_chars and (end - start) > 2:
                # Split large markdown section on paragraph boundaries outside code fences
                parts = self._split_markdown_section(lines, start, end)
                if len(parts) > 1:
                    for part_idx, (ps, pe) in enumerate(parts, 1):
                        part_title = title if part_idx == 1 else f"{title}#part{part_idx}"
                        count = used.get(part_title, 0) + 1
                        used[part_title] = count
                        cid = stable_chunk_id(ref.name, part_title if count == 1 else f"{part_title}#{count}", ref.revision)
                        emitted.append((ps, pe, EvidenceChunk(
                            Ref(ref.name, ref.revision, offsets[ps], offsets[pe]),
                            sha, "markdown_section", title if part_idx == 1 else part_title, (), CHUNKER_VERSION, cid,
                        )))
                    continue
            count = used.get(title, 0) + 1
            used[title] = count
            cid = stable_chunk_id(ref.name, title if count == 1 else f"{title}#{count}", ref.revision)
            emitted.append((start, end, EvidenceChunk(
                Ref(ref.name, ref.revision, offsets[start], offsets[end]),
                sha, "markdown_section", title, (), CHUNKER_VERSION, cid,
            )))
        return self._merge_top_level_chunks(emitted, lines, offsets, ref, sha)

    def _split_markdown_section(self, lines: list[str], start: int, end: int) -> list[tuple[int, int]]:
        """Split a large Markdown section on blank lines outside fenced code blocks."""
        units: list[tuple[int, int]] = []
        in_fence = False
        fence_char = ""
        cur_start = start
        for i in range(start, end):
            fm = _FENCE.match(lines[i])
            if fm:
                marker = fm.group(1)[0]
                if not in_fence:
                    in_fence = True
                    fence_char = marker
                elif marker == fence_char:
                    in_fence = False
                    fence_char = ""
                continue
            if not in_fence and not lines[i].strip() and i > cur_start:
                units.append((cur_start, i + 1))
                cur_start = i + 1
        if cur_start < end:
            units.append((cur_start, end))
        if len(units) <= 1:
            return [(start, end)]
        # Greedily merge paragraph units within max_non_ws_chars
        packed: list[tuple[int, int]] = []
        g_start, g_end = units[0]
        for u_start, u_end in units[1:]:
            if _slice_non_ws(lines, g_start, u_end) <= self.max_non_ws_chars:
                g_end = u_end
            else:
                packed.append((g_start, g_end))
                g_start, g_end = u_start, u_end
        packed.append((g_start, g_end))
        return packed

    def _paragraphs(self, ref: Ref, lines: list[str], offsets: list[int], sha: str, kind: str) -> tuple[EvidenceChunk, ...]:
        chunks: list[EvidenceChunk] = []
        start = None
        for i in range(len(lines) + 1):
            if i < len(lines) and lines[i].strip():
                if start is None:
                    start = offsets[i]
            elif start is not None:
                path = f"{kind}:{len(chunks) + 1}"
                chunks.append(EvidenceChunk(
                    Ref(ref.name, ref.revision, start, offsets[i]), sha, kind, path, (), CHUNKER_VERSION,
                    stable_chunk_id(ref.name, path, ref.revision),
                ))
                start = None
        return tuple(chunks)


def selections_for_chunks(chunks: tuple[EvidenceChunk, ...], *, required: bool = False, priority: int = 0) -> tuple[Selection, ...]:
    """Convert chunks to compiler-ready selections, including direct imports."""
    integer(priority)
    refs = []
    for chunk in chunks:
        refs.extend((chunk.ref, *chunk.dependencies))
    unique = tuple(dict.fromkeys(refs))
    return tuple(Selection(ref, required=required, priority=priority) for ref in unique)


def uncovered_spans(ref: Ref, size: int, chunks: tuple[EvidenceChunk, ...]) -> tuple[tuple[str, int, int, int], ...]:
    """Report byte ranges of ``ref`` that no chunk covers.

    Semantic ranking can only recall candidates that exist; a leading module
    docstring, a decorator, or heading preamble that the structural chunker did
    not emit would otherwise be invisible.  Recording the gap as
    ``(name, revision, start, end)`` lets the index expose a raw fallback entry
    instead of silently dropping the range.  Only same-revision chunks of this
    artifact are considered.
    """
    end_bound = ref.start + size
    intervals = sorted((chunk.ref.start, chunk.ref.end if chunk.ref.end is not None else end_bound)
                       for chunk in chunks
                       if chunk.ref.name == ref.name and chunk.ref.revision == ref.revision)
    gaps: list[tuple[str, int, int, int]] = []
    cursor = ref.start
    for start, end in intervals:
        if start > cursor:
            gaps.append((ref.name, ref.revision, cursor, start))
        cursor = max(cursor, end)
    if cursor < end_bound:
        gaps.append((ref.name, ref.revision, cursor, end_bound))
    return tuple(gaps)
