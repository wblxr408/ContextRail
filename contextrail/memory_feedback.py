"""Trusted host observations about delivered note versions; no policy mutation."""
from __future__ import annotations

from dataclasses import asdict
import json

from .errors import Conflict, InvalidRequest, NotFound
from .evidence_memory import MAX_NOTES, _eligible, _item_id, _recheck
from .models import Ref, canonical, identifier

_DELIVERIES = """CREATE TABLE IF NOT EXISTS memory_deliveries (
 scope TEXT NOT NULL, delivery TEXT NOT NULL, receiver TEXT NOT NULL, refs TEXT NOT NULL,
 PRIMARY KEY(scope,delivery))"""
_EVENTS = """CREATE TABLE IF NOT EXISTS memory_feedback_events (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, delivery TEXT NOT NULL,
 item_id TEXT NOT NULL, stage TEXT NOT NULL, source TEXT NOT NULL,
 observation TEXT, outcome TEXT, UNIQUE(scope,delivery,item_id,stage),
 UNIQUE(scope,item_id,stage,observation))"""


def record_feedback(store, scope, lease, stage, *, delivery, refs, receiver=None, observation=None, result=None,
                    route=None, retrieval_query=None):
    """One actual delivery can lead to independently evidenced use and result for each note."""
    identifier(delivery)
    if stage != 'delivered' and (route is not None or retrieval_query is not None):
        raise InvalidRequest('Record the actual retrieval route at delivery.')
    if (not isinstance(refs, (tuple, list)) or not 1 <= len(refs) <= MAX_NOTES
            or any(not isinstance(h, str) for h in refs) or len(set(refs)) != len(refs)):
        raise InvalidRequest('Provide distinct compact references from one actual delivery.')
    item_ids = sorted(_item_id(h) for h in refs)
    if stage == 'delivered':
        identifier(receiver)
        if observation is not None or result is not None:
            raise InvalidRequest('Delivery records only the receiving session and the actual refs sent.')
    elif stage in ('used', 'outcome'):
        if len(refs) != 1 or not isinstance(observation, Ref) or receiver is not None:
            raise InvalidRequest('Use or outcome needs one delivered reference and exact observation coordinates.')
        if (stage == 'used' and result is not None) or (stage == 'outcome' and result not in ('success','failure')):
            raise InvalidRequest('Only an attributed outcome records success or failure.')
    else:
        raise InvalidRequest('Choose delivered, used, or outcome.')
    recorded = False
    with store.transaction():
        store._lease(scope, lease)
        store.db.execute(_DELIVERIES)
        store.db.execute(_EVENTS)
        head = store.db.execute('SELECT receiver,refs FROM memory_deliveries WHERE scope=? AND delivery=?',
                                (scope.key, delivery)).fetchone()
        if stage == 'delivered':
            from .outcome_retrieval import bind_route
            store.session(scope, receiver)
            bind_route(store.db, scope, delivery, route, retrieval_query, existing=head is not None)
            signature = canonical(item_ids)
            if head:
                if head['receiver'] != receiver or head['refs'] != signature:
                    raise Conflict('The delivery ID already identifies a different set or receiver.')
            else:
                _, eligible = _eligible(store, scope)
                for key in item_ids:
                    if key not in eligible:
                        raise NotFound('A delivered version is no longer available in this scope.')
                    _recheck(store, scope, eligible[key])
                store.db.execute('INSERT INTO memory_deliveries VALUES(?,?,?,?)', (scope.key, delivery, receiver, signature))
                for key in item_ids:
                    store.db.execute("""INSERT INTO memory_feedback_events
                        (scope,delivery,item_id,stage,source) VALUES(?,?,?,?,?)""",
                        (scope.key, delivery, key, stage, canonical(eligible[key]['source'])))
                recorded = True
        else:
            key = item_ids[0]
            if not head or key not in json.loads(head['refs']):
                raise Conflict('This version was not part of the recorded delivery.')
            # Normalize open-ended and exact-size references to the same observation,
            # including on retry after this immutable artifact expires.
            meta = store.db.execute('SELECT size FROM artifacts WHERE scope=? AND name=? AND revision=?',
                                    (scope.key, observation.name, observation.revision)).fetchone()
            if not meta:
                raise NotFound('Unknown observation in this task.')
            end = observation.end if observation.end is not None else meta[0]
            normalized = Ref(observation.name, observation.revision, observation.start, end)
            proof = canonical(asdict(normalized))
            existing = store.db.execute("""SELECT observation,outcome FROM memory_feedback_events
                WHERE scope=? AND delivery=? AND item_id=? AND stage=?""",
                (scope.key, delivery, key, stage)).fetchone()
            if existing:
                if (existing['observation'], existing['outcome']) != (proof, result):
                    raise Conflict('A prior observation binds this delivery, version and stage.')
            else:
                prior_stage = 'delivered' if stage == 'used' else 'used'
                prior = store.db.execute("""SELECT source FROM memory_feedback_events
                    WHERE scope=? AND delivery=? AND item_id=? AND stage=?""",
                    (scope.key, delivery, key, prior_stage)).fetchone()
                if not prior:
                    raise Conflict('Record actual use before attributing an outcome to this version.')
                if store.db.execute("""SELECT 1 FROM memory_feedback_events
                    WHERE scope=? AND item_id=? AND stage=? AND observation=?""",
                    (scope.key, key, stage, proof)).fetchone():
                    raise Conflict('This observation already counts toward this version in a different delivery.')
                original = Ref(**json.loads(prior['source']))
                if ((original.name, original.revision) == (normalized.name, normalized.revision)
                        and max(original.start, normalized.start) < min(original.end, normalized.end)):
                    raise InvalidRequest('The original instruction itself cannot show that the receiver used it.')
                if not store.get(scope, normalized).content:
                    raise InvalidRequest('An observation must refer to nonempty task evidence.')
                store.db.execute("""INSERT INTO memory_feedback_events
                    (scope,delivery,item_id,stage,source,observation,outcome) VALUES(?,?,?,?,?,?,?)""",
                    (scope.key, delivery, key, stage, prior['source'], proof, result))
                recorded = True
    return {'delivery': delivery, 'stage': stage, 'recorded': recorded}


def feedback_report(store, scope, lease, handle):
    """Audit version-specific counts; advice has no effect on the authoritative state or ranking."""
    key = _item_id(handle)
    with store.read_transaction():
        store._lease(scope, lease, frozen_ok=True)
        state = store.db.execute('SELECT status FROM task_state_items WHERE scope=? AND id=?', (scope.key,key)).fetchone()
        if not state:
            raise NotFound('Unknown task-state version in this scope.')
        counts = {'delivered': 0, 'used': 0, 'successful': 0, 'failed': 0}
        recent = []
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_feedback_events'").fetchone():
            for row in store.db.execute("""SELECT stage,outcome,count(*) AS n FROM memory_feedback_events
                    WHERE scope=? AND item_id=? GROUP BY stage,outcome""", (scope.key,key)):
                field = {'success': 'successful','failure':'failed'}.get(row['outcome'],row['stage'])
                counts[field] = row['n']
            recent = [{'delivery':r['delivery'],'result':r['outcome'],'observation':json.loads(r['observation'])}
                      for r in store.db.execute("""SELECT delivery,outcome,observation FROM memory_feedback_events
                    WHERE scope=? AND item_id=? AND stage='outcome' ORDER BY seq DESC LIMIT 3""", (scope.key,key))]
        return {'ref': handle, 'note_status': state['status'], **counts,
                'unconfirmed_use': counts['delivered'] - counts['used'],
                'unobserved_outcome': counts['used'] - counts['successful'] - counts['failed'],
                'recent_outcomes': recent,
                'review_recommended': [row['result'] for row in recent] == ['failure'] * 3,
                'review_rule': 'three_latest_attributed_outcomes_failed; advisory_only'}
