"""Main-session native assistance over exact original events and Rail receipts."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .claude_mem import invoke
from .errors import Conflict, InvalidRequest, RailError, Unavailable
from .models import Scope, Lease, canonical, identifier
from .native_paths import native_path
from .project_lifecycle import read_project_lifecycle
from .query_sources import QueryBinding
from .source_events import workspace_key
from .store import Store

SCHEMA = '''CREATE TABLE IF NOT EXISTS native_context_deliveries(
 scope TEXT NOT NULL,client TEXT NOT NULL,native_session TEXT NOT NULL,base_snapshot TEXT NOT NULL,
 source_event TEXT NOT NULL,source_sequence INTEGER NOT NULL,state TEXT NOT NULL,
 attempt TEXT,claim_until REAL,updated REAL NOT NULL,error TEXT,
 PRIMARY KEY(scope,client,native_session,base_snapshot,source_event));'''
EVENTS = {'PostCompact','SessionStart','PostToolUse','UserPromptSubmit','PreToolUse'}


def selected(path, client, payload, *, resident=None):
    from .native_clients import read_registry, CLIENTS
    if client not in CLIENTS or not isinstance(payload,dict) or payload.get('hook_event_name') not in EVENTS:
        raise InvalidRequest('Unsupported native assistance event.')
    identifier(payload.get('session_id'))
    if not isinstance(payload.get('cwd'),str) or not Path(payload['cwd']).is_absolute():
        raise InvalidRequest('Native assistance requires an absolute cwd.')
    if payload.get('agent_id') not in (None,payload['session_id']):
        return None,None
    cwd=native_path(payload['cwd']).resolve()
    registry = read_registry(path) if resident is None else resident.registry
    matches=[b for b in registry['bindings'] if b['client']==client and b['enabled'] and
        cwd.is_relative_to(native_path(b['workspace']).resolve())]
    if len(matches)>1:raise InvalidRequest('Native assistance requires exactly one workspace binding.')
    if not matches or not matches[0].get('context_assistance'):return None,None
    return _session_binding(matches[0],client,payload,resident)


def _session_binding(binding,client,payload,resident=None):
    query=QueryBinding.load(binding.get('query_binding'),binding['scope']['task'],binding['workspace'])
    if resident is not None:
        resident.check_query(query)
    if binding.get('native_session_binding')=='current_hook' and payload.get('agent_id') in (None,payload['session_id']):
        from dataclasses import replace
        current=(client,payload['session_id'])
        # The trusted native Hook supplies identity; never choose a latest log.
        # Static historical sources remain unchanged on disk and bounded here.
        query=replace(query,native_sessions=(current,*[p for p in query.native_sessions if p!=current][:3]))
    if (client,payload['session_id']) not in query.native_sessions and binding.get('native_session_binding')!='current_files':
        return None,None
    return binding,query


def marker(binding,client,session,operation):
    from .client_config import target
    root=Path(binding['workspace']).resolve()
    control=target(root,'.context-rail')
    key=canonical([Scope(**binding['scope']).key,client,session,binding['base_snapshot']])
    if client == 'codex':
        from datetime import datetime, timezone
        from hashlib import sha256
        # Same JSON-array key and on-disk protocol as session-marker-files.ts.
        # The marker is a hint. The transactional receipt remains authoritative.
        name = 'sha256-' + sha256(key.encode('utf-8')).hexdigest()
        directory = control / 'state/codex-compaction-pending'
        if operation == 'has' and not (directory / name).exists():
            return {'pending': False}
        path = target(control, Path('state/codex-compaction-pending') / name)
        result = {}
        if operation == 'mark':
            directory.mkdir(parents=True, exist_ok=True)
            try:
                with path.open('x', encoding='ascii') as stream:
                    stream.write(datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'))
            except FileExistsError:
                pass
        elif operation == 'take':
            try:
                path.unlink()
                result['taken'] = True
            except FileNotFoundError:
                result['taken'] = False
        return dict(result, pending=path.is_file())
    if operation=='has':
        from hashlib import sha256
        # The host key is always a JSON array (never SAFE_MARKER_KEY). Match
        # upstream session-marker-files.ts only for a negative fast path.
        # Positive/uncertain checks and all mutation still use the TS source.
        path=control/'state/codex-compaction-pending'/('sha256-'+sha256(key.encode('utf-8')).hexdigest())
        try:
            if not path.exists():return {'pending':False}
        except OSError:pass
    return invoke('compact-marker',root=str(control),session=key,operation=operation)


def compaction(query,client,session):
    if query.memory_home is None:
        raise Unavailable('Compaction recovery needs its original listener.')
    try:
        with closing(sqlite3.connect((query.memory_home/'state.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            workspace = workspace_key(query.workspace)
            if client == 'codex':
                # Keep schema discovery and the indexed read on the same listener snapshot.
                db.execute("BEGIN")
                if db.execute("""SELECT 1 FROM pragma_index_list('normalized_events')
                                 WHERE name='normalized_codex_compactions' AND partial=1""").fetchone():
                    # SQLite otherwise prefers the general index and walks every newer tool event.
                    return db.execute(
                        """SELECT event_id,sequence FROM normalized_events INDEXED BY normalized_codex_compactions
                           WHERE workspace=? AND client='codex' AND native_session=? AND event_type='context.compacted'
                           ORDER BY sequence DESC LIMIT 1""", (workspace,session)).fetchone()
            return db.execute("SELECT event_id,sequence FROM normalized_events WHERE workspace=? AND client=? AND native_session=? AND event_type='context.compacted' ORDER BY sequence DESC LIMIT 1",
                (workspace,client,session)).fetchone()
    except sqlite3.OperationalError as exc:
        # A listener writing a batch can briefly hold the database. A broken
        # source must not be mistaken for the same temporary absence forever.
        if getattr(exc,'sqlite_errorcode',0) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
            return None
        raise


def _waiting(store,scope,owner,client,session,base):
    """One notice per unresolved wait, independent of delivery receipts."""
    with store.transaction():
        store._lease(scope,owner)
        last=store.db.execute(
            """SELECT kind FROM events WHERE scope=?
               AND kind IN ('native_compact.waiting','native_compact.returned')
               AND json_extract(metadata,'$.client')=?
               AND json_extract(metadata,'$.native_session')=?
               AND (kind='native_compact.returned' OR
                    (json_extract(metadata,'$.base_snapshot')=? AND json_extract(metadata,'$.owner_epoch')=?))
               ORDER BY sequence DESC LIMIT 1""",
            (scope.key,client,session,base,owner.epoch)).fetchone()
        if last and last['kind']=='native_compact.waiting':
            return {}
        store._event(scope,'native_compact.waiting',client=client,native_session=session,
                     base_snapshot=base,owner_epoch=owner.epoch)
    return {'systemMessage':'ContextRail awaiting_original_compaction: waiting for the original event. Recovery will retry automatically.'}


def _unconfirmed(binding, scope, client, session):
    """A lost process can leave a pending receipt without its marker."""
    try:
        reader = Store.open_readonly(binding['store'])
    except Conflict:
        # Older supported stores still need the normal versioned migration.
        reader = Store(binding['store'])
    with reader:
        if not reader.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='native_context_deliveries'").fetchone():
            return None
        return reader.db.execute(
            """SELECT claim_until FROM native_context_deliveries
               WHERE scope=? AND client=? AND native_session=? AND base_snapshot=?
               AND state IN ('prepared','pending') ORDER BY source_sequence DESC LIMIT 1""",
            (scope.key, client, session, binding['base_snapshot'])).fetchone()


def _assist(binding, query, client, payload, *, optional=False):
    if binding is None or payload.get('agent_id') not in (None,payload['session_id']):
        return None if optional else {}
    event=payload['hook_event_name'];session=payload['session_id']

    def ordinary():
        if event=='PreToolUse':
            if query.memory_home and not read_project_lifecycle(query.memory_home, query.workspace)['allows_current_use']:
                return None if optional else {}
            from .file_history import hook_file_history
            from .packet_armor import defang_exfiltration_urls
            hint = hook_file_history(binding,query,client,payload)
            if isinstance(hint, dict) and isinstance(hint.get('hookSpecificOutput'), dict):
                raw_ctx = hint['hookSpecificOutput'].get('additionalContext')
                if isinstance(raw_ctx, str) and raw_ctx:
                    defanged = defang_exfiltration_urls(raw_ctx)
                    if defanged != raw_ctx:
                        hint = dict(hint)
                        hint['hookSpecificOutput'] = dict(hint['hookSpecificOutput'], additionalContext=defanged)
            return hint
        # None lets UserPromptSubmit continue its independent composition.
        return None if optional else {}

    if (client,session) not in query.native_sessions:
        # Never claim a pending recovery from an earlier workspace-wide binding.
        return ordinary()
    if not Path(binding['store']).is_file():raise Unavailable('The original Rail store is unavailable; no replacement was created.')
    scope=Scope(**binding['scope']);owner=Lease(**binding['owner'])
    trigger = event=='PostCompact' or (event=='SessionStart' and payload.get('source')=='compact')
    if not trigger and not marker(binding,client,session,'has')['pending']:
        uncertain = _unconfirmed(binding,scope,client,session)
        if not uncertain:
            return ordinary()
        if (uncertain['claim_until'] or 0)>time.time():
            # An active claim owns this delivery. Even on submit, do not fall
            # through and send a second task packet before acknowledgement.
            return {}
        marker(binding,client,session,'mark')
    with Store(binding['store']) as store:
        store.db.executescript(SCHEMA)
        if trigger:
            marked=marker(binding,client,session,'mark')
            if not marked['pending']:raise Unavailable('Compaction marker could not be persisted; no delivery was recorded.')
            with store.transaction():
                store._lease(scope,owner)
                store._event(scope,'native_compact.pending',client=client,native_session=session,base_snapshot=binding['base_snapshot'])
            if event=='PostCompact':return {'suppressOutput':True}
        source=compaction(query,client,session)
        if source is None:
            return _waiting(store,scope,owner,client,session,binding['base_snapshot'])
        source_event,source_sequence=source
        key=(scope.key,client,session,binding['base_snapshot'],source_event)
        completed=store.db.execute('SELECT state FROM native_context_deliveries WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_event=?',key).fetchone()
        if completed and completed['state']=='returned':
            return ordinary()
        attempt=uuid4().hex;now=time.time()
        with store.transaction():
            store._lease(scope,owner)
            store.db.execute("UPDATE native_context_deliveries SET state='superseded',updated=? WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_sequence<? AND state IN ('pending','prepared')",
                (now,scope.key,client,session,binding['base_snapshot'],source_sequence))
            row=store.db.execute('SELECT state,claim_until FROM native_context_deliveries WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_event=?',key).fetchone()
            if row and row['state']=='returned':return {} if not optional else None
            if row and row['state']=='prepared' and (row['claim_until'] or 0)>now:
                return {}
            store.db.execute('''INSERT INTO native_context_deliveries VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,client,native_session,base_snapshot,source_event) DO UPDATE SET
                state='prepared',attempt=excluded.attempt,claim_until=excluded.claim_until,updated=excluded.updated,error=NULL''',
                (*key,source_sequence,'prepared',attempt,now+60,now,None))
        try:
            # The DB claim survives a failed marker consume; it is not a delivery receipt.
            marker(binding,client,session,'take')
            from .native_clients import _task_context
            recovery={'source_event':source_event,'source_sequence':source_sequence,'base_snapshot':binding['base_snapshot'],
                'state':'prepared','attempt':attempt,'model_consumption':'unknown'}
            result=_task_context(binding,payload,client,{},'not_requeried_during_compaction_recovery',recovery=recovery)
            if result.get('decision')=='block':
                code=result['reason'].split(':',1)[0].replace('ContextRail ','')
                raise RequiredContextFailure(code,result['reason'])
            output=result['hookSpecificOutput'];context=json.loads(output['additionalContext'])
            if (len(canonical(result).encode('utf-8'))>binding['hook_bytes'] or
                    ((client=='claude' or getattr(binding,'inline_units',None)) and
                     len(output['additionalContext'].encode('utf-16-le'))//2>10000)):
                raise RequiredContextFailure('budget_exceeded','Compaction recovery envelope exceeds the native byte/inline budget.')
            with store.transaction():
                store._lease(scope,owner)
                current=store.db.execute('SELECT attempt FROM native_context_deliveries WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_event=?',key).fetchone()
                if current['attempt']!=attempt:raise Unavailable('Compaction claim changed before preparation finished.')
                store._event(scope,'native_compact.prepared',client=client,native_session=session,source_event=source_event,
                    attempt=attempt,base_snapshot=binding['base_snapshot'],snapshot=context['task']['snapshot'])
            return result
        except (RailError,OSError,KeyError,ValueError) as exc:
            code=exc.code if isinstance(exc,RailError) else 'storage_or_format_error'
            with store.transaction():
                store.db.execute("UPDATE native_context_deliveries SET state='pending',attempt=NULL,claim_until=NULL,error=?,updated=? WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_event=? AND attempt=?",(code,time.time(),*key,attempt))
                store._event(scope,'native_compact.failed',client=client,native_session=session,source_event=source_event,reason=code)
            marker(binding,client,session,'mark')
            return {'continue':False,'stopReason':'ContextRail '+code+': required exact recovery is unavailable.',
                'systemMessage':'Reconcile the bound source or budget, then retry; compaction remains pending.'}


class RequiredContextFailure(RailError):
    def __init__(self,code,message):
        self.code=code
        super().__init__(message)


def assist(path, client, payload, *, optional=False, resident=None):
    try:
        return _assist(*selected(path,client,payload,resident=resident),client,payload,optional=optional)
    except (RailError,OSError,sqlite3.Error) as exc:
        return _failure(payload,exc)


def submission(binding,client,payload,*,resident=None):
    """Use a single session decision for recovery, memory override and first delivery."""
    if not binding or payload.get('agent_id') not in (None,payload['session_id']):
        return None,None,None
    try:
        if not binding.get('context_assistance'):
            path = binding.get('query_binding')
            query = QueryBinding.load(path, binding['scope']['task'], binding['workspace']) if path else None
            if resident is not None:
                resident.check_query(query)
            return binding,query,None
        binding,query=_session_binding(binding,client,payload,resident)
        if binding is None or (client,payload['session_id']) not in query.native_sessions:
            return None,None,None
        return binding,query,_assist(binding,query,client,payload,optional=True)
    except (RailError,OSError,sqlite3.Error) as exc:
        return None,None,_failure(payload,exc)


def _failure(payload,exc):
    code=exc.code if isinstance(exc,RailError) else 'storage_error'
    result={'systemMessage':'ContextRail assistance '+code+': exact bound source/control could not be used.'}
    if payload.get('hook_event_name') not in {'PostCompact','PreToolUse'}:
        result['continue']=False
        result['stopReason']='ContextRail '+code+': required recovery could not be evaluated.'
    return result


def acknowledge_return(path, client, payload, result):
    """Called only after native stdout was written and flushed; not model consumption."""
    delivery = getattr(result, 'delivery', None)
    if delivery is None:
        return
    binding, prepared_sequence = delivery
    try:
        from .native_clients import read_registry, _generation
        # Ordinary submissions are workspace-bound even without assistance.
        # Attribute only output prepared by this process to that exact binding.
        if binding not in read_registry(path)['bindings'] or not Path(binding['store']).is_file():
            return
        context=json.loads(result.get('hookSpecificOutput',{}).get('additionalContext','{}'))
        if not isinstance(context,dict) or context.get('schema')!='contextrail.native-context/v1':
            return
        origin=context.get('origin',{})
        if not isinstance(origin,dict) or origin.get('native_session')!=payload.get('session_id') or origin.get('client')!=client:
            return
        receipt=context.get('recovery')
        if context.get('task',{}).get('task_id')!=binding['scope']['task']:return
        scope=Scope(**binding['scope']);owner=Lease(**binding['owner'])
        with Store(binding['store']) as store:
            with store.transaction():
                store._lease(scope,owner)
                session = payload['session_id']
                row = store.db.execute(
                    """SELECT metadata FROM events WHERE scope=? AND sequence=? AND kind='native_context.prepared'""",
                    (scope.key, prepared_sequence)).fetchone()
                if row is None:
                    return
                prepared = json.loads(row['metadata'])
                if (prepared['client'] != client or prepared['native_session'] != session
                        or prepared['base_snapshot'] != binding['base_snapshot']
                        or prepared['owner_epoch'] != owner.epoch or prepared['snapshot'] != context['task']['snapshot']):
                    return
                if receipt:
                    key=(scope.key,client,session,binding['base_snapshot'],receipt['source_event'])
                    changed=store.db.execute("UPDATE native_context_deliveries SET state='returned',claim_until=NULL,updated=? WHERE scope=? AND client=? AND native_session=? AND base_snapshot=? AND source_event=? AND state='prepared' AND attempt=?",(time.time(),*key,receipt['attempt'])).rowcount
                    if not changed:
                        return
                    store._event(scope,'native_compact.returned',client=client,native_session=session,
                        source_event=receipt['source_event'],attempt=receipt['attempt'],transport='stdout_flushed',model_consumption='unknown')
                elif (prepared['generation'] != _generation(store, scope, client, session)
                      or store.db.execute("""SELECT 1 FROM events WHERE scope=? AND kind='native_context.returned'
                            AND sequence>? AND json_extract(metadata,'$.client')=?
                            AND json_extract(metadata,'$.native_session')=?
                            AND json_extract(metadata,'$.prepared_sequence')>=? LIMIT 1""",
                            (scope.key, prepared_sequence, client, session, prepared_sequence)).fetchone()):
                    return
                store._event(scope,'native_context.returned',client=client,native_session=session,
                    snapshot=prepared['snapshot'],base_snapshot=prepared['base_snapshot'],owner_epoch=owner.epoch,
                    generation=prepared['generation'],prepared_sequence=prepared_sequence,selected_refs=prepared['selected_refs'],
                    prefix_sha256=prepared.get('prefix_sha256'),prefix_bytes=prepared.get('prefix_bytes'),
                    transport='stdout_flushed',model_consumption='unknown')
        return True
    except (OSError,ValueError,sqlite3.Error,RailError):
        # A sent context cannot be unsent. Prepared stays uncertain; never report it returned.
        return
