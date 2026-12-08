"""Task-scoped offline admission and read-time selection of source-backed notes."""
from __future__ import annotations

import base64
import binascii
from collections import Counter
from dataclasses import asdict
import json

from .errors import BudgetExceeded, InvalidRequest, NotFound
from .models import Ref, canonical, integer, unicode_text
from .retrieval import _terms
from . import outcome_retrieval


# A derived index contains coordinates only. Store owns originals and note revisions.
_INDEX = """CREATE TABLE IF NOT EXISTS memory_source_lines (
 scope TEXT NOT NULL, item_id TEXT NOT NULL, name TEXT NOT NULL, revision INTEGER NOT NULL,
 start INTEGER NOT NULL, end INTEGER NOT NULL, PRIMARY KEY(scope,item_id))"""
_BUILD = """CREATE TABLE IF NOT EXISTS memory_source_builds (
 scope TEXT PRIMARY KEY, limited INTEGER NOT NULL)"""
MAX_NOTES = 128
MAX_SOURCE = 1024 * 1024
MAX_NOTE = 4096
MAX_BUDGET = 65536


def _cost(value):
    return len(canonical(value).encode('utf-8'))


def _locate(store, scope, ref, quote):
    """Return an unambiguous complete UTF-8 line inside the declared byte range."""
    row = store.db.execute(
        """SELECT a.size FROM heads h JOIN artifacts a USING(scope,name,revision)
           WHERE h.scope=? AND h.name=? AND h.revision=? AND a.invalidated=0
           AND (a.expires IS NULL OR a.expires>?)""",
        (scope.key, ref.name, ref.revision, store.clock())).fetchone()
    if row is None:
        return None, 'source_not_current'
    if row[0] > MAX_SOURCE:
        return None, 'source_too_large'
    data = store.get(scope, Ref(ref.name, ref.revision)).content
    end = ref.end if ref.end is not None else len(data)
    cursor = ref.start
    found = None
    while (i := data.find(quote, cursor, end)) >= 0:
        j = i + len(quote)
        if ((i == 0 or data[i - 1:i] == b'\n') and
                (j == len(data) or data[j:j + 1] == b'\n' or data[j:j + 2] == b'\r\n')):
            if found is not None:
                return None, 'ambiguous_source_line'
            found = Ref(ref.name, ref.revision, i, j)
        cursor = i + 1
    return (found, None) if found else (None, 'not_a_complete_source_line')


def consolidate(store, scope, lease):
    """Rebuild the newest active notes in one write transaction under the current lease."""
    with store.transaction():
        store._lease(scope, lease)
        return _consolidate_locked(store,scope)


def _consolidate_locked(store,scope):
    rejected = Counter()
    store.db.execute(_INDEX)
    store.db.execute(_BUILD)
    rows = store.db.execute(
        """SELECT id,inferred,text,sources_json FROM task_state_items WHERE scope=?
           AND status='active' ORDER BY created_at DESC,rowid DESC LIMIT ?""",
        (scope.key, MAX_NOTES + 1)).fetchall()
    limited = len(rows) > MAX_NOTES
    rows = rows[:MAX_NOTES]
    store.db.execute('DELETE FROM memory_source_lines WHERE scope=?', (scope.key,))
    for row in rows:
        refs = json.loads(row['sources_json'])
        quote = row['text'].encode('utf-8')
        if row['inferred']:
            reason = 'inferred'
        elif len(refs) != 1:
            reason = 'needs_one_source'
        elif len(quote) > MAX_NOTE or b'\n' in quote or b'\r' in quote:
            reason = 'needs_one_short_line'
        else:
            match, reason = _locate(store, scope, Ref(**refs[0]), quote)
            if match:
                store.db.execute('INSERT INTO memory_source_lines VALUES(?,?,?,?,?,?)',
                                 (scope.key, row['id'], match.name, match.revision, match.start, match.end))
        if reason:
            rejected[reason] += 1
    outcome_retrieval.refresh_utility(store.db, scope)
    store.db.execute('INSERT OR REPLACE INTO memory_source_builds VALUES(?,?)', (scope.key, int(limited)))
    return {'examined': len(rows), 'admitted': len(rows) - sum(rejected.values()),
            'rejected': dict(rejected), 'older_notes_unexamined': limited, 'model_calls': 0}


def _select(rows, capacity):
    """0/1 knapsack with deterministic ties; every selected JSON row is indivisible."""
    if sum(cost for _, _, cost in rows) <= capacity:
        return [entry for entry, _, _ in rows]
    states = {0: (0, 0)}  # bytes -> (total lexical value, bit mask)
    for i, (_, value, cost) in enumerate(rows):
        for used, (total, mask) in tuple(states.items()):
            after = used + cost
            if after <= capacity and total + value > states.get(after, (-1, 0))[0]:
                states[after] = (total + value, mask | (1 << i))
    best = max(states, key=lambda used: (states[used][0], -used))
    mask = states[best][1]
    return [entry for i, (entry, _, _) in enumerate(rows) if mask & (1 << i)]


def _eligible(store, scope):
    table = store.db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_source_builds' AND type='table'").fetchone()
    build = (store.db.execute('SELECT limited FROM memory_source_builds WHERE scope=?', (scope.key,)).fetchone()
             if table else None)
    if build is None:
        return 'not_built', {}
    records = store.db.execute(
        """SELECT m.*,s.kind,s.text FROM memory_source_lines m
           JOIN task_state_items s ON s.scope=m.scope AND s.id=m.item_id
           JOIN heads h ON h.scope=m.scope AND h.name=m.name AND h.revision=m.revision
           JOIN artifacts a ON a.scope=h.scope AND a.name=h.name AND a.revision=h.revision
           WHERE m.scope=? AND s.status='active' AND s.inferred=0 AND a.invalidated=0
           AND (a.expires IS NULL OR a.expires>?) ORDER BY s.created_at DESC,s.rowid DESC""",
        (scope.key, store.clock()))
    seen, entries = set(), {}
    for row in records:
        key = (row['text'], row['kind'])
        if key in seen:
            continue
        seen.add(key)
        ref = Ref(row['name'], row['revision'], row['start'], row['end'])
        entries[row['item_id']] = {'text': row['text'], 'kind': row['kind'], 'item_id': row['item_id'], 'source': asdict(ref)}
    return ('limited' if build[0] else 'ready'), entries


def _recheck(store, scope, entry):
    fetched = store.get(scope, Ref(**entry['source']))
    if fetched.content != entry['text'].encode('utf-8'):
        from .errors import IntegrityError
        raise IntegrityError('Admitted note no longer matches the original evidence range.')


def _handle(item_id):
    return base64.urlsafe_b64encode(bytes.fromhex(item_id)).decode('ascii').rstrip('=')


def _item_id(handle):
    if not isinstance(handle, str) or len(handle) != 22 or not handle.isascii():
        raise InvalidRequest('Provide the exact compact memory reference from this task.')
    try:
        data = base64.b64decode(handle + '==', altchars=b'-_', validate=True)
    except (ValueError, binascii.Error):
        raise InvalidRequest('Invalid compact memory reference.') from None
    if len(data) != 16 or _handle(data.hex()) != handle:
        raise InvalidRequest('Invalid compact memory reference.')
    return data.hex()


def _short(row):
    item = {'ref': _handle(row['item_id']), 'text': row['text']}
    if 'memory' in row:
        item['memory']=row['memory']
    if 'leading_route' in row:
        item['leading_route'] = row['leading_route']
    return item


def compact_packet(packet):
    """Project previously selected entries, preserving their content and order."""
    compact = {'state': packet['build_state'], 'evidence': [_short(row) for row in packet['entries']]}
    if 'source_task' in packet:
        compact['source_task'] = packet['source_task']
    return compact


def resolve_memory(store, scope, session, handle, *, budget=8192, source_task=None):
    """Resolve the active note inside its task scope, respecting withdrawal and byte budget."""
    integer(budget, 1)
    if budget > MAX_BUDGET:
        raise InvalidRequest('Readback cannot exceed 65536 bytes.')
    with store.read_transaction():
        scope = outcome_retrieval.read_scope(store, scope, session, source_task)
        _, eligible = _eligible(store, scope)
        entry = eligible.get(_item_id(handle))
        if entry is None:
            raise NotFound('The memory reference is unavailable in this task.')
        _recheck(store, scope, entry)
        if source_task is not None:
            entry = {**entry, 'source_task':source_task}
        if _cost(entry) > budget:
            raise BudgetExceeded('The complete source line and coordinates do not fit the readback budget.')
        return entry


def preload(store, scope, session, query, *, budget=4096, ranker=None, form="full", policy="baseline", source_task=None):
    """Rank scoped notes and return whole entries under the canonical UTF-8 JSON budget."""
    integer(budget, 1)
    unicode_text(query)
    if form not in ("full", "compact"):
        raise InvalidRequest("Choose full or compact memory presentation.")
    if budget > MAX_BUDGET or len(query) > 512 or not (terms := set(_terms(query))):
        raise InvalidRequest('Use a searchable query of at most 512 characters and at most 65536 bytes of context.')
    if policy == 'coevo':
        from .coevo_runtime import packet
        return packet(store,scope,session,query,budget,form,source_task)
    if policy not in ('baseline','outcome'):
        raise InvalidRequest('Choose baseline or outcome retrieval.')
    scores = None
    if ranker is not None:
        with store.read_transaction():
            origin = outcome_retrieval.read_scope(store, scope, session, source_task)
            _, eligible = _eligible(store, origin)
            for entry in eligible.values():
                _recheck(store, origin, entry)
        # No store lock while invoking the optional local models. The second transaction
        # closes the gap if the note or source has been withdrawn in the meantime.
        ids = ranker.rank_passages(query, {i: e['text'] for i, e in eligible.items()}, limit=32) if eligible else []
        if (not isinstance(ids, (list, tuple)) or len(ids) > 32
                or any(not isinstance(i, str) or i not in eligible for i in ids) or len(set(ids)) != len(ids)):
            raise InvalidRequest('The ranker returned an invalid candidate list.')
        scores = {i: 1000 // pos for pos, i in enumerate(ids, 1)}
    with store.read_transaction():
        scope = outcome_retrieval.read_scope(store, scope, session, source_task)
        build_state, eligible = _eligible(store, scope)
        if policy == 'outcome':
            utility, routes = outcome_retrieval.weights(store.db, scope, query)
        ranked = []
        for item_id, entry in eligible.items():
            lexical = len(terms.intersection(_terms(entry['text'])))
            score = scores.get(item_id, 0) if scores is not None else lexical
            if policy == 'outcome':
                semantic = scores.get(item_id, 0) / 1000 if scores else 0
                if getattr(ranker, 'min_rerank_score', None) is not None and not semantic:
                    continue
                score, leading = outcome_retrieval.score(lexical / len(terms), semantic, item_id, utility, routes)
                entry = {**entry, 'leading_route':leading}
            if score:
                ranked.append((entry, score, _cost(_short(entry) if form == "compact" else entry) + 1))
        ranked.sort(key=lambda r: -r[1])
        packet = {'schema': 'contextrail.memory-preload.v1', 'trust': 'historical_evidence',
                  'build_state': build_state, 'candidate_count': len(ranked), 'entries': []}
        if source_task is not None:
            packet['source_task'] = source_task
        remaining = budget - _cost(compact_packet(packet) if form == "compact" else packet)
        if remaining < 0:
            raise BudgetExceeded('The memory envelope does not fit this byte budget.')
        # Each extra list element adds one comma, except the first.
        packet['entries'] = _select(ranked, remaining + 1)
        for row in packet['entries']:
            _recheck(store, scope, row)
    return compact_packet(packet) if form == "compact" else packet
