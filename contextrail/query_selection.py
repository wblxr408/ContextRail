"""Query-driven, snapshot-fenced views over immutable source evidence."""

from dataclasses import asdict

from .errors import InvalidRequest
from .models import Ref
from .read_heat import group_components
from .recovery_ranges import contains, merge_windows, overlaps
from .retrieval import ChunkedEvidenceSelector


def prepare_query(store, scope, entries, groups, requested, suppressed, query):
    if query is None:
        return entries, groups, suppressed, None
    if not isinstance(query, str) or not query.strip() or len(query) > 2048:
        raise InvalidRequest("Query must contain 1 to 2048 characters.")
    by_ref = {Ref(**entry['ref']): dict(entry) for entry in entries}
    parsed = [(group, tuple(Ref(**ref) for ref in group['members'])) for group in groups]
    components = group_components(parsed)
    mandatory = {ref for ref, entry in by_ref.items() if entry['required']} | set(requested)
    for group, members in components:
        if group['required'] or mandatory.intersection(members):
            mandatory.update(members)
    grouped = {ref for _, members in components for ref in members}
    plan = ChunkedEvidenceSelector(store).select(scope, query,
        candidate_refs=tuple(ref for ref in by_ref if ref not in mandatory))
    ranked = [row for row in plan.ranked if row.score >= 0.01][:20]
    scores, bundles = {}, []

    def source(ref):
        parents = [parent for parent in by_ref if contains(parent, ref)]
        if not parents:
            raise InvalidRequest("A query chunk or dependency escaped its snapshot selection.")
        return min(parents, key=lambda parent: (parent not in mandatory, parent not in grouped,
                    -by_ref[parent]['priority'], parent.start))

    def remaining(ref):
        # Keep an exact requested range independently addressable. Any remaining
        # pieces stay in the same optional dependency group as the original hit.
        spans = [ref]
        for pinned in mandatory:
            if not overlaps(ref, pinned):
                continue
            pending = []
            for part in spans:
                if not overlaps(part, pinned):
                    pending.append(part)
                    continue
                if part.start < pinned.start:
                    pending.append(Ref(part.name, part.revision, part.start, pinned.start))
                if pinned.end is not None and (part.end is None or pinned.end < part.end):
                    pending.append(Ref(part.name, part.revision, pinned.end, part.end))
            spans = pending
        return spans

    for row in ranked:
        parent = source(row.chunk.ref)
        score = max(1, round(row.score * 1000))
        if parent in mandatory:
            continue
        if parent in grouped:
            scores[parent] = max(scores.get(parent, 0), score)
            continue
        members = []
        for ref in (row.chunk.ref, *row.chunk.dependencies):
            owner = source(ref)
            member = owner if owner in mandatory or owner in grouped else ref
            if member in mandatory:
                # Already guaranteed by the hard view. Binding it into an
                # optional group would accidentally make the whole group hard.
                continue
            for span in ([member] if member in grouped else remaining(member)):
                members.append(span)
                scores[span] = max(scores.get(span, 0), score)
        if members:
            bundles.append((tuple(dict.fromkeys(members)), score))

    # Coalesce duplicate/overlapping spans only inside an authorized selection.
    # Existing atomic groups and explicit recovery remain whole.
    new_refs = set(scores) - mandatory - grouped
    merged = merge_windows(new_refs, by_ref)
    remap = {ref: next(span for span in merged if contains(span, ref)) for ref in new_refs}
    for ref in merged:
        owner = source(ref)
        by_ref[ref] = {**by_ref[owner], 'ref': asdict(ref), 'cache_stable': False,
                      'priority': max(scores[old] for old, span in remap.items() if span == ref)}
    result_groups = []
    active = set(mandatory)
    for group, members in components:
        score = max((scores.get(ref, 0) for ref in members), default=0)
        if score or mandatory.intersection(members):
            active.update(members)
        result_groups.append({**group, 'members': [asdict(ref) for ref in members], 'priority': score})
        for ref in members:
            if ref not in mandatory:
                by_ref[ref]['priority'] = score
    ids = {group['id'] for group in result_groups}
    for members, score in bundles:
        members = tuple(dict.fromkeys(remap.get(ref, ref) for ref in members))
        active.update(members)
        name = 'query-' + str(len(result_groups))
        while name in ids:
            name += '-q'
        ids.add(name)
        result_groups.append({'id': name, 'members': [asdict(ref) for ref in members],
                              'required': False, 'priority': score})
    # An unmatched page remains navigable, never a fallback full-body prefetch.
    suppressed = set(by_ref) - active
    diagnostics = {'route': 'lexical_structural', 'matches': len(ranked),
                   'unmatched_terms': list(plan.unmatched_terms[:16]),
                   'candidate_truncated': plan.candidate_truncated,
                   'scope': 'exact_snapshot', 'model_consumption': 'unknown'}
    return list(by_ref.values()), result_groups, suppressed, diagnostics
