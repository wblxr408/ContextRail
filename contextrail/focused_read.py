"""Extractive focused read-back (P3), inspired by SWE-Pruner & RECOMP.

Selects only query-relevant lines and AST/structural enclosing signatures from
an exact UTF-8 evidence artifact, returning excerpts with global 1-based line
numbers, exact character-aligned UTF-8 byte intervals ``(start, end)`` matching
``store.get(scope, Ref(name, revision, start, end))`` byte-for-byte, and the
full original ``Ref`` for guaranteed recoverability.

When nothing matches ``focus``, abstains explicitly (``matched: False``,
``abstained: True``, ``excerpts: []``) without ever fabricating lines.
"""

from __future__ import annotations

import ast
from dataclasses import asdict
import math
import re
from textwrap import dedent
from typing import Iterable

from .errors import InvalidRequest
from .indexing import split_identifier_tokens
from .models import Ref, integer, unicode_text
from .retrieval import han_term, lexical_tokens


FOCUSED_READ_SCHEMA = "contextrail.focused-read.v1"
MAX_FOCUS_LEN = 1024
MAX_CONTEXT_LINES = 20

_BRACE_HEADER_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:abstract\s+)?(?:pub\s+)?"
    r"(?:class|interface|struct|enum|trait|function|func|fn)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
)
_PY_HEADER_RE = re.compile(r"^([ \t]*)(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")


def global_line_at(content: bytes, position: int) -> int:
    """Compute exact 1-based global line number at byte ``position`` (CRLF/CR/LF aware)."""
    return (
        1
        + content.count(b"\n", 0, position)
        + content.count(b"\r", 0, position)
        - content.count(b"\r\n", 0, min(len(content), position + 1))
    )


def _query_terms(focus: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(exact_terms, expanded_terms)`` for deterministic focus scoring."""
    exact: list[str] = []
    expanded: list[str] = []
    for start, end, word in lexical_tokens(focus):
        raw = focus[start:end]
        exact.append(word)
        expanded.append(word)
        if han_term(word) and len(word) > 2:
            for i in range(len(word) - 1):
                expanded.append(word[i:i + 2])
        else:
            for sub in split_identifier_tokens(raw):
                expanded.append(sub)
    return tuple(dict.fromkeys(exact)), tuple(dict.fromkeys(expanded))


def _line_tokens(line: str) -> set[str]:
    tokens: set[str] = set()
    for start, end, word in lexical_tokens(line):
        raw = line[start:end]
        tokens.add(word)
        if "/" in word:
            for part in word.split("/"):
                if len(part) > 1:
                    tokens.add(part)
        if han_term(word):
            if len(word) > 2:
                for i in range(len(word) - 1):
                    tokens.add(word[i:i + 2])
            for ch in word:
                tokens.add(ch)
        else:
            tokens.update(split_identifier_tokens(raw))
    return tokens


def _py_header_line(node: ast.AST, lines: list[str]) -> int:
    decorators = getattr(node, "decorator_list", ())
    if not decorators:
        return node.lineno
    # AST locations point to the expression inside a parenthesized decorator.
    line = decorators[0].lineno
    while line > 1 and not lines[line - 1].lstrip().startswith("@"):
        line -= 1
    return line


def _py_header_end_line(node: ast.AST, lines: list[str]) -> int:
    """Return 0-based exclusive end line of a Python def/class signature header."""
    body = getattr(node, "body", None)
    if body:
        first_body = body[0]
        first_body_line = _py_header_line(first_body, lines)
        # Signature lines precede the first body statement
        if first_body_line > node.lineno:
            end_idx = first_body_line - 1
            # Comments before the first statement are body context, not signature.
            while end_idx > node.lineno and (
                not lines[end_idx - 1].strip() or lines[end_idx - 1].lstrip().startswith("#")
            ):
                end_idx -= 1
            # A multiline header may end on the first statement's line.
            if lines[first_body_line - 1].encode()[:first_body.col_offset].rstrip().endswith(b":"):
                return first_body_line
            return end_idx
    return min(len(lines), node.lineno)


def _python_scopes(text: str, lines: list[str]) -> list[tuple[int, int, int, str, str]]:
    """Return list of ``(header_start, header_end, block_end, qual_name, kind)`` (0-based)."""
    try:
        tree = ast.parse(text)
    except IndentationError:
        # A byte range can start at an indented but otherwise complete method.
        # Dedent only the parser's view. The caller slices the original bytes.
        view = dedent(text)
        try:
            tree = ast.parse(view)
        except SyntaxError:
            return _python_indent_scopes(lines)
        lines = view.splitlines(keepends=True)
    except SyntaxError:
        return _python_indent_scopes(lines)

    scopes: list[tuple[int, int, int, str, str]] = []

    def _walk(body: Iterable[ast.AST], parent: str | None = None) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                h_start = _py_header_line(node, lines) - 1
                h_end = _py_header_end_line(node, lines)
                b_end = node.end_lineno or h_end
                qual = f"{parent}.{node.name}" if parent else node.name
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                scopes.append((h_start, h_end, b_end, qual, kind))
                _walk(node.body, qual)
            elif isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                # Include definitions nested under a guard, try/except, etc.
                _walk(ast.iter_child_nodes(node), parent)

    _walk(tree.body)
    return scopes


def _python_indent_scopes(lines: list[str]) -> list[tuple[int, int, int, str, str]]:
    """Fallback Python scope detector for partial sub-range slices."""
    headers: list[tuple[int, int, str, str]] = []
    for i, line in enumerate(lines):
        m = _PY_HEADER_RE.match(line)
        if m:
            indent = len(m.group(1).expandtabs(4))
            kind = "class" if "class " in line else "function"
            headers.append((i, indent, m.group(2), kind))
    scopes: list[tuple[int, int, int, str, str]] = []
    for idx, (start, indent, name, kind) in enumerate(headers):
        end = len(lines)
        for j in range(start + 1, len(lines)):
            stripped = lines[j].strip()
            if not stripped or stripped.startswith("#"):
                continue
            cur_indent = len(lines[j][: len(lines[j]) - len(lines[j].lstrip(" \t"))].expandtabs(4))
            if cur_indent <= indent:
                end = j
                break
        scopes.append((start, start + 1, end, name, kind))
    return scopes


def _markdown_scopes(lines: list[str]) -> list[tuple[int, int, int, str, str]]:
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    fence_char = ""
    for i, line in enumerate(lines):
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
        if not in_fence:
            m = _MD_HEADING_RE.match(line)
            if m:
                headings.append((i, len(m.group(1)), m.group(2).strip()))
    scopes: list[tuple[int, int, int, str, str]] = []
    for idx, (start, level, title) in enumerate(headings):
        end = len(lines)
        for nxt_start, nxt_level, _ in headings[idx + 1 :]:
            if nxt_level <= level:
                end = nxt_start
                break
        scopes.append((start, start + 1, end, title, "heading"))
    return scopes


def _brace_scopes(lines: list[str]) -> list[tuple[int, int, int, str, str]]:
    from .chunking import StructuralChunker

    depths = StructuralChunker._scan_brace_depths(lines)
    scopes: list[tuple[int, int, int, str, str]] = []
    n = len(lines)
    for i, line in enumerate(lines):
        m = _BRACE_HEADER_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        kind = "class" if any(kw in line for kw in ("class ", "interface ", "struct ", "enum ", "trait ")) else "function"
        start_depth = depths[i][0]
        j = i
        saw = depths[i][2]
        while not saw and j + 1 < n and j - i < 5:
            j += 1
            saw = saw or depths[j][2]
        h_end = j + 1
        while j + 1 < n and depths[j][1] > start_depth:
            j += 1
        scopes.append((i, h_end, j + 1, name, kind))
    return scopes


def _extract_scopes(ref: Ref, text: str, lines: list[str], media_type: str) -> list[tuple[int, int, int, str, str]]:
    lower = ref.name.casefold()
    base_media = media_type.split(";", 1)[0].strip().casefold()
    if lower.endswith(".py") or base_media in {"text/x-python", "application/x-python"}:
        return _python_scopes(text, lines)
    if lower.endswith((".md", ".markdown", ".mdx")) or base_media in {"text/markdown", "text/x-markdown"}:
        return _markdown_scopes(lines)
    if lower.endswith((".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rs", ".c", ".cpp", ".h", ".cs")) or base_media in {
        "text/javascript", "application/javascript", "text/typescript", "application/typescript",
    }:
        return _brace_scopes(lines)
    return []


def focused_read(
    content: bytes,
    ref: Ref,
    focus: str,
    *,
    max_bytes: int | None = None,
    context_lines: int = 2,
    media_type: str = "text/plain",
    base_line: int = 1,
) -> dict:
    """Extract focused, AST-boundary-preserving excerpts with byte-exact Refs.

    Parameters
    ----------
    content:
        Raw UTF-8 bytes of ``ref``.
    ref:
        Exact ``Ref`` whose bytes are ``content``.
    focus:
        Caller query guiding extractive line/block selection.
    max_bytes:
        Optional strict upper bound on total UTF-8 bytes across returned excerpts.
    context_lines:
        Number of surrounding lines (0..20) kept around each matched line.
    media_type:
        Artifact media type used alongside ``ref.name`` for AST/structure dispatch.
    base_line:
        Global 1-based line number of the first line of ``content``.
    """
    if not isinstance(ref, Ref) or not isinstance(content, bytes):
        raise InvalidRequest("Focused read requires a Ref and byte content.")
    if not isinstance(focus, str) or not focus.strip() or len(focus) > MAX_FOCUS_LEN:
        raise InvalidRequest(f"Focus query must contain 1-{MAX_FOCUS_LEN} characters.")
    unicode_text(focus)
    integer(context_lines, 0)
    if context_lines > MAX_CONTEXT_LINES:
        raise InvalidRequest(f"context_lines cannot exceed {MAX_CONTEXT_LINES}.")
    integer(base_line, 1)
    if max_bytes is not None:
        integer(max_bytes, 1)

    try:
        text = content.decode("utf-8")
        unicode_text(text)
    except UnicodeDecodeError:
        raise InvalidRequest("Focused read requires valid UTF-8 text evidence.") from None

    lines = text.splitlines(keepends=True)
    total_lines = len(lines)
    exact_terms, expanded_terms = _query_terms(focus)
    if lines and not expanded_terms:
        raise InvalidRequest("Focus query contains no searchable lexical terms.")

    offsets = [ref.start]
    line_byte_lens: list[int] = []
    for line in lines:
        blen = len(line) if line.isascii() else len(line.encode("utf-8"))
        line_byte_lens.append(blen)
        offsets.append(offsets[-1] + blen)

    scopes = _extract_scopes(ref, text, lines, media_type)
    scopes_by_line: list[list[tuple[int, int, int, str, str]]] = [[] for _ in range(total_lines)]
    header_lines: set[int] = set()
    for sc in scopes:
        h_start, h_end, b_end, _, _ = sc
        for ln in range(max(0, h_start), min(total_lines, h_end)):
            header_lines.add(ln)
        for ln in range(max(0, h_start), min(total_lines, b_end)):
            scopes_by_line[ln].append(sc)
    for ln in range(total_lines):
        # Outer-to-inner order
        scopes_by_line[ln].sort(key=lambda sc: (sc[0], -(sc[2] - sc[0])))

    # Compute BM25 line scores with exact literal + identifier-split + CJK substring matching
    line_token_sets = [_line_tokens(line) for line in lines]
    line_lower = [line.casefold() for line in lines]
    focus_lower = focus.strip().casefold()

    df: dict[str, int] = {}
    for term in expanded_terms:
        if han_term(term):
            df[term] = sum(1 for low in line_lower if term in low)
        else:
            df[term] = sum(1 for tset, low in zip(line_token_sets, line_lower) if term in tset or (len(term) >= 4 and term in low))

    avg_len = sum(max(1, len(tset)) for tset in line_token_sets) / max(1, total_lines)
    exact_set = set(exact_terms)

    scored_lines: list[tuple[float, int, list[str]]] = []
    for idx in range(total_lines):
        tset = line_token_sets[idx]
        low = line_lower[idx]
        matched_here: list[str] = []
        score = 0.0
        dl = max(1, len(tset))
        for term in expanded_terms:
            hit = False
            exact_hit = False
            if han_term(term):
                if term in low:
                    hit = True
                    exact_hit = term in exact_set
            else:
                if term in tset:
                    hit = True
                    exact_hit = term in exact_set
                elif len(term) >= 4 and term in low:
                    hit = True
            if not hit:
                continue
            matched_here.append(term)
            tf = max(1, low.count(term))
            idf = math.log(1.0 + (total_lines - df[term] + 0.5) / (df[term] + 0.5))
            bm25 = idf * (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * dl / avg_len))
            score += bm25 * (1.8 if exact_hit else 1.0)
        if score > 0.0:
            if len(focus_lower) >= 3 and focus_lower in low:
                score += 2.5
            if idx in header_lines:
                score *= 1.35
            scored_lines.append((score, idx, list(dict.fromkeys(matched_here))))

    # RECOMP-style explicit abstention when nothing matches focus
    if not scored_lines:
        return {
            "schema": FOCUSED_READ_SCHEMA,
            "focus": focus,
            "source_ref": asdict(ref),
            "matched": False,
            "abstained": True,
            "status": "no_match",
            "reason": "no_match" if lines else "empty_source",
            "partial_signature": False,
            "budget_omitted": False,
            "source_matched_lines": 0,
            "excerpts": [],
            "matched_lines": 0,
            "total_lines": total_lines,
            "returned_bytes": 0,
            "source_bytes": len(content),
            "omitted_excerpts": 0,
        }

    scored_lines.sort(key=lambda item: (-item[0], item[1]))
    line_score_map = {idx: sc for sc, idx, _ in scored_lines}
    line_terms_map = {idx: terms for _, idx, terms in scored_lines}

    # Pay for complete signatures and matches first. In particular, never let a
    # readability gap or context window crowd out a later definition.
    selected: set[int] = set()
    used_bytes = 0

    def reserve(group: set[int]) -> bool:
        nonlocal used_bytes
        extra = group - selected
        delta = sum(line_byte_lens[ln] for ln in extra)
        if max_bytes is not None and used_bytes + delta > max_bytes:
            return False
        selected.update(extra)
        used_bytes += delta
        return True

    deferred = []
    for _, idx, _ in scored_lines:
        required = {idx}
        for start, end, *_ in scopes_by_line[idx]:
            required.update(range(start, end))
        if not reserve(required):
            deferred.append(idx)

    for idx in deferred:
        if reserve({idx}):
            for start, end, *_ in reversed(scopes_by_line[idx]):
                reserve(set(range(start, end)))

    for _, idx, _ in scored_lines:
        if idx not in selected:
            continue
        enclosing = scopes_by_line[idx]
        lo, hi = (enclosing[-1][0], enclosing[-1][2]) if enclosing else (0, total_lines)
        for distance in range(1, context_lines + 1):
            for ln in (idx - distance, idx + distance):
                if lo <= ln < hi and ln not in header_lines and ln not in line_score_map:
                    reserve({ln})

    delivered = selected.intersection(line_score_map)
    omitted_groups = len(scored_lines) - len(delivered)
    partial_signature = any(
        ln not in selected for idx in delivered
        for start, end, *_ in scopes_by_line[idx] for ln in range(start, end)
    )

    # Coalesce contiguous selected lines into exact UTF-8 byte excerpts in ascending source order
    ordered_lines = sorted(selected)
    intervals: list[tuple[int, int]] = []
    for ln in ordered_lines:
        if intervals and ln <= intervals[-1][1]:
            intervals[-1] = (intervals[-1][0], ln + 1)
        else:
            intervals.append((ln, ln + 1))

    excerpts: list[dict] = []
    returned_bytes = 0
    for s_idx, e_idx in intervals:
        b_start = offsets[s_idx]
        b_end = offsets[e_idx]
        exact_bytes = content[b_start - ref.start : b_end - ref.start]
        exact_text = exact_bytes.decode("utf-8")
        returned_bytes += len(exact_bytes)

        enclosing_syms: list[str] = []
        best_score = 0.0
        terms_here: list[str] = []
        for ln in range(s_idx, e_idx):
            for sc in scopes_by_line[ln]:
                if sc[3] not in enclosing_syms:
                    enclosing_syms.append(sc[3])
            if ln in line_score_map:
                best_score = max(best_score, line_score_map[ln])
                terms_here.extend(line_terms_map[ln])

        ex_ref = Ref(ref.name, ref.revision, b_start, b_end)
        excerpts.append({
            "ref": asdict(ex_ref),
            "line_start": base_line + s_idx,
            "line_end": base_line + e_idx - 1,
            "byte_start": b_start,
            "byte_end": b_end,
            "text": exact_text,
            "enclosing_symbols": enclosing_syms,
            "score": round(best_score, 6),
            "matched_terms": list(dict.fromkeys(terms_here)),
        })

    return {
        "schema": FOCUSED_READ_SCHEMA,
        "focus": focus,
        "source_ref": asdict(ref),
        "matched": bool(delivered),
        "abstained": not delivered,
        "status": "matched" if delivered else "omitted_by_budget",
        "reason": "partial_signature" if partial_signature else "budget_omitted" if omitted_groups else None,
        "budget_omitted": bool(omitted_groups or partial_signature),
        "partial_signature": partial_signature,
        "excerpts": excerpts,
        "matched_lines": len(delivered),
        "source_matched_lines": len(scored_lines),
        "total_lines": total_lines,
        "returned_bytes": returned_bytes,
        "source_bytes": len(content),
        "omitted_excerpts": omitted_groups,
    }
