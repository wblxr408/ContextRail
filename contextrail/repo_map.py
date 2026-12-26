"""Aider-inspired PageRank Repository Map (L0 Symbol Skeleton) with exact budget packing.

Extracts symbol definitions and references across indexed Python/code artifacts
(stdlib ``ast`` + regex fallback for JS/TS/Go/Rust/Java/C-like/Markdown),
constructs a directed symbol/file reference graph, ranks files and symbols via
Personalized PageRank seeded from recently touched/requested ``Ref``s, and uses
binary search to pack a compact L0 symbol skeleton strictly within an exact
byte (or custom token) budget.
"""

from __future__ import annotations

import ast
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
import re
from threading import Lock
from typing import Callable, NamedTuple, Sequence

from .chunking import stable_chunk_id
from .errors import InvalidRequest, Unavailable
from .host import evidence_metadata, quarantined_heads
from .models import Ref, Scope, digest, integer, unicode_text
from .taint import IntegrityTaint, TaintLabel, fold, is_eligible_for_normal_retrieval


REPO_MAP_SCHEMA = "contextrail.repo-map.v1"

_PY_BUILTINS = frozenset({
    "self", "cls", "none", "true", "false", "int", "str", "float", "bool",
    "dict", "list", "set", "tuple", "bytes", "bytearray", "object", "any",
    "len", "range", "print", "type", "super", "isinstance", "issubclass",
    "enumerate", "zip", "map", "filter", "sorted", "reversed", "sum", "min",
    "max", "abs", "all", "any", "open", "next", "iter", "id", "hash", "repr",
    "getattr", "setattr", "hasattr", "delattr", "property", "staticmethod",
    "classmethod", "exception", "valueerror", "typeerror", "keyerror",
    "runtimeerror", "oserror", "notimplementederror", "indexerror",
    "attributeerror", "stopiteration", "optional", "union", "callable",
    "sequence", "mapping", "iterable", "iterator", "frozenset", "final",
})

_CODE_EXTS = (
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".go", ".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".kt",
)
_CODE_MEDIA_TYPES = frozenset({
    "text/javascript", "application/javascript",
    "text/typescript", "application/typescript",
    "text/x-go", "text/x-rust", "text/x-java", "text/x-c", "text/x-c++",
})
_CODE_DEF_PATTERNS = (
    ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
    ("interface", re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][A-Za-z0-9_$]*)")),
    ("struct", re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:pub\s+)?(?:function|func|fn)\s*(?:\([^)]*\)\s*)?([A-Za-z_$][A-Za-z0-9_$]*)")),
    ("const", re.compile(r"^\s*(?:export\s+)?(?:const|let|var|type)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=")),
)
_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{1,63}\b")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")


@dataclass(frozen=True)
class SymbolDef:
    """One extracted symbol definition with exact source byte span and compact L0 signature."""

    file_name: str
    revision: int
    symbol: str
    short_name: str
    kind: str
    signature: str
    line: int
    ref: Ref
    chunk_id: str
    parent: str | None = None


@dataclass(frozen=True)
class FileSymbols:
    """Extracted definitions and outbound symbol references for one artifact."""

    ref: Ref
    file_path: str
    definitions: tuple[SymbolDef, ...]
    references: tuple[str, ...]
    imports: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepoMapEntry:
    """One ranked file included in the packed L0 repository map."""

    ref: Ref
    file_path: str
    rank: float
    symbols: tuple[SymbolDef, ...]
    skeleton: str
    taint: TaintLabel | None = None


@dataclass(frozen=True)
class RepoMap:
    """Compact L0 symbol skeleton packed into an exact budget via Personalized PageRank."""

    text: str
    used_bytes: int
    budget_bytes: int
    entries: tuple[RepoMapEntry, ...]
    omitted_files: int
    total_files: int
    personalization_seeds: tuple[str, ...]
    ranks: dict[str, float]
    schema: str = REPO_MAP_SCHEMA
    taint: TaintLabel | None = None
    excluded_quarantined_count: int = 0

    def to_dict(self) -> dict:
        return {
            "schema": self.schema,
            **(evidence_metadata(self.taint) if self.taint else {}),
            "excluded_quarantined_count": self.excluded_quarantined_count,
            "text": self.text,
            "used_bytes": self.used_bytes,
            "budget_bytes": self.budget_bytes,
            "entries": [
                {
                    "ref": asdict(entry.ref),
                    "file_path": entry.file_path,
                    **(evidence_metadata(entry.taint) if entry.taint else {}),
                    "rank": round(entry.rank, 8),
                    "symbols": [
                        {
                            "symbol": sym.symbol,
                            "kind": sym.kind,
                            "signature": sym.signature,
                            "line": sym.line,
                            "ref": asdict(sym.ref),
                            "chunk_id": sym.chunk_id,
                        }
                        for sym in entry.symbols
                    ],
                }
                for entry in self.entries
            ],
            "omitted_files": self.omitted_files,
            "total_files": self.total_files,
            "personalization_seeds": list(self.personalization_seeds),
            "ranks": {k: round(v, 8) for k, v in self.ranks.items()},
        }


def _line_offsets(lines: list[str], base: int = 0) -> list[int]:
    offsets = [base]
    for line in lines:
        offsets.append(offsets[-1] + (len(line) if line.isascii() else len(line.encode("utf-8"))))
    return offsets


def _compact_py_signature(node: ast.AST) -> str:
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        sig = f"class {node.name}({bases}):" if bases else f"class {node.name}:"
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        args = ast.unparse(node.args)
        ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
        sig = f"{prefix} {node.name}({args}){ret}:"
    else:
        sig = ""
    sig = " ".join(sig.split())
    return sig[:160] + ("..." if len(sig) > 160 else "")


class _PythonDef(NamedTuple):
    symbol: str
    short_name: str
    kind: str
    signature: str
    line: int
    start: int
    end: int
    parent: str | None


class _PythonRecords(NamedTuple):
    definitions: tuple[_PythonDef, ...]
    references: tuple[str, ...]
    imports: tuple[str, ...]


# Cache only immutable, source-relative data. Never cache a Store, artifact,
# qualified filesystem path, scope, trust label, ranking or raw source buffer.
_PARSER_VERSION = "python-ast-v2"
_PYTHON_CACHE: OrderedDict[tuple[str, str], _PythonRecords | None] = OrderedDict()
_CACHE_LOCK = Lock()


def _python_records(content: bytes) -> _PythonRecords | None:
    key = (digest(content), _PARSER_VERSION)
    with _CACHE_LOCK:
        if key in _PYTHON_CACHE:
            _PYTHON_CACHE.move_to_end(key)
            return _PYTHON_CACHE[key]
    parsed = _parse_python(content.decode("utf-8"))
    with _CACHE_LOCK:
        _PYTHON_CACHE[key] = parsed
        if len(_PYTHON_CACHE) > 2048:
            _PYTHON_CACHE.popitem(last=False)
    return parsed


def _parse_python(text: str) -> _PythonRecords | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None

    offsets = _line_offsets(text.splitlines(keepends=True))
    defs: list[_PythonDef] = []
    refs: set[str] = set()
    imports: set[str] = set()
    aliases: dict[str, str] = {}

    def _visit_block(body: list[ast.AST], parent_qual: str | None = None) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = getattr(node, "decorator_list", ())
                start_ln = min([node.lineno, *(d.lineno for d in decorators)])
                end_ln = node.end_lineno or node.lineno
                qual = f"{parent_qual}.{node.name}" if parent_qual else node.name
                kind = (
                    "class" if isinstance(node, ast.ClassDef)
                    else "method" if parent_qual is not None
                    else "async_function" if isinstance(node, ast.AsyncFunctionDef)
                    else "function"
                )
                defs.append(_PythonDef(
                    qual, node.name, kind, _compact_py_signature(node), node.lineno,
                    offsets[start_ln - 1], offsets[end_ln], parent_qual,
                ))
                if isinstance(node, ast.ClassDef):
                    _visit_block(node.body, qual)

    _visit_block(tree.body)

    attributes = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
                root = alias.name.split(".", 1)[0]
                aliases[alias.asname or root] = alias.name if alias.asname else root
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level + (node.module or "")
            for alias in node.names:
                if alias.name == "*":
                    imports.add(prefix)
                else:
                    path = prefix + ("." if node.module else "") + alias.name
                    imports.add(path)
                    aliases[alias.asname or alias.name] = path
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if len(node.id) >= 2 and node.id.casefold() not in _PY_BUILTINS:
                refs.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            attributes.append(node)

    refs.difference_update(aliases)
    for node in attributes:
        parts = []
        root = node
        while isinstance(root, ast.Attribute):
            parts.append(root.attr)
            root = root.value
        if isinstance(root, ast.Name) and root.id in aliases:
            imports.add(aliases[root.id] + "." + ".".join(reversed(parts)))
        elif len(node.attr) >= 2 and node.attr.casefold() not in _PY_BUILTINS:
            refs.add(node.attr)
    return _PythonRecords(tuple(defs), tuple(sorted(refs)), tuple(sorted(imports)))


def _extract_code_regex(ref: Ref, logical_path: str, text: str, lines: list[str], offsets: list[int]) -> FileSymbols:
    defs: list[SymbolDef] = []
    seen_syms: dict[str, int] = {}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "#")):
            continue
        for kind, pat in _CODE_DEF_PATTERNS:
            match = pat.match(line)
            if match:
                name = match.group(1)
                count = seen_syms.get(name, 0) + 1
                seen_syms[name] = count
                qual = name if count == 1 else f"{name}#{count}"
                sig = stripped.rstrip("{").strip()
                sig = (sig[:160] + "...") if len(sig) > 160 else sig
                sym_ref = Ref(ref.name, ref.revision, offsets[idx], offsets[idx + 1])
                defs.append(SymbolDef(
                    file_name=logical_path,
                    revision=ref.revision,
                    symbol=qual,
                    short_name=name,
                    kind=kind,
                    signature=sig,
                    line=idx + 1,
                    ref=sym_ref,
                    chunk_id=stable_chunk_id(logical_path, qual, ref.revision),
                ))
                break
    defined_names = {d.short_name for d in defs}
    refs = sorted({
        tok for tok in _IDENT_RE.findall(text)
        if tok not in defined_names and tok.casefold() not in _PY_BUILTINS
    })
    return FileSymbols(ref, logical_path, tuple(defs), tuple(refs))


def _extract_markdown(ref: Ref, logical_path: str, lines: list[str], offsets: list[int]) -> FileSymbols:
    defs: list[SymbolDef] = []
    in_fence = False
    fence_char = ""
    seen: dict[str, int] = {}
    for idx, line in enumerate(lines):
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
                fence_char = ""
            continue
        if in_fence:
            continue
        match = _MD_HEADING_RE.match(line)
        if match:
            title = match.group(2).strip()
            count = seen.get(title, 0) + 1
            seen[title] = count
            qual = title if count == 1 else f"{title}#{count}"
            sig = f"{match.group(1)} {title}"[:160]
            sym_ref = Ref(ref.name, ref.revision, offsets[idx], offsets[idx + 1])
            defs.append(SymbolDef(
                file_name=logical_path,
                revision=ref.revision,
                symbol=qual,
                short_name=title,
                kind="heading",
                signature=sig,
                line=idx + 1,
                ref=sym_ref,
                chunk_id=stable_chunk_id(logical_path, qual, ref.revision),
            ))
    return FileSymbols(ref, logical_path, tuple(defs), ())


def extract_file_symbols(
    ref: Ref,
    content: bytes,
    *,
    file_path: str | None = None,
    media_type: str = "text/plain",
) -> FileSymbols:
    """Extract definitions and outbound references from one UTF-8 artifact."""
    logical = (file_path or ref.name).replace("\\", "/")
    lower = logical.casefold()
    base_media = media_type.split(";", 1)[0].strip().casefold()
    python = lower.endswith(".py") or base_media in {"text/x-python", "application/x-python"}
    try:
        if python and (parsed := _python_records(content)) is not None:
            definitions = tuple(SymbolDef(
                logical, ref.revision, d.symbol, d.short_name, d.kind, d.signature, d.line,
                Ref(ref.name, ref.revision, ref.start + d.start, ref.start + d.end),
                stable_chunk_id(logical, d.symbol, ref.revision), d.parent,
            ) for d in parsed.definitions)
            return FileSymbols(ref, logical, definitions, parsed.references, parsed.imports)
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return FileSymbols(ref, logical, (), ())
    if not text:
        return FileSymbols(ref, logical, (), ())
    lines = text.splitlines(keepends=True)
    offsets = _line_offsets(lines, ref.start)
    if python:
        return _extract_code_regex(ref, logical, text, lines, offsets)
    if lower.endswith(_CODE_EXTS) or base_media in _CODE_MEDIA_TYPES:
        return _extract_code_regex(ref, logical, text, lines, offsets)
    if lower.endswith((".md", ".markdown", ".mdx")) or base_media in {"text/markdown", "text/x-markdown"}:
        return _extract_markdown(ref, logical, lines, offsets)
    return _extract_code_regex(ref, logical, text, lines, offsets)


def personalized_pagerank(
    nodes: Sequence[str],
    edges: dict[str, dict[str, float]],
    personalization: dict[str, float],
    *,
    damping: float = 0.85,
    max_iter: int = 60,
    tol: float = 1e-9,
) -> dict[str, float]:
    """Deterministic Personalized PageRank over a directed weighted graph."""
    ordered = tuple(sorted(dict.fromkeys(nodes)))
    n = len(ordered)
    if n == 0:
        return {}
    if n == 1:
        return {ordered[0]: 1.0}

    p_raw = {node: max(0.0, float(personalization.get(node, 0.0))) for node in ordered}
    p_sum = sum(p_raw.values())
    if p_sum <= 0.0:
        p = {node: 1.0 / n for node in ordered}
    else:
        p = {node: p_raw[node] / p_sum for node in ordered}

    out_totals = {node: sum(w for w in edges.get(node, {}).values() if w > 0.0) for node in ordered}
    rank = dict(p)

    for _ in range(max_iter):
        nxt = {node: (1.0 - damping) * p[node] for node in ordered}
        dangling_mass = 0.0
        for u in ordered:
            total_w = out_totals[u]
            if total_w <= 0.0:
                dangling_mass += rank[u]
                continue
            share = damping * rank[u] / total_w
            for v, weight in edges.get(u, {}).items():
                if weight > 0.0 and v in nxt:
                    nxt[v] += share * weight
        if dangling_mass > 0.0:
            for v in ordered:
                nxt[v] += damping * dangling_mass * p[v]
        # Renormalize to guard floating-point drift
        total_r = sum(nxt.values())
        if total_r > 0.0:
            for v in ordered:
                nxt[v] /= total_r
        diff = sum(abs(nxt[v] - rank[v]) for v in ordered)
        rank = nxt
        if diff < tol:
            break
    return rank


def _file_stem(path: str) -> str:
    leaf = path.replace("\\", "/").rsplit("/", 1)[-1]
    stem = leaf.rsplit(".", 1)[0] if "." in leaf else leaf
    return stem


def _python_modules(paths):
    """Index absolute package paths and unambiguous suffixes for source roots like src/."""
    exact = {}
    suffixes = {}
    for path in paths:
        if not path.endswith(".py"):
            continue
        parts = path[:-3].split("/")
        if parts[-1] == "__init__":
            parts.pop()
        exact[".".join(parts)] = path
        for i in range(1, len(parts)):
            suffix = ".".join(parts[i:])
            suffixes[suffix] = None if suffix in suffixes else path
    return {**suffixes, **exact}


def _import_target(source: str, qualified: str, modules: dict):
    tail = qualified.lstrip(".")
    level = len(qualified) - len(tail)
    parts = tail.split(".") if tail else []
    if level:
        path = source.split("/")
        if level > len(path):
            return None
        parts = path[:-level] + parts
    # Prefer a submodule to a symbol exported by its parent package.
    for end in range(len(parts), 0, -1):
        target = modules.get(".".join(parts[:end]))
        if target:
            return target, parts[end] if end < len(parts) else None
    return None


def _render_skeleton_for_selection(
    selected_syms: list[tuple[str, SymbolDef]],
    by_file: dict[str, FileSymbols],
    ranks: dict[str, float],
) -> tuple[str, tuple[RepoMapEntry, ...]]:
    """Render compact L0 file headers + class/def signatures grouped by PageRank."""
    if not selected_syms:
        return "", ()
    chosen_by_file: dict[str, dict[str, SymbolDef]] = {}
    for file_path, sym in selected_syms:
        file_map = chosen_by_file.setdefault(file_path, {})
        file_map[sym.symbol] = sym
        # Keep enclosing parent class header whenever a method is chosen
        if sym.parent is not None and sym.parent not in file_map:
            parent_def = next((d for d in by_file[file_path].definitions if d.symbol == sym.parent), None)
            if parent_def is not None:
                file_map[parent_def.symbol] = parent_def

    ordered_files = sorted(chosen_by_file.keys(), key=lambda fp: (-ranks.get(fp, 0.0), fp))
    entries: list[RepoMapEntry] = []
    blocks: list[str] = []
    for fp in ordered_files:
        fs = by_file[fp]
        syms = tuple(sorted(chosen_by_file[fp].values(), key=lambda d: (d.line, d.symbol)))
        lines = [f"{fp} (rev {fs.ref.revision}):"]
        for sym in syms:
            indent = "    " if sym.parent is not None else "  "
            lines.append(f"{indent}{sym.signature}")
        skeleton = "\n".join(lines)
        blocks.append(skeleton)
        entries.append(RepoMapEntry(fs.ref, fp, ranks.get(fp, 0.0), syms, skeleton))
    return "\n".join(blocks) + "\n", tuple(entries)


def build_repo_map_from_documents(
    documents: Sequence[tuple[Ref, bytes, str, str]],
    *,
    budget_bytes: int = 4096,
    seed_refs: Sequence[Ref | str] = (),
    query: str | None = None,
    counter: Callable[[str], int] | None = None,
) -> RepoMap:
    """Build a PageRank-ranked, binary-search budget-packed L0 repo map.

    Each item in ``documents`` is ``(ref, content_bytes, file_path, media_type)``.
    """
    integer(budget_bytes, 1)
    if query is not None:
        if not isinstance(query, str) or len(query) > 1024:
            raise InvalidRequest("Repo map query must be a string up to 1024 characters.")
        unicode_text(query)

    file_symbols_list: list[FileSymbols] = []
    for ref, content, file_path, media_type in documents:
        fs = extract_file_symbols(ref, content, file_path=file_path, media_type=media_type)
        if fs.definitions or fs.imports:
            file_symbols_list.append(fs)

    if not file_symbols_list:
        return RepoMap("", 0, budget_bytes, (), 0, 0, (), {})

    by_file = {fs.file_path: fs for fs in file_symbols_list}
    nodes = tuple(sorted(by_file.keys()))

    # Build symbol -> defining files and stem -> defining files lookups
    sym_def_files: dict[str, set[str]] = {}
    stem_def_files: dict[str, set[str]] = {}
    for fs in file_symbols_list:
        stem = _file_stem(fs.file_path)
        if len(stem) >= 2 and stem not in {"__init__", "index", "main"}:
            stem_def_files.setdefault(stem, set()).add(fs.file_path)
        for d in fs.definitions:
            if len(d.short_name) >= 2:
                sym_def_files.setdefault(d.short_name, set()).add(fs.file_path)

    edges: dict[str, dict[str, float]] = {fp: {} for fp in nodes}
    symbol_in_weight: dict[tuple[str, str], float] = {}
    modules = _python_modules(nodes)

    for fs in file_symbols_list:
        u = fs.file_path
        imported = set()
        for qualified in fs.imports:
            resolved = _import_target(u, qualified, modules)
            if resolved is None:
                continue
            v, member = resolved
            if v == u:
                continue
            if v not in imported:
                edges[u][v] = 3.0
                imported.add(v)
            if member is not None:
                symbol_in_weight[v, member] = symbol_in_weight.get((v, member), 0.0) + 1.5
        for ref_name in fs.references:
            targets = sym_def_files.get(ref_name)
            if targets:
                weight = 1.5 / len(targets)
                for v in targets:
                    if v != u:
                        edges[u][v] = edges[u].get(v, 0.0) + weight
                        symbol_in_weight[(v, ref_name)] = symbol_in_weight.get((v, ref_name), 0.0) + weight
            stem_targets = stem_def_files.get(ref_name)
            if stem_targets:
                weight = 1.0 / len(stem_targets)
                for v in stem_targets:
                    if v != u:
                        edges[u][v] = edges[u].get(v, 0.0) + weight

    # Resolve personalization seeds from touched/requested Refs or file paths
    seed_names: set[str] = set()
    for item in seed_refs:
        if isinstance(item, Ref):
            seed_names.add(item.name.replace("\\", "/"))
        elif isinstance(item, str) and item.strip():
            seed_names.add(item.replace("\\", "/"))
        else:
            raise InvalidRequest("seed_refs must contain Ref instances or file paths.")

    matched_seeds: list[str] = []
    personalization: dict[str, float] = {}
    query_terms = {t.casefold() for t in _IDENT_RE.findall(query)} if query else set()

    for fp in nodes:
        fs = by_file[fp]
        is_seed = fp in seed_names or fs.ref.name.replace("\\", "/") in seed_names
        if is_seed:
            matched_seeds.append(fp)
        w = 10.0 if is_seed else (0.1 if seed_names else 1.0)
        if not is_seed and (_file_stem(fp) in {"__main__", "main", "cli", "app", "server"}
                            or any(d.symbol == "main" for d in fs.definitions)):
            w *= 2.5
        if query_terms:
            fp_lower = fp.casefold()
            sym_lower = " ".join(d.symbol.casefold() for d in fs.definitions)
            hits = sum(1 for t in query_terms if t in fp_lower or t in sym_lower)
            if hits:
                w += 4.0 * hits
        personalization[fp] = w

    ranks = personalized_pagerank(nodes, edges, personalization)

    # Rank individual symbols across all files by PPR file rank + incoming symbol reference weight
    ranked_symbols: list[tuple[float, float, str, int, SymbolDef]] = []
    for fp in nodes:
        fs = by_file[fp]
        f_rank = ranks[fp]
        for sym in fs.definitions:
            in_w = symbol_in_weight.get((fp, sym.short_name), 0.0)
            q_hit = bool(query_terms and any(t in sym.symbol.casefold() or t in fp.casefold() for t in query_terms))
            kind_bonus = 0.15 if sym.kind in ("class", "interface", "struct") else 0.0
            score = f_rank * (1.0 + 0.5 * in_w + (2.0 if q_hit else 0.0) + kind_bonus)
            ranked_symbols.append((score, f_rank, fp, sym.line, sym))
    ranked_symbols.sort(key=lambda item: (-item[0], -item[1], item[2], item[3], item[4].symbol))

    ordered_pairs = [(fp, sym) for _, _, fp, _, sym in ranked_symbols]
    measure = counter if counter is not None else (lambda s: len(s.encode("utf-8")))

    # Binary search for the maximum prefix of ranked symbols fitting strictly inside budget_bytes.
    # Selection set is monotonically non-decreasing in k, so rendered size is monotonic in k.
    lo, hi = 0, len(ordered_pairs)
    best_text = ""
    best_entries: tuple[RepoMapEntry, ...] = ()
    best_cost = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate_text, candidate_entries = _render_skeleton_for_selection(ordered_pairs[:mid], by_file, ranks)
        cost = measure(candidate_text)
        if cost <= budget_bytes:
            best_text = candidate_text
            best_entries = candidate_entries
            best_cost = cost
            lo = mid + 1
        else:
            hi = mid - 1

    included_files = {e.file_path for e in best_entries}
    return RepoMap(
        text=best_text,
        used_bytes=best_cost,
        budget_bytes=budget_bytes,
        entries=best_entries,
        omitted_files=len(nodes) - len(included_files),
        total_files=len(nodes),
        personalization_seeds=tuple(sorted(dict.fromkeys(matched_seeds))),
        ranks=ranks,
    )


def build_repo_map(
    store,
    scope: Scope,
    *,
    budget_bytes: int = 4096,
    seed_refs: Sequence[Ref | str] = (),
    query: str | None = None,
    max_files: int = 256,
    counter: Callable[[str], int] | None = None,
    forensic_include_quarantined: bool = False,
) -> RepoMap:
    """Build a Personalized PageRank L0 repo map over current readable UTF-8 artifacts in ``store``."""
    integer(budget_bytes, 1)
    integer(max_files, 1)
    if max_files > 2000:
        raise InvalidRequest("Repo map max_files exceeds 2000.")
    if type(forensic_include_quarantined) is not bool:
        raise InvalidRequest("Forensic access requires an explicit boolean.")

    documents: list[tuple[Ref, bytes, str, str]] = []
    labels: dict[Ref, TaintLabel] = {}
    with (nullcontext() if store.db.in_transaction else store.read_transaction()):
        store.task(scope)
        excluded = set() if forensic_include_quarantined else quarantined_heads(store, scope)
        # current_refs already hides quarantine. Inspect live head metadata here
        # so exclusions can be counted without loading their blobs or using slots.
        heads = store.db.execute(
            "SELECT h.name,h.revision,a.size FROM heads h JOIN artifacts a USING(scope,name,revision) "
            "WHERE h.scope=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?) ORDER BY h.name",
            (scope.key, store.clock()),
        )
        for name, revision, size in heads:
            if (name, revision) in excluded or size > 2 * 1024 * 1024:
                continue
            ref = Ref(name, revision)
            try:
                label = store.effective_taint_for_artifact(scope, name, revision)
                if not forensic_include_quarantined and not is_eligible_for_normal_retrieval(label):
                    excluded.add((name, revision))
                    continue
                artifact = store.get(scope, ref)
            except Unavailable:
                continue
            if not forensic_include_quarantined and not is_eligible_for_normal_retrieval(artifact.taint):
                excluded.add((name, revision))
                continue
            row = store.db.execute(
                "SELECT path FROM directory_files WHERE scope=? AND name=? LIMIT 1",
                (scope.key, ref.name),
            ).fetchone()
            logical_path = row["path"] if row else ref.name
            documents.append((ref, artifact.content, logical_path, artifact.media_type))
            labels[ref] = artifact.taint
            if len(documents) >= max_files:
                break

    result = build_repo_map_from_documents(
        documents,
        budget_bytes=budget_bytes,
        seed_refs=seed_refs,
        query=query,
        counter=counter,
    )
    # Ranking and personalization also expose files outside the packed skeleton.
    aggregate = fold(labels.values(), provenance="host_executed_tool", base=IntegrityTaint.HOST_ATTESTED)
    entries = tuple(replace(entry, taint=labels[entry.ref]) for entry in result.entries)
    return replace(result, entries=entries, taint=aggregate, excluded_quarantined_count=len(excluded))
