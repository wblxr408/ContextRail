"""Query-driven, snapshot-fenced views over immutable source evidence."""

from collections import Counter
from dataclasses import asdict
from math import sqrt

from .errors import InvalidRequest
from .models import Ref
from .read_heat import group_components
from .recovery_ranges import contains, merge_windows, overlaps
from .retrieval import ChunkedEvidenceSelector, han_term, lexical_tokens


_QUESTION_WORDS = frozenset(
    'what why where when how who which please could can would should do does did for from with '
    'this that these those the and into about we you me my our it its is are was were be to of an in on'.split()
)
_QUESTION_PHRASES = (
    '我想知道', '为什么', '怎么做', '怎么办', '做一下', '可不可以', '能不能', '有哪些',
    '是不是', '你觉得', '我希望', '我认为', '你认为', '能否', '是否', '怎样', '如何',
    '什么', '怎么', '为何', '请问', '帮我', '给我', '现在', '一下', '看看', '这个',
    '那个', '还有', '继续', '可以', '直接', '我们', '然后', '进行', '需要',
    '重新', '一个', '使用', '当前', '相关', '已经', '实际', '所有', '结合', '目前',
)
_PARTICLES = frozenset('的了你我这那把及和或与')
_GENERIC_ACTIONS = frozenset(('建立', '创建', '完成', '成功', '处理', '执行', '分析', '查询', '更新', '失败'))
AUTOMATIC_BODY_BYTES = 2048


def automatic_query(prompt):
    """Strip conversational filler before expanding Han phrases into bigrams."""
    if not isinstance(prompt, str):
        return None
    terms = []
    for _, _, token in lexical_tokens(prompt[:2048]):
        if han_term(token):
            for phrase in _QUESTION_PHRASES:
                token = token.replace(phrase, ' ')
            terms.extend(part for part in token.split() if len(part) > 1 and part != '实现')
        elif token not in _QUESTION_WORDS and len(token) > 1:
            terms.append(token)
    return ' '.join(dict.fromkeys(terms))[:2048].strip() or None


def _independent_terms(parts, matched):
    # Count non-overlapping evidence in the question. 上下 and 下文 carry
    # only one cue in 上下文. Repetitions should not create a second cue.
    used = set()
    for part in parts:
        if not han_term(part):
            if part in matched:
                used.add(part)
            continue
        i = 0
        while i + 1 < len(part):
            pair = part[i:i+2]
            if pair in matched and pair not in used and _PARTICLES.isdisjoint(pair):
                used.add(pair)
                i += 2
            else:
                i += 1
    return len(used)


def _automatic_hits(rows, query):
    # Repeated template vocabulary should not fill the hook when a more
    # discriminating subject occurs in just a few chunks of this snapshot.
    frequency = Counter(term for row in rows for term in row.matched_terms)
    parts = query.split()
    identifiers = {t for t in parts if any(c in t for c in '_./:-')}
    names = {t for t in parts if not han_term(t) and len(t) >= 4 and not t.isdecimal()}
    size = sum(len(t) if han_term(t) else 2 for t in parts)
    # A broad qualifier (知识) and a distinctive subject (聚类) may occur
    # separately. Allow only the rarer subject, never a shared action or
    # status. Two cues still have to occur in the same chunk to count as two.
    distinctive = set()
    if not names and size <= 6:
        subjects = {t: n for t, n in frequency.items()
                    if len(t) == 2 and t not in _GENERIC_ACTIONS and _PARTICLES.isdisjoint(t)}
        if _independent_terms(parts, subjects) >= 2:
            common = max(subjects.values())
            distinctive = {t for t, n in subjects.items() if n * 2 <= common}
    needed = 3 if size > 20 else 2
    scored = []
    for row in rows:
        matched = set(row.matched_terms)
        if row.score < 0.01 or (identifiers and identifiers.isdisjoint(matched)):
            continue
        ref = row.chunk.ref
        if ref.end is not None and ref.end - ref.start > AUTOMATIC_BODY_BYTES:
            continue
        cues = _independent_terms(parts, matched)
        if names and names.isdisjoint(matched) and (cues < 3 or not matched.intersection(parts)):
            continue
        exact_subject = any(t in matched and (len(parts) == 1 or (han_term(t) and len(t) >= 3)) for t in parts)
        if not cues or (cues < needed and not identifiers and distinctive.isdisjoint(matched) and not exact_subject):
            continue
        relevance = row.score / sqrt(min(frequency[t] for t in matched))
        scored.append((cues, relevance, row))
    if not scored:
        return []
    # Prefer a genuinely joint match when one is available. Select roots
    # before dependency closure so that a cap never splits an atomic group.
    minimum = min(needed, max(cues for cues, _, _ in scored))
    eligible = [(score, row) for cues, score, row in scored if cues >= minimum]
    eligible.sort(key=lambda pair: -pair[0])
    return [row for score, row in eligible[:3] if score >= 0.55 * eligible[0][0]]


def prepare_query(store, scope, entries, groups, requested, suppressed, query, *, automatic=False):
    if query is None and not automatic:
        return entries, groups, suppressed, None
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 2048):
        raise InvalidRequest("Query must contain 1 to 2048 characters.")
    by_ref = {Ref(**entry['ref']): dict(entry) for entry in entries}
    parsed = [(group, tuple(Ref(**ref) for ref in group['members'])) for group in groups]
    components = group_components(parsed)
    mandatory = {ref for ref, entry in by_ref.items() if entry['required']} | set(requested)
    for group, members in components:
        if group['required'] or mandatory.intersection(members):
            mandatory.update(members)
    if query is None:
        # A compaction or a conversational prompt has no retrieval objective.
        # Keep mandatory groups whole and leave other evidence addressable.
        return entries, groups, suppressed | (set(by_ref) - mandatory), None
    grouped = {ref for _, members in components for ref in members}
    plan = ChunkedEvidenceSelector(store).select(scope, query,
        candidate_refs=tuple(ref for ref in by_ref if ref not in mandatory), whole_words=automatic)
    ranked = _automatic_hits(plan.ranked, query) if automatic else [row for row in plan.ranked if row.score >= 0.01][:20]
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
