"""Trusted source bindings and existing-memory adapters. No new service."""
from dataclasses import dataclass, field
from heapq import heappush, heappushpop
import importlib.util
import json
import math
from pathlib import Path
import socket
import sqlite3
import threading
import time

from .errors import InvalidRequest
from .models import identifier
from .source_events import workspace_key
from .timeline_index import occurrence,canonical
from .retrieval import _terms


class SourceFailure(Exception):
    def __init__(self,code):self.code=code


class QueryControl:
    """Own in-flight local RPC sockets and stop dispatch at one absolute deadline."""
    def __init__(self, deadline):
        self.deadline = deadline
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.sockets = set()

    def expired(self):
        return self.stopped.is_set() or time.monotonic() >= self.deadline

    def stop(self):
        with self.lock:
            self.stopped.set()
            for connection in self.sockets:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def rpc(self, module, binding, message, timeout):
        # The original broker owns authentication, framing and request execution.
        # Own this read's socket so cancellation can interrupt a stalled receive.
        end = min(self.deadline, time.monotonic() + timeout)
        while True:
            remaining = end - time.monotonic()
            if self.expired() or remaining <= 0:
                raise SourceFailure('deadline_exceeded')
            try:
                endpoint = json.loads((binding.memory_home / 'resource-endpoint.json').read_text(encoding='utf-8'))
                connection = socket.create_connection(('127.0.0.1', endpoint['port']), timeout=min(remaining, 1))
                break
            except (ConnectionRefusedError, FileNotFoundError):
                self.stopped.wait(min(.1, remaining))
        with connection:
            with self.lock:
                if self.expired():
                    raise SourceFailure('deadline_exceeded')
                self.sockets.add(connection)
            try:
                connection.settimeout(max(.001, end - time.monotonic()))
                module.send(connection, {'token':endpoint['token'], 'message':message}, module.MAX_REQUEST)
                return module.receive(connection, module.MAX_RESPONSE)
            except TimeoutError:
                # The scoped source can have a shorter deadline than the
                # aggregate query. A socket timeout consumed that budget.
                raise SourceFailure('deadline_exceeded') from None
            finally:
                with self.lock:
                    self.sockets.discard(connection)


@dataclass(frozen=True)
class QueryBinding:
    workspace:str
    task:str
    memory_home:Path|None
    native_sessions:tuple
    memory_mode:str='text'
    timeout_seconds:float=12
    snapshot:str|None=None
    document_imports:bool=False
    native_memory_files:tuple=()
    personal_profile:bool=False
    profile_exclude:tuple=()
    known_files:tuple=()

    @classmethod
    def parse(cls,value,task,workspace=None):
        if value is None:return None
        allowed={'schema','workspace','task','memory_home','native_sessions','memory_mode','timeout_seconds','snapshot',
                 'document_imports','native_memory_files','personal_profile','profile_exclude','known_files'}
        if not isinstance(value,dict) or value.keys()-allowed or value.get('schema')!=1 or value.get('task')!=task:raise InvalidRequest('Query binding must name the exact task')
        root=value.get('workspace')
        if not isinstance(root,str) or not Path(root).is_absolute():raise InvalidRequest('Query workspace must be an absolute host binding')
        root=str(Path(root).resolve())
        if workspace is not None and workspace_key(root)!=workspace_key(str(Path(workspace).resolve())):raise InvalidRequest('Query binding workspace differs from this project')
        home=value.get('memory_home')
        if home is not None and (not isinstance(home,str) or not Path(home).is_absolute()):raise InvalidRequest('Memory home must be an absolute host binding')
        sessions=value.get('native_sessions',[])
        if not isinstance(sessions,list) or len(sessions)>4:raise InvalidRequest('Bind at most four exact native sessions')
        pairs=[]
        for selected in sessions:
            if not isinstance(selected,dict) or set(selected)!={'client','session'} or selected['client'] not in {'codex','claude'}:raise InvalidRequest('Invalid native source binding')
            identifier(selected['session']);pairs.append((selected['client'],selected['session']))
        if len(set(pairs))!=len(pairs):raise InvalidRequest('Native source bindings must be unique')
        if pairs and home is None:raise InvalidRequest('Native sources require their existing memory home')
        mode=value.get('memory_mode','text');timeout=value.get('timeout_seconds',12)
        if mode not in {'text','hybrid','adaptive'} or type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=20:raise InvalidRequest('Invalid bound memory mode or timeout')
        snapshot=value.get('snapshot')
        if snapshot is not None:identifier(snapshot)
        documents=value.get('document_imports',False)
        if type(documents) is not bool or (documents and home is None):
            raise InvalidRequest('Document imports require their original memory home')
        files=value.get('native_memory_files',[])
        if not isinstance(files,list) or len(files)>8:
            raise InvalidRequest('Bind at most eight exact native memory files')
        selected_files=[]
        for item in files:
            if (not isinstance(item,dict) or set(item)!={'id','client','path'}
                    or not isinstance(item['client'],str) or item['client'] not in {'codex','claude'}
                    or not isinstance(item['path'],str) or len(item['path'])>4096
                    or not Path(item['path']).is_absolute() or Path(item['path']).suffix.casefold()!='.md'):
                raise InvalidRequest('Invalid native memory file binding')
            identifier(item['id'])
            if len(item['id'])>128:
                raise InvalidRequest('Native memory binding ID is too long')
            selected_files.append((item['id'],item['client'],Path(item['path']).resolve()))
        if (len({item[0] for item in selected_files})!=len(selected_files)
                or len({item[2] for item in selected_files})!=len(selected_files)):
            raise InvalidRequest('Native memory files and binding IDs must be unique')
        profile=value.get('personal_profile',False)
        blocked=value.get('profile_exclude',[])
        if type(profile) is not bool or (profile and home is None):
            raise InvalidRequest('Personal defaults require the original memory home')
        if (not isinstance(blocked,list) or len(blocked)>32
                or any(not isinstance(topic,str) or not topic.strip() or len(topic)>128 for topic in blocked)):
            raise InvalidRequest('Bind at most 32 exact project preference exclusions')
        files = value.get('known_files', [])
        if not isinstance(files, list) or len(files) > 32:
            raise InvalidRequest('Bind at most 32 known workspace files.')
        aliases = {}
        for item in files:
            if not isinstance(item, dict) or set(item) != {'id','path'} or not isinstance(item['path'], str):
                raise InvalidRequest('A bound file needs an ID and relative workspace path.')
            identifier(item['id'])
            relative = Path(item['path'])
            if (item['id'] in aliases or len(item['id']) > 128 or relative.anchor or '..' in relative.parts
                    or not relative.parts or len(item['path']) > 4096 or ':' in item['path']):
                raise InvalidRequest('Invalid bound workspace file.')
            aliases[item['id']] = relative
        return cls(root,task,Path(home).resolve() if home else None,tuple(pairs),mode,timeout,snapshot,
                   documents,tuple(selected_files),profile,tuple(blocked),tuple(aliases.items()))

    @classmethod
    def load(cls,path,task,workspace):
        try:
            raw=Path(path).read_bytes()
            if len(raw)>32768:raise ValueError()
            return cls.parse(json.loads(raw),task,workspace)
        except (OSError,ValueError,UnicodeError):raise InvalidRequest('Query binding is unavailable or invalid') from None


def connect_events(binding,deadline):
    if binding is None or binding.memory_home is None or not binding.native_sessions:raise SourceFailure('not_configured')
    try:
        path=binding.memory_home/'state.sqlite'
        db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=max(0,min(1,deadline-time.monotonic())))
        db.row_factory=sqlite3.Row
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        db.execute('BEGIN')
        return db
    except (OSError,sqlite3.Error):raise SourceFailure('event_source_unavailable') from None


def event_selection(binding):
    # Keep the composite key in each arm. Factoring out workspace lets SQLite
    # scan every session in the workspace even for a tiny authorized subset.
    workspace = workspace_key(binding.workspace)
    clauses=[];args=[]
    for client,session in binding.native_sessions:
        clauses.append('(n.workspace=? AND n.client=? AND n.native_session=?)')
        args.extend((workspace, client, session))
    return ('('+' OR '.join(clauses)+')' if clauses else '0'),args


def event_revision(db,binding):
    # Each binding is a unique (client, session) pair. Aggregate the disjoint
    # ranges on the scope index without SQLite's multi-index OR rowid set.
    if not binding.native_sessions:
        return 0, 0
    _,args=event_selection(binding)
    arms = ' UNION ALL '.join(
        'SELECT count(*) AS c,max(sequence) AS m FROM normalized_events '
        'WHERE workspace=? AND client=? AND native_session=?' for _ in binding.native_sessions)
    row=db.execute('SELECT sum(c),coalesce(max(m),0) FROM ('+arms+')',args).fetchone()
    return tuple(row)


def _event_rows(db, binding, selected, columns):
    where, args = event_selection(binding)
    ids = [seq for _, seq, _ in selected]
    sql = f"""SELECT n.sequence,{columns}
              FROM normalized_events n JOIN source_events s ON s.id=n.event_id
              WHERE n.sequence IN ({','.join('?' for _ in ids)}) AND {where}"""
    return db.execute(sql, [*ids, *args])


def _message_rows(db, binding, rows):
    """Fetch the bounded rank set when the shared scan exceeded its retention cap."""
    columns = """n.role,CASE WHEN n.event_type IN ('user.message','assistant.message','assistant.final')
                 THEN s.content END AS body"""
    for seq, role, body in _event_rows(db, binding, rows, columns):
        if body is not None:
            yield seq, role, json.loads(body)["final"]


def _rank_dialogue(db, binding, rows, query, batch):
    """Rerank already matched message bodies, preserving other events' positions."""
    from .session_retrieval import SessionIndex

    by_seq = batch.messages
    if by_seq is None:
        by_seq = {seq: {"role": role, "content": data["text"]}
                  for seq, role, data in _message_rows(db, binding, rows)
                  if isinstance(data, dict) and isinstance(data.get("text"), str)}
    positions, messages = [], []
    for i, (_, seq, _) in enumerate(rows):
        record = by_seq.get(seq)
        if isinstance(record, tuple):
            # Replace the raw projection in place. Overlapping result sets
            # reuse the decoded turn but recompute their own positions.
            role, raw = record
            text = json.loads(raw).get('text')
            record = {"role": role, "content": text} if isinstance(text, str) else None
            by_seq[seq] = record
        if record is not None:
            positions.append(i)
            messages.append([record])
    if len(messages) < 2:
        return False
    ranked = SessionIndex.rank_once(messages, query, limit=len(messages), turn_counts=batch.turn_counts)
    if not ranked:
        return False
    # SQL also matches substrings and JSON fields. Retain those candidates
    # in their existing order behind full-token matches so no page loses them.
    order = dict.fromkeys([*ranked, *range(len(messages))])
    ordered_rows = [rows[positions[i]] for i in order]
    for position, row in zip(positions, ordered_rows, strict=True):
        rows[position] = row
    return True


@dataclass
class _EventMatches:
    terms: tuple
    best: list = field(default_factory=list)
    total: int = 0
    size: int = 0

    def rerank(self, view):
        return view == 'relevance' and 2 <= self.total <= 256 and self.size <= 1_048_576


@dataclass
class _EventBatch:
    matches: dict
    oversized: int = 0
    turn_counts: object = None
    messages: dict | None = None


def event_candidates(db, binding, queries, limit, offset, view, since=None, until=None, expired=None):
    """Scan once. Retain only bounded keys and one shared, bounded dialogue view."""
    matches = {q: _EventMatches(tuple(t for t in _terms(q) if len(t.encode('utf-8')) <= 512)[:16])
               for q in queries}
    active = [item for item in matches.values() if item.terms]
    if not active:
        return _EventBatch(matches)
    where, args = event_selection(binding)
    relevance = view == 'relevance'
    capacity = max(offset + limit, 256 if relevance else 0)
    dated = since is not None or until is not None
    low, high = db.execute('SELECT julianday(?), julianday(?)', (since, until)).fetchone()
    stamp = "julianday(json_extract(n.metadata,'$.occurred_at'))" if dated or not relevance else 'NULL'
    size = 'length(CAST(s.content AS BLOB))+length(CAST(n.metadata AS BLOB))' if relevance else '0'
    # Keep JSON objects only. A scalar containing JSON-looking text must
    # never be interpreted as a nested message or contribute ranking tokens.
    role = """CASE WHEN n.event_type IN ('user.message','assistant.message','assistant.final')
                   AND length(CAST(s.content AS BLOB))<=1048576
                   THEN CASE WHEN json_type(s.content,'$.final')='object' THEN n.role END END""" if relevance else 'NULL'
    # Retain SQLite's JSON representation (including field names), Julian time
    # comparisons and character limit. Never parse an excluded oversized body.
    # UTF-8 byte count bounds character count. Avoid counting codepoints on
    # both branches for common small records, retaining the exact large cutoff.
    excluded = 'length(CAST(s.content AS BLOB))>4194304 AND length(s.content)>4194304'
    rows = db.execute(f"""SELECT n.sequence, {stamp}, {size}, CASE WHEN {excluded} THEN 1 ELSE 0 END,
                          CASE WHEN {excluded} THEN NULL ELSE json_extract(s.content,'$.final') END, {role}
                          FROM normalized_events n JOIN source_events s ON s.id=n.event_id WHERE {where}""", args)
    oversized = 0
    messages = {} if relevance else None
    room = 1_048_576
    for seq, at, nbytes, excluded, body, speaker in rows:
        if expired and expired():
            raise SourceFailure('deadline_exceeded')
        if excluded:
            oversized += 1
            continue
        if dated and (at is None or (since is not None and (low is None or at < low))
                      or (until is not None and (high is None or at >= high))):
            continue
        folded = str(body or '').casefold()
        for item in active:
            score = sum(term in folded for term in item.terms)
            if not score:
                continue
            item.total += 1
            item.size += nbytes
            if messages is not None and speaker is not None and seq not in messages:
                room -= nbytes
                if room < 0 or len(messages) >= 256:
                    messages = None
                else:
                    messages[seq] = (speaker, body)
            # Highest key wins. Dates sort earliest first, with missing times last.
            key = (score, seq) if relevance else (at is not None, -(at or 0), -seq)
            push = heappush if len(item.best) < capacity else heappushpop
            push(item.best, (key, seq, score))
    batch = _EventBatch(matches, oversized, messages=messages)
    if sum(item.rerank(view) for item in active) > 1:
        from .session_retrieval import TurnCounts
        batch.turn_counts = TurnCounts()
    return batch


def events_search(db,binding,query,limit,offset,view,since=None,until=None,*,batch=None):
    if batch is None:
        batch = event_candidates(db, binding, [query], limit, offset, view, since, until)
    oversized = batch.oversized
    item = batch.matches[query]
    terms, total = item.terms, item.total
    if not terms:
        raise SourceFailure('unsupported_query_terms')
    # Only fetch full event records for the page, after any bounded rerank.
    # The caller holds one read transaction across selection and page hydration.
    relevance = view == 'relevance'
    rerank = item.rerank(view)
    selected = sorted(item.best, reverse=True)
    ranking = 'matched_lexical_terms' if relevance else 'matching_events_by_occurrence'
    if rerank and _rank_dialogue(db, binding, selected, query, batch):
        ranking = 'matched_lexical_terms_with_message_reranking'
    selected = selected[offset:offset+limit]
    rows = []
    if selected:
        records = {r['sequence']:r for r in _event_rows(db,binding,selected,'n.metadata,s.content')}
        rows = [dict(records[seq], matched=score) for _, seq, score in selected]
    hits=[]
    for row in rows:
        event=json.loads(row['metadata']);content=json.loads(row['content'])['final']
        text=canonical(content)
        folded=text.casefold()
        position=min((p for term in terms if (p:=folded.find(term))>=0),default=0)
        preview=text[max(0,position-100):position+420]
        hits.append({'origin':'events','id':event['id'],'title':event['event_type'],'preview':preview,'preview_truncated':len(text)>len(preview),
            'task':None,'source_session':event['native_session'],'client':event['client'],
            'version':{'kind':'source_event_first_capture','value':event['id'],'state':'available'},
            'time':{'occurred_at':event.get('occurred_at'),'state':event.get('source_time_state','missing'),'basis':'native_event'},
            'ref':{'reader':'memory.stream_get','workspace':binding.workspace,'client':event['client'],'native_session':event['native_session'],'event_id':event['id']},
            'current_task_membership':False,'evidence_role':'historical_event','source_score':row['matched']})
    return hits,total,{'scope':'bound_workspace_and_exact_sessions','oversized_excluded':oversized,'complete':oversized==0,'ranking':ranking}


class ExistingMemory:
    def __init__(self,binding,control=None):
        self.binding=binding;self.module=None;self.control=control

    def invoke(self,name,args,kwargs,deadline):
        if self.binding is None or self.binding.memory_home is None:raise SourceFailure('not_configured')
        remaining=min(self.binding.timeout_seconds,deadline-time.monotonic())
        if remaining<=0:raise SourceFailure('deadline_exceeded')
        try:
            if self.module is None:
                spec=importlib.util.spec_from_file_location('rail_bound_memory_transport',self.binding.memory_home/'app/resource_client.py')
                self.module=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.module)
            message={'jsonrpc':'2.0','id':1,'method':'engineering/runtime','params':{'name':name,'args':args,'kwargs':kwargs}}
            response=(self.control.rpc(self.module,self.binding,message,remaining) if self.control
                      else self.module.rpc(self.binding.memory_home,message,timeout=remaining))
            if 'error' in response or response.get('result',{}).get('isError'):raise SourceFailure('existing_memory_unavailable')
            return response['result']['structuredContent']['result']
        except SourceFailure:raise
        except (TimeoutError,ConnectionError):
            raise SourceFailure('deadline_exceeded' if self.control and self.control.expired() else 'memory_deadline_or_connection') from None
        except (OSError,ValueError,KeyError,TypeError,RuntimeError):raise SourceFailure('existing_memory_unavailable') from None

    def revision(self,deadline):
        value=self.invoke('query_revision',[],{},deadline)
        if not isinstance(value,dict) or not isinstance(value.get('revision'),str):raise SourceFailure('memory_revision_unavailable')
        return value['revision']

    def search(self,query,limit,offset,deadline,*,adaptive_allowed=True,complete=False):
        mode=self.binding.memory_mode
        options={'scope':self.binding.workspace,'limit':limit,'page':offset//limit+1,
                 'mode':mode,'include_revision':True}
        if complete:
            # The bound service applies current admission and redaction. A raw
            # Markdown read cannot be substituted for that scoped source.
            options['compact']=False
        routing=None
        if mode=='adaptive' and (not adaptive_allowed or min(self.binding.timeout_seconds,deadline-time.monotonic())<2):
            options['allow_semantic']=False
        try:
            value=self.invoke('recall',[query],options,deadline)
        except SourceFailure:
            if options['mode']!='adaptive' or (self.control and self.control.expired()) or time.monotonic() >= deadline:
                raise
            options.pop('allow_semantic',None)
            value=self.invoke('recall',[query],{**options,'mode':'text'},deadline)
            routing={'route':'lexical_adaptive_unavailable','model_attempted':None}
        if not isinstance(value,dict) or not isinstance(value.get('results'),list):raise SourceFailure('invalid_memory_result')
        hits=[]
        for note in value['results'][:limit]:
            permalink=note['permalink'];identifier(permalink)
            text=note.get('excerpt')
            intact=(isinstance(text,str) and bool(text.strip()) and note.get('excerpt_complete') is True
                    and note.get('excerpt_start',0)==0 and not note.get('partial') and not note.get('truncated'))
            if complete and not intact:raise SourceFailure('memory_evidence_incomplete')
            preview=text if complete else str(text or '')[:520]
            evidence_time=note.get('time_provenance')
            if not isinstance(evidence_time,dict):evidence_time={'occurred_at':None,'state':'unknown_precision','source_date':note.get('date'),'basis':'legacy_recall_date'}
            if isinstance(note.get('recorded_at'),str):
                evidence_time={**evidence_time,'recorded_at':note['recorded_at']}
            hits.append({'origin':'memory','id':permalink,'title':str(note.get('title',''))[:160],
                'preview':preview,'preview_truncated':not intact or len(text)>len(preview),
                'task':None,'source_session':note.get('source_session'),
                'version':{'kind':'note_revision','value':None,'state':'unavailable','reason':'recall_does_not_offer_exact_historical_revision'},
                'time':evidence_time,'status':note.get('status','unknown'),
                'ref':{'reader':'basic-memory.read_note','identifier':permalink,'project':'main'},
                'current_task_membership':False,'evidence_role':'retrieved_history','source_score':note.get('score')})
            if isinstance(note.get('relations'),list) and note['relations']:
                hits[-1]['relations']=note['relations'][:5]
            if not complete and isinstance(note.get('readback'),dict):
                hits[-1]['readback']=note['readback']
        coverage={'scope':'main_workspace_and_applicable_global_history','mode':value.get('mode'),'complete':True}
        routing=routing or value.get('routing')
        if isinstance(routing,dict):
            coverage['routing']=routing
            coverage['complete']=not routing.get('semantic_limited',False)
        return hits,value.get('total',len(hits)),coverage,value.get('catalog_revision')
