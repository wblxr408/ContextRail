"""Deterministic evidence ranking for hosts that cannot hand-author Selection.

This module deliberately performs lexical retrieval only.  It makes selection
repeatable and inspectable, but it does not claim semantic recall or replace a
host's explicit must-read evidence.  Callers should evaluate its quality with
the paired A/C gate before adopting a configuration for a task class.
"""

from dataclasses import dataclass
from contextlib import nullcontext
import math
import re

from .errors import AccessDenied, InvalidRequest, Unavailable
from .chunking import EvidenceChunk, StructuralChunker, selections_for_chunks, uncovered_spans
from .models import Ref, Scope, Selection, integer, unicode_text
from .store import Store


_TERM = re.compile(r"[a-z0-9_./:=+\-]{2,}|[\u4e00-\u9fff]+", re.IGNORECASE)
_HAN = re.compile(r"[\u4e00-\u9fff]+")
_INDEX_TOKEN = re.compile(
    r"(?<![\w./\\-])[\\/]?(?:[\w.:-]+[\\/])+[\w.-]+|"
    r"[a-z0-9_./:=+\-]{2,}|[\u4e00-\u9fff]+", re.IGNORECASE,
)


def lexical_tokens(text):
    """Source character ranges paired with normalized lexical terms."""
    for match in _INDEX_TOKEN.finditer(text):
        raw = match.group().rstrip(".:")
        word = raw.casefold().replace("\\", "/")
        if word and (len(word.encode("utf-8")) <= 512 or han_term(word)):
            yield match.start(), match.start() + len(raw), word


def han_term(term):
    return _HAN.fullmatch(term) is not None


def _terms(value: str) -> tuple[str, ...]:
    unicode_text(value)
    terms: list[str] = []
    for match in _TERM.finditer(value):
        token = match.group(0).casefold()
        if "\u4e00" <= token[0] <= "\u9fff":
            # Chinese does not have whitespace word boundaries.  Preserve the
            # full phrase for exact matches and add overlapping bigrams for
            # useful partial recall without pretending this is semantic search.
            terms.append(token)
            terms.extend(token[index:index + 2] for index in range(len(token) - 1))
        else:
            terms.append(token)
    return tuple(dict.fromkeys(terms))


@dataclass(frozen=True)
class RankedEvidence:
    ref: Ref
    score: float
    matched_terms: tuple[str, ...]


@dataclass(frozen=True)
class SelectionPlan:
    """A reviewable, snapshot-ready plan produced from a retrieval query."""

    selections: tuple[Selection, ...]
    ranked: tuple[RankedEvidence, ...]
    unmatched_terms: tuple[str, ...]
    candidate_truncated: bool = False


@dataclass(frozen=True)
class RankedChunk:
    chunk: EvidenceChunk
    score: float
    matched_terms: tuple[str, ...]


@dataclass(frozen=True)
class ChunkSelectionPlan:
    """Reviewable chunk candidates and their compiler-ready references."""

    selections: tuple[Selection, ...]
    ranked: tuple[RankedChunk, ...]
    unmatched_terms: tuple[str, ...]
    candidate_truncated: bool = False
    recovery_dependencies: tuple[tuple[Ref, tuple[Ref, ...]], ...] = ()


class LexicalEvidenceSelector:
    """Rank current UTF-8 text artifacts with a local BM25-style score.

    Explicit ``must_include`` refs are always emitted as required selections,
    regardless of their score.  Optional results are only candidates; the
    existing Compiler still enforces the final packet budget and keeps omitted
    evidence recoverable through the cold-read tools.
    """

    def __init__(self, store: Store, *, max_artifacts: int = 10_000):
        if not isinstance(store, Store):
            raise InvalidRequest("Lexical selector requires a ContextRail store.")
        integer(max_artifacts, 1)
        if max_artifacts > 10_000:
            raise InvalidRequest("Lexical selector artifact limit exceeds 10000.")
        self.store = store
        self.max_artifacts = max_artifacts

    def select(self, scope: Scope, query: str, *, must_include: tuple[Ref, ...] = (),
               cache_stable: tuple[Ref, ...] = (), max_optional: int = 20,
               min_score: float = 0.01) -> SelectionPlan:
        if not isinstance(scope, Scope):
            raise InvalidRequest("Lexical selector requires a Scope.")
        if not isinstance(query, str) or not query.strip():
            raise InvalidRequest("Retrieval query must be nonempty.")
        query_terms = _terms(query)
        if not query_terms:
            raise InvalidRequest("Retrieval query contains no searchable terms.")
        if not isinstance(must_include, tuple) or any(not isinstance(ref, Ref) for ref in must_include):
            raise InvalidRequest("must_include must be a tuple of evidence references.")
        if not isinstance(cache_stable, tuple) or any(not isinstance(ref, Ref) for ref in cache_stable):
            raise InvalidRequest("cache_stable must be a tuple of evidence references.")
        if len(set(must_include)) != len(must_include) or len(set(cache_stable)) != len(cache_stable):
            raise InvalidRequest("Duplicate mandatory evidence reference.")
        if not set(cache_stable).issubset(must_include):
            raise AccessDenied("Cache-stable evidence must also be explicitly required.")
        integer(max_optional)
        if max_optional > self.max_artifacts:
            raise InvalidRequest("Optional selection limit exceeds selector artifact limit.")
        if not isinstance(min_score, (float, int)) or not math.isfinite(min_score) or min_score < 0:
            raise InvalidRequest("min_score must be a finite nonnegative number.")

        # One consistent read snapshot across enumeration and every page read, so
        # a concurrent invalidate drops a candidate instead of aborting ranking.
        with self.store.read_transaction():
            total_candidates = self.store.current_ref_count(scope)
            refs = self.store.current_refs(scope, limit=self.max_artifacts)
            if not set(must_include).issubset(refs):
                raise AccessDenied("Required evidence is not a readable current artifact in this scope.")
            # Retain term counts, never the whole decoded corpus. Nonmatching
            # documents still contribute to the BM25 length and IDF denominators.
            document_frequency = dict.fromkeys(query_terms, 0)
            matches = []
            count = total_length = 0
            revisions = {(ref.name, ref.revision): ref for ref in refs}
            for row in self.store._revision_rows(scope, revisions):
                try:
                    self.store._verify_row(row)
                    text = row["content"].decode("utf-8").casefold()
                except (Unavailable, UnicodeDecodeError):
                    continue
                ref = revisions[row["name"], row["revision"]]
                name = ref.name.casefold()
                length = max(1, len(text))
                count += 1
                total_length += length
                hits = []
                for term in query_terms:
                    frequency = text.count(term)
                    in_name = term in name
                    if frequency or in_name:
                        hits.append((term, frequency, in_name))
                        document_frequency[term] += 1
                if hits:
                    matches.append((ref, length, hits))
        average_length = total_length / max(1, count)
        ranked = []
        for ref, length, hits in matches:
            score = 0.0
            for term, frequency, in_name in hits:
                # BM25-style tf saturation and length normalization prevent a
                # large log artifact repeating a term from dominating a short,
                # directly relevant evidence page.  Names retain an exact
                # channel for paths, symbols, versions, and error codes.
                tf = frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / average_length))
                idf = math.log(1.0 + (count - document_frequency[term] + 0.5) /
                               (document_frequency[term] + 0.5))
                score += idf * (tf + (4.0 if in_name else 0.0))
            ranked.append(RankedEvidence(ref, score, tuple(term for term, _, _ in hits)))
        ranked.sort(key=lambda item: (-item.score, item.ref.name, item.ref.revision))
        optional = [item for item in ranked if item.ref not in must_include and item.score >= min_score][:max_optional]
        selections = [Selection(ref, required=True, cache_stable=ref in cache_stable) for ref in must_include]
        selections.extend(Selection(item.ref, priority=max(1, round(item.score * 1_000))) for item in optional)
        matched_terms = {term for item in ranked for term in item.matched_terms}
        return SelectionPlan(tuple(selections), tuple(ranked), tuple(term for term in query_terms if term not in matched_terms),
                             total_candidates > len(refs))


class ChunkedEvidenceSelector:
    """Rank structure-aware spans while retaining exact artifact provenance."""

    def __init__(self, store: Store, *, chunker: StructuralChunker | None = None, max_artifacts: int = 10_000):
        if not isinstance(store, Store):
            raise InvalidRequest("Chunked selector requires a ContextRail store.")
        integer(max_artifacts, 1)
        if max_artifacts > 10_000:
            raise InvalidRequest("Chunked selector artifact limit exceeds 10000.")
        self.store, self.chunker, self.max_artifacts = store, chunker or StructuralChunker(), max_artifacts

    def select(self, scope: Scope, query: str, *, must_include: tuple[EvidenceChunk, ...] = (),
               max_optional: int = 20, min_score: float = 0.01,
               candidate_refs: tuple[Ref, ...] | None = None, whole_words: bool = False) -> ChunkSelectionPlan:
        if not isinstance(scope, Scope) or not isinstance(query, str) or not query.strip():
            raise InvalidRequest("Chunked retrieval requires a scope and nonempty query.")
        if not isinstance(must_include, tuple) or any(not isinstance(chunk, EvidenceChunk) for chunk in must_include):
            raise InvalidRequest("must_include must contain evidence chunks.")
        if candidate_refs is not None and (not isinstance(candidate_refs, tuple)
                or any(not isinstance(ref, Ref) for ref in candidate_refs)
                or len(set(candidate_refs)) != len(candidate_refs)):
            raise InvalidRequest("Candidate refs must be unique exact evidence references.")
        integer(max_optional)
        if max_optional > self.max_artifacts:
            raise InvalidRequest("Optional selection limit exceeds selector artifact limit.")
        if not isinstance(min_score, (float, int)) or not math.isfinite(min_score) or min_score < 0:
            raise InvalidRequest("min_score must be a finite nonnegative number.")
        terms = _terms(query)
        if not terms:
            raise InvalidRequest("Retrieval query contains no searchable terms.")
        # Reuse the compiler's snapshot when invoked inside its read transaction.
        # A standalone selector opens one consistent read view of its own.
        with (nullcontext() if self.store.db.in_transaction else self.store.read_transaction()):
            total = self.store.current_ref_count(scope) if candidate_refs is None else len(candidate_refs)
            refs = (self.store.current_refs(scope, limit=self.max_artifacts) if candidate_refs is None
                    else candidate_refs[:self.max_artifacts])
            chunks: list[tuple[EvidenceChunk, str, str]] = []
            for ref in refs:
                try:
                    artifact = self.store._read_page(scope, ref)
                    chunk_specs = self.chunker.chunk(ref, artifact.content, source_sha256=artifact.sha256,
                                                     media_type=artifact.media_type)
                    if chunk_specs:
                        gaps = uncovered_spans(ref, len(artifact.content), chunk_specs)
                        chunk_specs += tuple(EvidenceChunk(Ref(name, revision, start, end), artifact.sha256,
                                                 'raw_gap', '<source.gap>') for name, revision, start, end in gaps
                                             if artifact.content[start - ref.start:end - ref.start].strip())
                    for chunk in chunk_specs:
                        # The artifact read already checked integrity and scope. Reuse its
                        # bytes instead of re-reading the complete object for each span.
                        start, end = chunk.ref.start - ref.start, chunk.ref.end - ref.start
                        text = artifact.content[start:end].decode("utf-8").casefold()
                        chunks.append((chunk, text, chunk.path.casefold()))
                except Unavailable:
                    continue
        frequencies = {term: sum(term in text or term in path for _, text, path in chunks) for term in terms}
        average = sum(max(1, len(text)) for _, text, _ in chunks) / max(1, len(chunks))
        ranked: list[RankedChunk] = []
        for chunk, text, path in chunks:
            matched = tuple(term for term in terms if term in text or term in path)
            if whole_words and any(not han_term(term) for term in matched):
                words = {term for _, _, term in lexical_tokens(text + ' ' + path)}
                matched = tuple(term for term in matched if han_term(term) or term in words)
            if not matched:
                continue
            score = 0.0
            for term in matched:
                count = text.count(term)
                tf = count * 2.2 / (count + 1.2 * (0.25 + 0.75 * max(1, len(text)) / average))
                idf = math.log(1.0 + (len(chunks) - frequencies[term] + 0.5) / (frequencies[term] + 0.5))
                score += idf * (tf + (4.0 if term in path else 0.0))
            ranked.append(RankedChunk(chunk, score, matched))
        ranked.sort(key=lambda item: (-item.score, item.chunk.ref.name, item.chunk.ref.start))
        mandatory = StructuralChunker.merge(must_include)
        optional = [item.chunk for item in ranked if item.chunk not in mandatory and item.score >= min_score][:max_optional]
        selected_chunks = StructuralChunker.merge(mandatory + tuple(optional))
        matched_terms = {term for item in ranked for term in item.matched_terms}
        dependencies = tuple((chunk.ref, chunk.dependencies) for chunk in selected_chunks if chunk.dependencies)
        return ChunkSelectionPlan(selections_for_chunks(selected_chunks), tuple(ranked),
                                  tuple(term for term in terms if term not in matched_terms), total > len(refs), dependencies)
