"""C06/C08 bounded source federation and per-reader revision-aware reuse."""
from collections import OrderedDict
from concurrent.futures import Future, wait
import copy
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from .errors import AccessDenied,BudgetExceeded,InvalidRequest,RailError,StaleSnapshot,Unavailable
from .models import canonical,digest,identifier,unicode_text
from .project_lifecycle import INACTIVE, lifecycle_cache_token
from .query_sources import QueryBinding,QueryControl,SourceFailure,ExistingMemory,connect_events,event_revision,event_candidates,events_search
from ._vendor.context_mode_unified import merge_sources

BASE_SOURCES=('task','events','memory')
SOURCES=(*BASE_SOURCES,'documents','native_memory')
_SOURCE_SLOTS = {source: threading.BoundedSemaphore(4) for source in (*SOURCES, 'known_file')}


def _start(source, operation):
    # Never enqueue stale work. A stalled filesystem cannot accumulate threads
    # or exhaust the slots reserved for a different source.
    slot = _SOURCE_SLOTS[source]
    future = Future()
    if not slot.acquire(blocking=False):
        future.set_exception(SourceFailure('source_busy'))
        return future
    def run():
        try:
            future.set_result(operation())
        except BaseException as error:
            future.set_exception(error)
        finally:
            slot.release()
    try:
        threading.Thread(target=run, daemon=True, name='rail-query-'+source).start()
    except BaseException:
        slot.release()
        raise
    return future


def run_query(steps):
    try:
        while True:
            futures, timeout = next(steps)
            wait(futures, timeout=timeout)
    except StopIteration as done:
        return done.value
    finally:
        steps.close()


async def run_query_async(steps):
    import asyncio
    try:
        while True:
            futures, timeout = next(steps)
            # Keep third-party source futures owned by the read. Closing the
            # generator cancels their actual I/O when the MCP call disconnects.
            loop = asyncio.get_running_loop()
            settled = asyncio.Event()
            def notify(_future, loop=loop, settled=settled):
                try:
                    loop.call_soon_threadsafe(settled.set)
                except RuntimeError:
                    pass  # host already closed
            for future in futures:
                future.add_done_callback(notify)
            try:
                await asyncio.wait_for(settled.wait(), timeout)
            except TimeoutError:
                pass
    except StopIteration as done:
        return done.value
    finally:
        steps.close()


def _known_file(tools, binding, alias, revision, maximum, budget):
    from .directory_sync import _read_file
    identifier(alias)
    selected = dict(binding.known_files).get(alias) if binding else None
    if selected is None:
        raise AccessDenied('File is outside the exact host binding.')
    workspace = Path(binding.workspace)
    try:
        raw, _ = _read_file(workspace / selected, workspace, min(maximum,8192))
        content = raw.decode('utf-8')
    except (InvalidRequest, UnicodeError, OSError) as exc:
        if revision is not None:
            raise StaleSnapshot('Requested file revision cannot be returned within this read.') from None
        if isinstance(exc, UnicodeError) or isinstance(exc, InvalidRequest) and str(exc)=='max_file_bytes':
            return None
        if isinstance(exc, InvalidRequest):
            raise
        raise Unavailable('The bound workspace file is unavailable.') from None
    version = digest(raw)
    if revision is not None and revision != version:
        raise StaleSnapshot('The bound file changed since the requested revision.')
    value = {'schema':'contextrail.direct-file.v1','route':'direct_file','scope_key':tools.scope.key,
             'direct_file':{'id':alias,'revision':version,'start':0,'end':len(raw),'content':content,
                            'trust':'untrusted_evidence'}}
    if len(canonical(value).encode()) <= budget:
        return value
    if revision is not None:
        raise BudgetExceeded('Direct file exceeds the complete response budget.')
    return None


class QueryState:
    def __init__(self):
        self.cache=OrderedDict();self.bytes=0;self.lock=threading.Lock();self.history=OrderedDict()
        self.handles={};self.serial=0;self.delivered=OrderedDict();self.errors=[]

    def get(self,key):
        with self.lock:
            if key not in self.cache:return None
            payload, _ = self.cache[key]
            self.cache.move_to_end(key)
        # Immutable bytes can be decoded outside the shared LRU lock.
        result = json.loads(payload)
        result['cache_hit'] = True
        return result

    def put(self,key,value):
        if key is None:return
        payload = canonical(value).encode()
        size = len(repr(key).encode()) + len(payload)
        if size>262144:return
        with self.lock:
            if key in self.cache:self.bytes-=self.cache.pop(key)[1]
            while self.cache and (self.bytes+size>1048576 or len(self.cache)>=64):self.bytes-=self.cache.popitem(last=False)[1][1]
            self.cache[key]=(payload,size);self.bytes+=size

    def handle(self,source,value):
        with self.lock:
            key=(source,value)
            if key not in self.handles:
                self.serial+=1
                if len(self.handles)>=64:self.handles.clear()
                self.handles[key]=source+'-revision-'+str(self.serial)
            return self.handles[key]


def state_for(tools):
    if not hasattr(tools,'_query_state'):tools._query_state=QueryState()
    return tools._query_state


def navigation(ref):
    return {'details':{'tool':'context.history_details','arguments':{'refs':[ref]}},
            'neighborhood':{'tool':'context.history_neighborhood','arguments':{'ref':ref}}}


def bound_sources(tools):
    value=getattr(tools,'query_binding',None)
    if isinstance(value,QueryBinding):
        if value.task!=tools.scope.task:raise InvalidRequest('Query binding belongs to another task')
        return value
    return QueryBinding.parse(value,tools.scope.task)


def confirm_memory_revision(tools, expected, deadline):
    """Recheck the scoped catalog after a model interaction under the same cancellation policy."""
    control = QueryControl(min(deadline, time.monotonic()+4))
    binding = bound_sources(tools)
    try:
        worker = _start('memory', lambda: ExistingMemory(binding,control).revision(control.deadline))
        if not worker.done():
            yield [worker], max(0, control.deadline-time.monotonic())
        if not worker.done() or control.expired():
            raise SourceFailure('memory_recheck_timed_out')
        if state_for(tools).handle('memory',repr(worker.result())) != expected:
            raise SourceFailure('memory_revision_changed')
    finally:
        control.stop()


def validate(queries,view,limits,offsets,budget,source_bytes,refresh,since,until):
    if not isinstance(queries,list) or not 1<=len(queries)<=8:raise InvalidRequest('Supply 1-8 queries')
    for query in queries:
        if not isinstance(query,str) or not query.strip() or len(query)>1024:raise InvalidRequest('Query must contain 1-1024 characters')
        unicode_text(query)
    if view not in {'relevance','timeline'} or type(refresh) is not bool:raise InvalidRequest('Invalid query view or refresh flag')
    if type(budget) is not int or not 2048<=budget<=65536 or type(source_bytes) is not int or not 2048<=source_bytes<=16384:raise InvalidRequest('Invalid complete-response or source byte budget')
    normalized={};positions={}
    for selected,default,target,max_value in ((limits,5,normalized,20),(offsets,0,positions,10000)):
        if selected is not None and (not isinstance(selected,dict) or selected.keys()-set(SOURCES)):raise InvalidRequest('Unknown source limit/offset')
        for source in SOURCES:
            value=(selected or {}).get(source,default)
            if type(value) is not int or not (1 if target is normalized else 0)<=value<=max_value:raise InvalidRequest('Invalid source limit/offset')
            target[source]=value
    if positions['memory']%normalized['memory']:raise InvalidRequest('Memory offset must be a multiple of its page limit')
    from .timeline_index import occurrence
    known=[]
    for value in (since,until):
        if value is not None:
            if not isinstance(value,str) or occurrence(value)[2]!='provided':raise InvalidRequest('Time boundaries require zoned ISO text')
            known.append(occurrence(value)[1])
    if len(known)==2 and known[0]>=known[1]:raise InvalidRequest('Invalid half-open time interval')
    return [q.strip() for q in queries],normalized,positions


def _failure(code):return {'status':'unavailable','error':{'code':code,'retryable':code!='not_configured'},'hits':[],'total':None,'cache_hit':False,'coverage':{'complete':False}}


def _bounded(value,budget,offset):
    value.update(cache_hit=False)
    value['retry_offset']=None
    while True:
        value['fetched']=len(value['hits']);value['next_offset']=offset+value['scanned_candidates'] if value['total']>offset+value['scanned_candidates'] else None
        value['budget_limited']=value['total']>offset and not value['hits']
        if len(canonical(value).encode())<=budget:return value
        if not value['hits']:raise SourceFailure('source_metadata_exceeds_budget')
        removed=value['hits'].pop();value['retry_offset']=removed['source_offset']


def task_revision(tools):
    db=tools.store.db;scope=tools.scope.key
    counts=tuple(tuple(row) for row in db.execute(
        'SELECT indexer,status,count(*),sum(spans) FROM evidence_index_state WHERE scope=? '
        'GROUP BY indexer,status ORDER BY indexer,status',(scope,)))
    live=db.execute('SELECT count(*) FROM artifacts WHERE scope=? AND invalidated=0 AND (expires IS NULL OR expires>?)',(scope,tools.store.clock())).fetchone()[0]
    fts=db.execute("SELECT count(*) FROM sqlite_master WHERE name='evidence_fts'").fetchone()[0]
    return tools.store.task(tools.scope)['version'],counts,live,fts


def task_search(tools,query,limit,offset,source_bytes):
    page=tools.store.search_indexed(tools.scope,query,limit=limit,offset=offset,budget=source_bytes,context_chars=100,window_limit=1)
    hits=[]
    for row in page['hits']:
        ref=row.get('snippet_ref',row['ref']);name=ref['name']
        manifest=name.rsplit('/',1)[0]+'/result' if name.startswith('tool-result/') and name.rsplit('/',1)[-1] in {'stdout','stderr'} else name
        event=tools.store.db.execute('SELECT entry FROM timeline_entries WHERE partition=? AND name=?',(tools.scope.key,manifest)).fetchone()
        provenance=json.loads(event[0]) if event else {}
        anchor = next(iter(row.get('windows', [{}])[0].get('matches', [])), None)
        hits.append({'origin':'task','id':name+':'+str(ref['revision'])+':'+str(ref.get('start',0)),
            'title':row.get('title',name),'preview':row['snippet'],'preview_truncated':row['snippet_truncated'],
            'text_kind':'original_utf8','_anchor':anchor['ref'] if anchor else None,
            'task':tools.scope.task,'source_session':provenance.get('native_session'),
            'version':{'kind':'artifact_revision','value':ref['revision'],'state':'available'},
            'time':{'occurred_at':provenance.get('occurred_at'),'state':provenance.get('source_time_state','missing'),'basis':'captured_source' if provenance else 'artifact_has_no_occurrence'},
            'ref':{'reader':'context.get','scope_key':tools.scope.key,**ref},'current_task_membership':True,'evidence_role':'task_evidence','source_score':row.get('score')})
    coverage = page['index']
    if page['suggestions']:
        coverage = {**coverage, 'suggestions': page['suggestions']}
    return hits,page['total'],coverage


def _fit_preview(hit, maximum):
    """Retain a UTF-8 slice around the first indexed match, with absolute offsets."""
    anchor = hit.pop('_anchor', None)
    raw = hit['preview'].encode()
    if len(raw) <= maximum:
        return len(raw)
    start = 0
    if anchor:
        match_start = anchor['start'] - hit['ref']['start']
        match_width = anchor['end'] - anchor['start']
        start = max(0, min(len(raw)-maximum, match_start - max(0,maximum-match_width)//2))
    while start < len(raw) and raw[start] & 0xc0 == 0x80:
        start += 1
    text = raw[start:start+maximum].decode('utf-8',errors='ignore')
    quoted = len(text.encode())
    hit.update(preview=text, preview_truncated=True)
    if quoted and hit['origin']=='task':
        begin = hit['ref']['start']+start
        hit['ref'] = {**hit['ref'], 'start':begin, 'end':begin+quoted}
    return quoted


def _live_task_hits(tools, pages):
    # The other sources can finish well after the task snapshot. Validate the
    # current readable revisions together just before returning any cached text.
    wanted = {(h['ref']['name'], h['ref']['revision']) for p in pages.values() for h in p['hits']}
    if not wanted:
        return
    placeholders = ','.join('(?,?)' for _ in wanted)
    args = [v for pair in wanted for v in pair]
    db = tools.store.db
    busy_timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        db.execute('PRAGMA busy_timeout=0')
        live = {tuple(row) for row in db.execute(
            f'WITH wanted(name,revision) AS (VALUES {placeholders}) '
            'SELECT a.name,a.revision FROM wanted w JOIN artifacts a USING (name,revision) '
            'JOIN heads h USING (scope,name,revision) WHERE a.scope=? AND a.invalidated=0 '
            'AND (a.expires IS NULL OR a.expires>?)', (*args,tools.scope.key,tools.store.clock()))}
    except sqlite3.Error:
        live = set()
    finally:
        db.execute(f'PRAGMA busy_timeout={busy_timeout}')
    for page in pages.values():
        retained = [h for h in page['hits'] if (h['ref']['name'],h['ref']['revision']) in live]
        if len(retained) != len(page['hits']):
            page['hits'] = retained
            page['fetched'] = len(retained)
            page['coverage'] = {**page['coverage'],'complete':False,'revision_recheck':'refresh_required'}
            page['revision'] = {**page['revision'],'confirmed':False}


def query(tools, **options):
    return run_query(query_steps(tools, **options))


def query_steps(tools,*,queries,view='relevance',limits=None,offsets=None,budget=16384,source_bytes=8192,refresh=False,since=None,until=None,
                sources=None,deadline_ms=4000,text_bytes=4096,explain=False,known_file=None,file_revision=None,_full_memory=False):
    if type(deadline_ms) is not int or not 1 <= deadline_ms <= 24000:
        raise InvalidRequest('Deadline must be 1-24000 milliseconds.')
    deadline = time.monotonic() + deadline_ms / 1000
    if type(text_bytes) is not int or not 0 <= text_bytes <= 16384 or type(explain) is not bool:
        raise InvalidRequest('Invalid text byte limit or explain flag.')
    if file_revision is not None:
        identifier(file_revision)
        if known_file is None:
            raise InvalidRequest('A file revision needs a bound file ID.')
    requested_sources={source for options in (limits,offsets) if isinstance(options,dict) for source in options}
    queries,limits,offsets=validate(queries,view,limits,offsets,budget,source_bytes,refresh,since,until)
    binding=bound_sources(tools);state=state_for(tools)
    active=list(BASE_SOURCES)
    if 'documents' in requested_sources or (binding and binding.document_imports):
        active.append('documents')
    if 'native_memory' in requested_sources or (binding and binding.native_memory_files):
        active.append('native_memory')
    if sources is not None:
        if (not isinstance(sources,list) or not sources or any(type(s) is not str or s not in SOURCES for s in sources)
                or len(set(sources)) != len(sources) or requested_sources-set(sources)):
            raise InvalidRequest('Select unique available source names; limits and offsets must refer to selected sources.')
        active = sources
    if known_file is not None:
        if view != 'relevance' or since is not None or until is not None or any(offsets.values()):
            raise InvalidRequest('A current direct file cannot satisfy historical or paginated requests.')
        direct = _start('known_file', lambda: _known_file(tools,binding,known_file,file_revision,text_bytes,budget))
        if not direct.done():
            yield [direct], max(0, deadline-time.monotonic())
        if not direct.done():
            raise Unavailable('Direct file read exceeded the request deadline.')
        try:
            value = direct.result()
        except SourceFailure as exc:
            raise Unavailable(exc.code) from None
        if value is not None:
            return value
    limits={source:limits[source] for source in active}
    offsets={source:offsets[source] for source in active}
    unique=list(dict.fromkeys(queries));request_id='query-'+uuid4().hex
    historical = view == 'timeline' or since is not None or until is not None
    # Historical events need no pre-dispatch suppression. For a single event
    # reader, take the initial lifecycle token from that same SQLite snapshot.
    event_snapshot = bool(active == ['events'] and binding and binding.memory_home and binding.native_sessions)
    lifecycle = None
    if not event_snapshot and binding and binding.memory_home:
        lifecycle = lifecycle_cache_token(binding.memory_home, binding.workspace)
    def suppressed(source):
        return (lifecycle and lifecycle[1] in INACTIVE and not historical
                and source in ('task', 'memory'))
    common_options=(view,tuple(limits.items()),tuple(offsets.items()),source_bytes,since,until,repr(binding),tools.scope.key,_full_memory)
    groups={source:{} for source in active}
    control=QueryControl(deadline)
    results_lock=threading.Lock()

    def publish(source, text, value):
        with results_lock:
            if not control.expired():
                groups[source].setdefault(text, value)

    def group(source, task_tools=None):
        nonlocal lifecycle
        db=None;memory=None;revision=None;materials=None
        full=source=='memory' and _full_memory
        adaptive_left=2
        try:
            if control.expired():
                return
            if source=='events':
                db=connect_events(binding,min(deadline,time.monotonic()+4));revision=event_revision(db,binding)
                if event_snapshot:
                    token=lifecycle_cache_token(binding.memory_home, binding.workspace, snapshot=db)
                    with results_lock:
                        if control.expired():
                            return
                        lifecycle=token
            elif source=='memory':
                memory=ExistingMemory(binding,control);revision=memory.revision(deadline)
            elif source in {'documents','native_memory'}:
                from .material_sources import DocumentsView, NativeMemoryView
                reader=DocumentsView if source=='documents' else NativeMemoryView
                materials=reader(binding,source_deadline)
                revision=materials.revision
            else:revision=task_revision(task_tools)
            options=(*common_options,lifecycle)
            if source=='events':
                event_cache = {} if refresh else {
                    text: state.get((source,canonical(revision),text,options,True)) for text in unique
                }
                pending = [text for text in unique if event_cache.get(text) is None]
                batch = None
            for text in unique:
                if control.expired():
                    break
                adaptive_allowed=source!='memory' or adaptive_left>0
                key=(source,canonical(revision),text,options,adaptive_allowed)
                if source=='events':
                    cached=event_cache.get(text)
                else:
                    cached=None if refresh or full or (materials is not None and not materials.complete) else state.get(key)
                if cached is not None:
                    cached['revision_checked_at']=time.time();publish(source,text,cached);continue
                try:
                    response_revision=revision
                    if source=='task':
                        hits,total,coverage=task_search(task_tools,text,limits[source],offsets[source],source_bytes)
                        stable=task_revision(task_tools)==revision
                    elif source=='events':
                        if batch is None:
                            def expired():
                                return control.expired() or time.monotonic()>source_deadline
                            db.set_progress_handler(expired,1000)
                            batch=event_candidates(db,binding,pending,limits[source],offsets[source],view,since,until,expired)
                        hits,total,coverage=events_search(db,binding,text,limits[source],offsets[source],view,batch=batch)
                        stable=True
                    elif materials is not None:
                        hits,total,coverage=materials.search(text,limits[source],offsets[source],source_deadline)
                        stable=materials.complete
                    else:
                        hits,total,coverage,response_revision=memory.search(
                            text,limits[source],offsets[source],deadline,adaptive_allowed=adaptive_allowed,complete=full)
                        if full and hits and response_revision!=revision:
                            raise SourceFailure('memory_revision_changed')
                        routing=coverage.get('routing',{})
                        if routing.get('model_attempted',False) is not False:
                            adaptive_left-=1
                        stable=(response_revision is not None and response_revision==revision
                                and routing.get('route') not in {'lexical_model_unavailable','lexical_adaptive_unavailable'})
                    consumed=len(hits)
                    for rank,hit in enumerate(hits):hit['source_offset']=offsets[source]+rank
                    # Memory/day precision is supplied by its owner; bounds never
                    # manufacture midnight for undated history or generic artifacts.
                    if source!='events' and (since is not None or until is not None):
                        from .timeline_index import occurrence
                        low=occurrence(since)[1] if since else None;high=occurrence(until)[1] if until else None
                        before=len(hits)
                        hits=[h for h in hits if h['time'].get('occurred_at') and (low is None or occurrence(h['time']['occurred_at'])[1]>=low) and (high is None or occurrence(h['time']['occurred_at'])[1]<high)]
                        coverage={**coverage,'time_filtered_candidates':before-len(hits),'global_time_search':False,'complete':False}
                    handle=state.handle(source,canonical(response_revision)) if response_revision is not None else None
                    value=_bounded({'status':'ok','hits':hits,'total':total,'coverage':coverage,
                        'revision':{'kind':'bound_source_revision_handle','value':handle,'portable':False,'confirmed':stable},
                        'scope':{'task':tools.scope.task if source=='task' else None,'workspace':binding.workspace if binding else None},
                        'ranking':'source_rank_only_no_cross_source_score_comparison','scanned_candidates':consumed,
                        'revision_checked_at':time.time()},budget if full else source_bytes,offsets[source])
                    publish(source,text,value)
                    if stable and not full and not control.expired():state.put(key,value)
                except SourceFailure as exc:publish(source,text,_failure(exc.code))
                except (sqlite3.Error,RailError,ValueError,TypeError,KeyError):publish(source,text,_failure('source_query_failed_or_deadline'))
        except SourceFailure as exc:
            for text in unique:publish(source,text,_failure(exc.code))
        except (sqlite3.Error,ValueError,TypeError,KeyError):
            for text in unique:publish(source,text,_failure('source_revision_unavailable'))
        finally:
            if db is not None:db.close()

    source_deadline=min(deadline,time.monotonic()+4)
    def read_task(reader):
        reader.store.db.set_progress_handler(lambda:int(control.expired()), 1000)
        try:
            group('task',reader)
        finally:
            reader.store.db.set_progress_handler(None,0)

    def task_worker(database):
        from .store import Store
        with Store.open_readonly(database, clock=tools.store.clock) as store:
            store.session(tools.scope,tools.session_id)
            read_task(SimpleNamespace(store=store,scope=tools.scope))

    workers={}
    try:
        for source in active:
            if suppressed(source):
                continue
            if source=='task':
                database=next(row['file'] for row in tools.store.db.execute('PRAGMA database_list') if row['name']=='main')
                if not database or tools.store.db.in_transaction:
                    read_task(tools)
                    continue
                workers[source]=_start(source,lambda:task_worker(database))
            else:
                workers[source]=_start(source,lambda source=source:group(source))
        while pending := [worker for worker in workers.values() if not worker.done()]:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                break
            yield pending, remaining
    finally:
        control.stop()
    with results_lock:
        for source in active:
            worker=workers.get(source)
            error=worker.exception() if worker and worker.done() else None
            code=error.code if isinstance(error,SourceFailure) else 'source_query_failed' if error else 'deadline_exceeded'
            for text in unique:
                groups[source].setdefault(text,_failure(code))
    if 'task' in groups:
        _live_task_hits(tools,groups['task'])
    options=(*common_options,lifecycle)
    if lifecycle is not None or event_snapshot:
        # A committed change while a slower source was running invalidates
        # even pages obtained from a previously valid reader cache.
        latest = lifecycle_cache_token(binding.memory_home, binding.workspace)
        changed = lifecycle is not None and latest != lifecycle
        lifecycle = latest
        for source in active:
            if suppressed(source):
                groups[source] = {text: {'status':'suppressed', 'hits':[], 'total':None,
                    'cache_hit':False, 'coverage':{'complete':False, 'project_lifecycle_state':lifecycle[1]}}
                    for text in unique}
            elif changed:
                groups[source] = {text: _failure('bridge_revision_changed') for text in unique}
    observed_errors=set()
    for source in active:
        for value in groups[source].values():
            if value['status']=='unavailable':
                code=value['error']['code']
                if (source,code) not in observed_errors:
                    state.errors.append({'source':source,'code':code,'observed_at':time.time(),'request_id':request_id})
                    observed_errors.add((source,code))
    state.errors=state.errors[-10:]
    output={'schema':'contextrail.federated-query.v1','request_id':request_id,'view':view,'queries':[],
        'scope':{'task':tools.scope.task,'reader_session':tools.session_id},
        'ranking':'reciprocal_source_rank' if view=='relevance' else 'matching_candidates_by_known_occurrence_unknown_last',
        'history_boundary':'external_sources_are_history_not_current_task_facts' if len(active)>3 else 'events_and_memory_are_history_not_current_task_facts',
        'bound_sources':{'workspace':binding.workspace if binding else None,
            'native_sessions':[{'client':c,'session':s} for c,s in binding.native_sessions] if binding else [],
            'memory_project':'main' if binding and binding.memory_home else None},
        'batch_advice':{'requested':len(queries),'unique':len(unique),'coalesced':len(queries)-len(unique),
            'suggestion':'combine_related_queries_up_to_eight; use_returned_source_offsets_or_exact_refs'},
        'continuation':'change_query_or_source_offsets; refresh_or_exact_ref_remains_available'}
    if lifecycle and lifecycle[1] in INACTIVE:
        output['project_lifecycle_state'] = lifecycle[1]
    first_positions={}
    hit_delivery_keys={}
    memory_bodies={}
    if known_file is not None:
        output['route']='federated'
    if not explain:
        for key in ('ranking','batch_advice','continuation','bound_sources'):
            del output[key]
    text_left = text_bytes
    delivery_options = (options, text_bytes, explain)
    for position,text in enumerate(queries):
        sources={source:copy.deepcopy(groups[source][text]) for source in active}
        revisions = {s: canonical(sources[s].get('revision')) for s in active}
        fingerprint=(text,delivery_options,tuple((s,sources[s]['status'],revisions[s]) for s in active))
        previous=state.history.get(fingerprint)
        duplicate=text in first_positions
        merged=merge_sources({s:sources[s]['hits'] for s in active},view)
        for hit in merged:
            delivery=(text,delivery_options,hit['origin'],hit['id'],revisions[hit['origin']])
            hit_delivery_keys[id(hit)]=delivery
            shown=sources[hit['origin']].get('cache_hit',False) and delivery in state.delivered
            hit['already_shown']=shown
            if shown or duplicate:hit.update(preview='',preview_truncated=True)
            if _full_memory and hit['origin']=='memory':
                # One batch may match the same current document on several
                # search terms. Inquiry merges the later references by ID.
                if hit['id'] in memory_bodies:
                    if hit['preview'] != memory_bodies[hit['id']]:
                        raise SourceFailure('memory_revision_changed')
                    hit['preview']=''
                else:
                    memory_bodies[hit['id']]=hit['preview']
            else:
                text_left -= _fit_preview(hit, text_left)
            if not explain:
                for key in ('source_score','source_rank','fusion_score'):
                    hit.pop(key,None)
                if hit['origin']=='task':
                    hit['title']=hit['ref']['name']
            if hit['origin'] in {'documents','native_memory'}:
                hit['navigation']={'details':{'tool':'context.material_get','arguments':{'ref':hit['ref']}}}
            elif hit['origin']!='task' or explain:
                hit['navigation']=navigation(hit['ref'])
        summaries={s:{k:v for k,v in sources[s].items() if k!='hits'} for s in active}
        if not explain:
            for summary in summaries.values():
                for key in ('ranking','scope','revision_checked_at','scanned_candidates','retry_offset'):
                    summary.pop(key,None)
        entry={'query':text,'hits':merged,'sources':summaries,'partial':any(s['status']!='ok' or s.get('coverage',{}).get('complete') is False for s in sources.values()),
            'repeat_of':previous if previous and not refresh else None,'omitted_by_response_budget':0}
        if duplicate:entry['coalesced_with']=first_positions[text];entry['repeat_of']=request_id
        else:first_positions[text]=position
        output['queries'].append(entry)
        if all(s['status']=='ok' for s in sources.values()):
            state.history[fingerprint]=request_id;state.history.move_to_end(fingerprint)
            while len(state.history)>32:state.history.popitem(last=False)

    def metrics():
        # A conservative reserve avoids self-referential exact-byte counters
        # oscillating at decimal boundaries. The outer budget uses real bytes.
        output['remaining_bytes']=0;output['response_bytes_upper_bound']=0
        upper=len(canonical(output).encode())+32
        output['response_bytes_upper_bound']=upper;output['remaining_bytes']=max(0,budget-upper)
    metrics()
    while len(canonical(output).encode())>budget:
        with_preview=[h for result in output['queries'] for h in result['hits'] if h['preview']]
        if with_preview and sum(len(result['hits']) for result in output['queries']) <= 1:
            hit=max(with_preview,key=lambda h:len(h['preview']));hit.update(preview='',preview_truncated=True)
        else:
            target=max(output['queries'],key=lambda r:len(r['hits']))
            if not target['hits']:raise BudgetExceeded('Batch query metadata exceeds the complete response budget; reduce batch size')
            target['hits'].pop();target['omitted_by_response_budget']+=1;target['partial']=True
        metrics()
    for result in output['queries']:
        for source in active:
            summary=result['sources'][source];shown=sum(h['origin']==source for h in result['hits'])
            summary['shown']=shown
            raw=groups[source][result['query']]
            displayed={h['id'] for h in result['hits'] if h['origin']==source}
            missing=[h['source_offset'] for h in raw['hits'] if h['id'] not in displayed]
            if raw.get('retry_offset') is not None:missing.append(raw['retry_offset'])
            if missing:
                summary['next_offset']=offsets[source] if source=='memory' else min(missing)
                summary['retry_with_more_budget']=True
    metrics()
    # Final fields were reserved by the actual fitting loop as well.
    while len(canonical(output).encode())>budget:
        target=max(output['queries'],key=lambda r:len(r['hits']))
        if not target['hits']:raise BudgetExceeded('Query metadata exceeds response budget')
        removed=target['hits'].pop();target['omitted_by_response_budget']+=1;target['partial']=True
        target['sources'][removed['origin']]['shown']-=1;target['sources'][removed['origin']]['next_offset']=offsets[removed['origin']]+target['sources'][removed['origin']]['shown']
        if removed['origin']=='memory':target['sources']['memory']['next_offset']=offsets['memory'];target['sources']['memory']['retry_with_more_budget']=True
        metrics()
    delivered_now=set(state.delivered)
    for result in output['queries']:
        for hit in result['hits']:
            delivery=hit_delivery_keys[id(hit)]
            if delivery in delivered_now and not refresh:hit['already_shown']=True
            if hit['preview']:
                delivered_now.add(delivery);state.delivered[delivery]=True;state.delivered.move_to_end(delivery)
    while len(state.delivered)>1024:state.delivered.popitem(last=False)
    metrics()
    return output
