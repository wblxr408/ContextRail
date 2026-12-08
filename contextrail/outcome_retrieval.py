"""Task-bound feedback weights and explicit grants for reading the source evidence bank."""
from dataclasses import replace
import re

from .errors import AccessDenied, InvalidRequest

_ROUTES = """CREATE TABLE IF NOT EXISTS memory_delivery_routes (
    scope TEXT, delivery TEXT, route TEXT NOT NULL, family TEXT NOT NULL, PRIMARY KEY(scope,delivery))"""
_UTILITY = """CREATE TABLE IF NOT EXISTS memory_item_utility (
    scope TEXT, item_id TEXT, reward REAL NOT NULL, trials INTEGER NOT NULL,
    PRIMARY KEY(scope,item_id))"""
_GRANTS = """CREATE TABLE IF NOT EXISTS memory_read_grants (
    scope TEXT, target TEXT, PRIMARY KEY(scope,target))"""


def exists(db, table):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def set_share(store, scope, lease, target_task, action):
    target = replace(scope, task=target_task)
    if target == scope or action not in ('grant','revoke'):
        raise InvalidRequest('Choose a different task and grant or revoke.')
    with store.transaction():
        store._lease(scope, lease)
        store.task(target)
        store.db.execute(_GRANTS)
        if action == 'grant':
            delta = store.db.execute('INSERT OR IGNORE INTO memory_read_grants VALUES(?,?)',(scope.key,target.key))
        else:
            delta = store.db.execute('DELETE FROM memory_read_grants WHERE scope=? AND target=?',(scope.key,target.key))
        return {'source_task':scope.task,'target_task':target.task,'action':action,'changed':bool(delta.rowcount)}


def read_scope(store, target, session, source_task):
    """Call inside each read snapshot, including after any external ranking call."""
    reader = store.session(target, session)
    if source_task is None:
        return target
    source = replace(target, task=source_task)
    if not exists(store.db, 'memory_read_grants') or not store.db.execute(
            'SELECT 1 FROM memory_read_grants WHERE scope=? AND target=?',(source.key,target.key)).fetchone():
        raise AccessDenied('The source task has not granted this task memory access.')
    store.permit_target(source, reader)
    return source


def query_family(query):
    if query is None:
        return 'all'
    if not isinstance(query,str) or not query.strip() or len(query)>512:
        raise InvalidRequest('Provide a nonempty retrieval query of up to 512 characters.')
    if re.search(r'(?i)\b[a-z]+[-_.]?\d+|\d+[._-]\d+',query):
        return 'identifier'
    return 'text'


def bind_route(db, scope, delivery, route, query, existing):
    from .errors import Conflict
    if route not in (None,'lexical','semantic'):
        raise InvalidRequest('Choose the route used for this delivery.')
    if query is not None and route is None:
        raise InvalidRequest('Query family attribution needs a recorded retrieval route.')
    family = query_family(query)
    db.execute(_ROUTES)
    if existing:
        prior = db.execute('SELECT route,family FROM memory_delivery_routes WHERE scope=? AND delivery=?',
                           (scope.key,delivery)).fetchone()
        if (tuple(prior) if prior else (None,'all')) != (route,family):
            raise Conflict('A delivered set already has its recorded route.')
    elif route:
        db.execute('INSERT INTO memory_delivery_routes VALUES(?,?,?,?)',(scope.key,delivery,route,family))


def refresh_utility(db, scope):
    db.execute(_UTILITY)
    db.execute('DELETE FROM memory_item_utility WHERE scope=?',(scope.key,))
    if exists(db,'memory_feedback_events'):
        db.execute("""INSERT INTO memory_item_utility
            WITH outcomes AS (
                SELECT e.scope,e.delivery,e.item_id,CASE WHEN outcome='success' THEN 1 ELSE -1 END AS reward
                FROM memory_feedback_events e JOIN memory_source_lines m USING(scope,item_id)
                WHERE e.scope=? AND e.stage='outcome'
            ), credits AS (
                SELECT scope,item_id,reward,1 AS trials FROM outcomes
                UNION ALL
                SELECT u.scope,u.item_id,0.25*AVG(o.reward),1
                FROM memory_feedback_events u JOIN outcomes o USING(scope,delivery)
                JOIN memory_source_lines m ON m.scope=u.scope AND m.item_id=u.item_id
                WHERE u.stage='used' AND NOT EXISTS (
                    SELECT 1 FROM outcomes direct WHERE direct.scope=u.scope AND direct.delivery=u.delivery
                    AND direct.item_id=u.item_id)
                GROUP BY u.scope,u.delivery,u.item_id
            ) SELECT scope,item_id,SUM(reward),SUM(trials) FROM credits GROUP BY scope,item_id""",(scope.key,))


def weights(db, scope, query):
    utility = {}
    if exists(db,'memory_item_utility'):
        utility = {item: reward / (2 + trials) for item,reward,trials in db.execute(
            'SELECT item_id,reward,trials FROM memory_item_utility WHERE scope=?',(scope.key,))}
    routes = {'lexical':1.0, 'semantic':1.0}
    if exists(db,'memory_delivery_routes'):
        for route, successes, trials in db.execute("""SELECT route,SUM(reward),count(*) FROM
            (SELECT route,delivery,AVG(outcome='success') AS reward
             FROM memory_delivery_routes JOIN memory_feedback_events USING(scope,delivery)
             WHERE scope=? AND stage='outcome' AND family IN ('all',?) GROUP BY route,delivery)
            GROUP BY route""",(scope.key,query_family(query))):
            routes[route] = 2 * (1 + successes) / (2 + trials)
    return utility, routes


def score(lexical, semantic, item, utility, routes):
    # Both routes are normalized to [0,1]. No observation can admit an unmatched note.
    lexical *= routes['lexical']
    semantic *= routes['semantic']
    relevance = lexical + semantic
    leading = 'lexical' if lexical >= semantic else 'semantic'
    if relevance == 0:
        return 0, leading
    return max(1, round(10000 * relevance * (1 + 0.25 * utility.get(item, 0)))), leading
