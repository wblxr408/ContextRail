"""Bridge-owned project visibility and explicit, local Rail operator events."""
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import json
import ntpath
from pathlib import Path
import sqlite3

from .errors import Conflict, InvalidRequest
from .models import canonical, digest, identifier, integer, unicode_text
from .native_paths import native_path
from .timeline_index import occurrence

EVENT_TYPES = ('project.completed', 'project.retired', 'project.reopened', 'workspace.missing')
INACTIVE = frozenset(('completed', 'retired'))
_STATES = INACTIVE | {'active', 'missing_observed', 'retired_candidate', 'restored'}
_KNOWLEDGE = ('knowledge_assertion_revisions', 'knowledge_quarantine_records')


def _scope(value):
    # Bridge canonical_scope folds even on a non-Windows reader. Do not
    # resolve through the live filesystem; a missing workspace is meaningful.
    if not value:
        return ''
    path = str(native_path(str(value).strip()))
    return ntpath.normpath(path).replace('\\', '/').rstrip('/').casefold()


def _matches(workspace, root):
    return bool(root) and (workspace == root or workspace.startswith(root + '/'))


def _status(source, project=None, state='active', revision=0):
    return {'schema': 'contextrail.project-lifecycle.v1', 'project_id': project,
            'state': state, 'lifecycle_revision': revision,
            'allows_current_use': state not in INACTIVE, 'source': source}


def _lookup(db, tables, workspace):
    if 'project_lifecycle_registry' not in tables:
        return _status('unavailable')
    key = _scope(workspace)
    matched = ''
    identity = None
    for table, fields in (('admission_scope_aliases', 'alias, identity'),
                          ('project_workspace_instances', 'root_path, project_id')):
        if table not in tables:
            continue
        for path, project in db.execute(f'SELECT {fields} FROM {table}'):
            root = _scope(path)
            if len(root) > len(matched) and _matches(key, root):
                matched, identity = root, project

    # A reviewed alias takes precedence over a legacy workspace spelling.
    select = 'SELECT project_id, state, lifecycle_revision FROM project_lifecycle_registry'
    best = db.execute(select + ' WHERE project_id=?', (_scope(identity) or key,)).fetchone()
    if best is None:
        columns = {r[1] for r in db.execute('PRAGMA table_info(project_lifecycle_registry)')}
        paths = [name for name in ('workspace', 'canonical_workspace', 'workspace_key') if name in columns]
        fields = ', '.join(['project_id', 'state', 'lifecycle_revision', *paths])
        for row in db.execute(f'SELECT {fields} FROM project_lifecycle_registry'):
            if identity and _scope(row['project_id']) == _scope(identity):
                best = row
                break
            for field in ('project_id', *paths):
                root = _scope(row[field])
                if len(root) > len(matched) and _matches(key, root):
                    best, matched = row, root
    if best is None:
        return _status('default_active', identity)
    state = best['state']
    if state not in _STATES:
        return _status('unavailable')
    return _status('bridge_registry', best['project_id'], state, int(best['lifecycle_revision']))


def _sequence(db, table):
    # Only fixed local identifiers enter SQL. Older append-only logs may
    # use SQLite's rowid instead of a named monotonic sequence.
    fields = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
    column = next((name for name in ('sequence', 'seq') if name in fields), 'rowid')
    return int(db.execute(f'SELECT max({column}) FROM {table}').fetchone()[0] or 0)


def _snapshot(memory_home, workspace, timeout, *, knowledge, snapshot=None):
    try:
        if snapshot is None:
            uri = (Path(memory_home) / 'state.sqlite').absolute().as_uri() + '?mode=ro'
            connection = closing(sqlite3.connect(uri, uri=True, timeout=timeout))
        else:
            connection = nullcontext(snapshot)
        with connection as db:
            if snapshot is None:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            status = _lookup(db, tables, workspace)
            revisions = tuple(_sequence(db, t) if t in tables else 0 for t in _KNOWLEDGE) if knowledge else ()
            return status, revisions
    except sqlite3.Error as exc:
        code = getattr(exc, 'sqlite_errorcode', 0) & 255
        source = 'busy' if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 'unavailable'
    except (OSError, TypeError, ValueError, IndexError):
        source = 'unavailable'
    return _status(source), (0, 0)


def read_project_lifecycle(memory_home, workspace, *, timeout=1.0):
    return _snapshot(memory_home, workspace, timeout, knowledge=False)[0]


def lifecycle_cache_token(memory_home, workspace, *, snapshot=None):
    """Use an owned read transaction for admission or open a fresh view for delivery."""
    status, revisions = _snapshot(memory_home, workspace, 0, knowledge=True, snapshot=snapshot)
    return (status['project_id'], status['state'], status['lifecycle_revision'], *revisions)


def lifecycle_event_envelope(event_type, *, project_id, workspace, expected_project_revision,
                             reason, source_kind='operator', evidence_refs=(), event_id=None,
                             occurred_at=None):
    if event_type not in EVENT_TYPES:
        raise InvalidRequest('Unsupported project lifecycle event.')
    identifier(project_id)
    identifier(source_kind)
    integer(expected_project_revision)
    if not isinstance(workspace, (str, Path)) or not str(workspace).strip():
        raise InvalidRequest('A lifecycle event requires a workspace.')
    unicode_text(reason)
    if not reason.strip() or len(reason) > 2048:
        raise InvalidRequest('Supply a lifecycle reason of 1-2048 characters.')
    if not isinstance(evidence_refs, (list, tuple)) or len(evidence_refs) > 32:
        raise InvalidRequest('Supply at most 32 evidence references.')
    for ref in evidence_refs:
        identifier(ref)
    event = {'schema': 'context.lifecycle.v1', 'type': event_type, 'project_id': project_id,
             'workspace': str(workspace), 'expected_project_revision': expected_project_revision,
             'reason': reason, 'evidence_refs': list(evidence_refs),
             'origin': {'producer': 'context-rail', 'source_kind': source_kind, 'learning_eligible': False}}
    if event_id is None:
        # A retry may run at a later wall-clock time.
        event_id = 'rail-' + digest(canonical({**event, 'workspace': _scope(workspace)}).encode())
    identifier(event_id)
    if occurred_at is None:
        occurred_at = datetime.now(timezone.utc).isoformat()
    if not isinstance(occurred_at, str) or occurrence(occurred_at)[2] != 'provided':
        raise InvalidRequest('A lifecycle event needs a zoned timestamp.')
    return {**event, 'event_id': event_id, 'occurred_at': occurred_at}


def emit_lifecycle_command(store, envelope):
    """Queue an explicit operator event in Rail only. Bridge owns application."""
    try:
        event = lifecycle_event_envelope(envelope['type'], project_id=envelope['project_id'],
            workspace=envelope['workspace'], expected_project_revision=envelope['expected_project_revision'],
            reason=envelope['reason'], source_kind=envelope['origin']['source_kind'],
            evidence_refs=envelope['evidence_refs'], event_id=envelope['event_id'], occurred_at=envelope['occurred_at'])
    except (KeyError, TypeError):
        raise InvalidRequest('Invalid lifecycle envelope.') from None
    if event != envelope or event['type'] == 'workspace.missing':
        raise InvalidRequest('Expected an explicit project lifecycle command.')
    with store.transaction():
        store.db.execute('CREATE TABLE IF NOT EXISTS lifecycle_outbox(event_id TEXT PRIMARY KEY, envelope TEXT NOT NULL)')
        previous = store.db.execute('SELECT envelope FROM lifecycle_outbox WHERE event_id=?',
                                    (event['event_id'],)).fetchone()
        if previous:
            first = json.loads(previous[0])
            if {**first, 'occurred_at': event['occurred_at']} != event:
                raise Conflict('Lifecycle event ID already identifies another command.')
            return first
        store.db.execute('INSERT INTO lifecycle_outbox(event_id,envelope) VALUES (?,?)',
                         (event['event_id'], canonical(event)))
    return event
