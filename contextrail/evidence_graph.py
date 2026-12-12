"""Versioned multi-source evidence pages and task-local, two-hop retrieval."""
from collections import deque
from dataclasses import asdict
import json

from .errors import BudgetExceeded, Conflict, InvalidRequest, Unavailable
from .models import Ref, canonical, identifier, integer, unicode_text
from .retrieval import _terms

MAX_PAGES, MAX_PARTS, MAX_LINKS, MAX_BYTES = 256, 16, 16, 65536
MAX_SOURCE, MAX_PAGE_TEXT = 1048576, 32768
ROLES = {'statement', 'condition', 'exception', 'support'}


def _size(value):
    return len(canonical(value).encode('utf8'))


def _page_id(value):
    if (not isinstance(value,str) or not 1 <= len(value) <= 80
            or any(not (c.isalnum() or c in '._-') for c in value)):
        raise InvalidRequest('Page IDs require 1..80 letters, numbers, periods, underscores or hyphens.')
    return value


def _shape(value, required, optional=()):
    if not isinstance(value,dict) or not set(required) <= value.keys() or value.keys()-set(required)-set(optional):
        raise InvalidRequest('Unexpected or missing evidence graph fields.')


def _ref(value):
    if isinstance(value,Ref):
        return value
    _shape(value,('name','revision'),('start','end'))
    return Ref(**value)


def _key(p, v):
    return f'{p}@{v}'


def _budget(n):
    integer(n,1)
    if n > MAX_BYTES:
        raise InvalidRequest('Evidence graph reads are bounded at 65536 bytes.')


def _bounded(value,budget):
    if _size(value)>budget:
        raise BudgetExceeded('The complete evidence group or result does not fit the byte budget.')
    return value


def _exists(store):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='egraph_pages'").fetchone() is not None


# This recursive reverse closure is scoped and version-pinned. UNION deduplicates
# nodes reached by different paths; optional links never invalidate their owner.
def _parents(seed, scope_expr):
    return (f"WITH RECURSIVE impacted(page,version) AS ({seed} UNION "
        "SELECT l.page,l.version FROM egraph_links l JOIN impacted i "
        "ON l.target=i.page AND l.target_version=i.version "
        f"WHERE l.scope={scope_expr} AND l.relation='requires') SELECT page,version FROM impacted")


def _schema(store):
    for sql in (
        """CREATE TABLE IF NOT EXISTS egraph_pages(scope TEXT,page TEXT,version INTEGER,title TEXT,
           terms TEXT,state TEXT,cause TEXT,PRIMARY KEY(scope,page,version))""",
        """CREATE TABLE IF NOT EXISTS egraph_heads(scope TEXT,page TEXT,version INTEGER,PRIMARY KEY(scope,page))""",
        """CREATE TABLE IF NOT EXISTS egraph_parts(scope TEXT,page TEXT,version INTEGER,ordinal INTEGER,role TEXT,
           name TEXT,revision INTEGER,start INTEGER,end INTEGER,PRIMARY KEY(scope,page,version,ordinal))""",
        """CREATE INDEX IF NOT EXISTS egraph_reverse_source ON egraph_parts(scope,name,revision,page,version)""",
        """CREATE TABLE IF NOT EXISTS egraph_links(scope TEXT,page TEXT,version INTEGER,relation TEXT,target TEXT,
           target_version INTEGER,PRIMARY KEY(scope,page,version,target))""",
        """CREATE INDEX IF NOT EXISTS egraph_reverse_page ON egraph_links(scope,target,target_version,relation)"""):
        store.db.execute(sql)
    install_triggers(store.db)


def install_triggers(db):
    # Install write-time maintenance only after the first owner-authored graph.
    # The trigger shares the artifact transaction (also covers put_many and redaction).
    seed = "SELECT page,version FROM egraph_parts WHERE scope=OLD.scope AND name=OLD.name AND revision=OLD.revision"
    for name,event,when,reason in (
        ('head','UPDATE OF revision ON heads','NEW.revision != OLD.revision','source_revised'),
        ('invalid','UPDATE OF invalidated ON artifacts','NEW.invalidated=1 AND OLD.invalidated=0','source_invalidated')):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS egraph_{name}_change AFTER {event} WHEN {when}
            BEGIN UPDATE egraph_pages SET state='needs_review',terms='[]',cause='{reason}'
            WHERE scope=OLD.scope AND state='active' AND (page,version) IN ({_parents(seed,'OLD.scope')}); END""")


def _mark_parents(store,scope,page,version,reason):
    closure=_parents("SELECT :page,:version",":scope")
    store.db.execute(f"""UPDATE egraph_pages SET state='needs_review',terms='[]',cause=:reason WHERE scope=:scope
        AND state='active' AND (page,version) IN ({closure})""",
        {'scope':scope.key,'page':page,'version':version,'reason':reason})


def _catalog(store,scope,*,with_terms=False):
    if not _exists(store):
        return {},{}
    fields="p.page,p.version,p.title,p.terms" if with_terms else "p.page,p.version,p.title"
    records=store.db.execute(f"""SELECT {fields},(SELECT sum(x.end-x.start) FROM egraph_parts x
          WHERE x.scope=p.scope AND x.page=p.page AND x.version=p.version) AS quote_bytes
        FROM egraph_heads h JOIN egraph_pages p USING(scope,page,version)
        WHERE h.scope=? AND p.state='active' AND NOT EXISTS(
          SELECT 1 FROM egraph_parts m LEFT JOIN heads ah ON ah.scope=m.scope AND ah.name=m.name
          LEFT JOIN artifacts a ON a.scope=m.scope AND a.name=m.name AND a.revision=m.revision
          WHERE m.scope=p.scope AND m.page=p.page AND m.version=p.version AND
          (ah.revision IS NULL OR ah.revision<>m.revision OR a.revision IS NULL OR a.invalidated<>0
          OR (a.expires IS NOT NULL AND a.expires<=?)))""", (scope.key,store.clock()))
    active={(r['page'],r['version']):dict(r) for r in records}
    edges={k:[] for k in active}
    for r in store.db.execute("""SELECT l.* FROM egraph_links l JOIN egraph_heads h USING(scope,page,version)
        WHERE l.scope=? ORDER BY l.target,l.target_version""",(scope.key,)):
        k=(r['page'],r['version'])
        if k in edges:
            edges[k].append((r['relation'],(r['target'],r['target_version'])))
    return active,edges


def _closure(root,active,edges):
    seen=set()
    todo=[root]
    order=[]
    while todo:
        k=todo.pop()
        if k in seen:
            continue
        if k not in active:
            return None
        seen.add(k)
        order.append(k)
        todo.extend(t for rel,t in reversed(edges[k]) if rel=='requires')
    return order


def _verified_span(store,scope,value):
    ref=_ref(value)
    current=store.db.execute("""SELECT a.size FROM heads h JOIN artifacts a USING(scope,name,revision)
        WHERE h.scope=? AND h.name=? AND h.revision=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)""",
        (scope.key,ref.name,ref.revision,store.clock())).fetchone()
    if current is None:
        raise Unavailable('Graph publication requires current readable evidence in the same task.')
    if current[0]>MAX_SOURCE:
        raise InvalidRequest('Each indexed source must be at most 1 MiB.')
    data=store.get(scope,Ref(ref.name,ref.revision)).content
    end=ref.end if ref.end is not None else len(data)
    if (end<=ref.start or end>len(data) or (ref.start and data[ref.start-1:ref.start]!=b'\n')
            or (end<len(data) and data[end-1:end]!=b'\n' and data[end:end+1]!=b'\n' and data[end:end+2]!=b'\r\n')
            or (end<len(data) and data[end-1:end+1]==b'\r\n')):
        raise InvalidRequest('Use whole lines or consecutive whole lines from the original source.')
    try:
        text=data[ref.start:end].decode('utf8')
    except UnicodeError:
        raise InvalidRequest('Evidence must be valid UTF-8 text.') from None
    if not text.strip():
        raise InvalidRequest('An evidence part cannot be empty.')
    return Ref(ref.name,ref.revision,ref.start,end),text


def publish(store,scope,lease,*,page,title,parts,expected_version,links=()):
    """Publish one complete host-declared page version and its immutable outgoing links."""
    _page_id(page)
    identifier(title)
    integer(expected_version)
    if (not isinstance(parts,(list,tuple)) or not 1<=len(parts)<=MAX_PARTS
            or not isinstance(links,(list,tuple)) or len(links)>MAX_LINKS):
        raise InvalidRequest('A page requires 1..16 source parts and at most 16 links.')
    with store.transaction():
        store._lease(scope,lease)
        _schema(store)
        current=store.db.execute('SELECT version FROM egraph_heads WHERE scope=? AND page=?',(scope.key,page)).fetchone()
        if expected_version!=(current[0] if current else 0):
            raise Conflict('Page version changed. Read the current page and retry deliberately.')
        if not current and store.db.execute('SELECT COUNT(*) FROM egraph_heads WHERE scope=?',(scope.key,)).fetchone()[0]>=MAX_PAGES:
            raise InvalidRequest('Task graph is limited to 256 distinct logical pages.')
        checked=[]
        size=0
        for part in parts:
            _shape(part,('role','source'))
            if not isinstance(part['role'],str) or part['role'] not in ROLES:
                raise InvalidRequest('Unsupported evidence role.')
            ref,text=_verified_span(store,scope,part['source'])
            size+=len(text.encode('utf8'))
            if size>MAX_PAGE_TEXT:
                raise InvalidRequest('Combined evidence spans exceed 32 KiB.')
            if any(r.name==ref.name and r.revision==ref.revision and max(r.start,ref.start)<min(r.end,ref.end) for _,r,_ in checked):
                raise InvalidRequest('Evidence parts within one page must have nonoverlapping ranges.')
            checked.append((part['role'],ref,text))
        if not any(role=='statement' for role,_,_ in checked):
            raise InvalidRequest('A page needs at least one statement.')
        normalized=[]
        targets=set()
        active,edges=_catalog(store,scope) if links else ({},{})
        for link in links:
            _shape(link,('relation','page','version'))
            target=_page_id(link['page'])
            integer(link['version'],1)
            if link['relation'] not in ('requires','related') or target==page or target in targets:
                raise InvalidRequest('Use distinct, explicitly typed links to other pages.')
            k=(target,link['version'])
            closure=_closure(k,active,edges)
            if closure is None:
                raise Unavailable('The linked page or required support is unavailable in this task.')
            # Publishing this replacement retires the previous revision of the same page.
            if current and any(p==page for p,_ in closure):
                raise Conflict('The proposed link depends on the very version being retired.')
            targets.add(target)
            normalized.append((link['relation'],*k))
        if current:
            _mark_parents(store,scope,page,expected_version,'required_page_revised')
            store.db.execute("UPDATE egraph_pages SET state='superseded',cause='new_page_revision' WHERE scope=? AND page=? AND version=?",
                             (scope.key,page,expected_version))
        version=expected_version+1
        terms=sorted(set(_terms(' '.join([title]+[t for _,_,t in checked]))))
        store.db.execute("INSERT INTO egraph_pages VALUES(?,?,?,?,?,'active','')",(scope.key,page,version,title,canonical(terms)))
        store.db.execute('INSERT OR REPLACE INTO egraph_heads VALUES(?,?,?)',(scope.key,page,version))
        for idx,(role,ref,_) in enumerate(checked):
            store.db.execute('INSERT INTO egraph_parts VALUES(?,?,?,?,?,?,?,?,?)',(scope.key,page,version,idx,role,ref.name,ref.revision,ref.start,ref.end))
        for rel,target,rev in normalized:
            store.db.execute('INSERT INTO egraph_links VALUES(?,?,?,?,?,?)',(scope.key,page,version,rel,target,rev))
    return {'page':page,'version':version,'parts':len(checked),'links':len(normalized)}


def withdraw(store,scope,lease,*,page,expected_version):
    _page_id(page)
    integer(expected_version,1)
    with store.transaction():
        store._lease(scope,lease)
        if not _exists(store):
            raise Unavailable('No graph page in this task.')
        row=store.db.execute("SELECT p.state,p.version FROM egraph_heads h JOIN egraph_pages p USING(scope,page,version) WHERE h.scope=? AND h.page=?",(scope.key,page)).fetchone()
        if not row or row['version']!=expected_version:
            raise Conflict('Withdrawal needs the current page version.')
        if row['state']!='withdrawn':
            _mark_parents(store,scope,page,expected_version,'required_page_withdrawn')
            store.db.execute("UPDATE egraph_pages SET state='withdrawn',terms='[]',cause='owner_withdrew' WHERE scope=? AND page=? AND version=?",(scope.key,page,expected_version))
    return {'page':page,'version':expected_version,'state':'withdrawn'}


def _body(store,scope,k,active):
    parts=[]
    originals={}
    for r in store.db.execute('SELECT * FROM egraph_parts WHERE scope=? AND page=? AND version=? ORDER BY ordinal',(scope.key,*k)):
        ref=Ref(r['name'],r['revision'],r['start'],r['end'])
        whole=(ref.name,ref.revision)
        if whole not in originals:
            originals[whole]=store.get(scope,Ref(*whole)).content
        parts.append({'role':r['role'],'source':asdict(ref),'text':originals[whole][ref.start:ref.end].decode('utf8')})
    return {'title':active[k]['title'],'parts':parts}


def read_page(store,scope,session,*,page,version,budget=8192):
    _page_id(page)
    integer(version,1)
    _budget(budget)
    with store.read_transaction():
        store.session(scope,session)
        active,edges=_catalog(store,scope)
        k=(page,version)
        members=_closure(k,active,edges)
        if members is None:
            raise Unavailable('The requested page or required support is no longer available.')
        if sum(active[m]['quote_bytes'] for m in members)>=budget:
            raise BudgetExceeded('The required evidence text alone exhausts this budget.')
        pages={_key(*m):_body(store,scope,m,active) for m in members}
        return _bounded({'root':_key(*k),'pages':pages,'trust':'historical_evidence'},budget)


def query(store,scope,session,query,*,hops=2,limit=24,budget=8192):
    unicode_text(query)
    integer(hops)
    integer(limit,1)
    _budget(budget)
    if not query.strip() or len(query)>512 or hops>2 or limit>64:
        raise InvalidRequest('Use a nonempty query up to 512 characters, 0..2 hops and 1..64 groups.')
    terms=set(_terms(query))
    if not terms:
        raise InvalidRequest('The query contains no searchable terms.')
    with store.read_transaction():
        store.session(scope,session)
        active,edges=_catalog(store,scope,with_terms=True)
        hits=[(len(terms.intersection(json.loads(r['terms']))),k) for k,r in active.items()]
        ordered=[k for score,k in sorted(hits,key=lambda t:(-t[0],t[1])) if score]
        paths={k:[k] for k in ordered}
        queue=deque(ordered)
        while queue:
            k=queue.popleft()
            if len(paths[k])-1>=hops:
                continue
            if _closure(k,active,edges) is None:
                continue
            for relation,target in edges[k]:
                if relation!='related' or target in paths or target not in active:
                    continue
                paths[target]=paths[k]+[target]
                queue.append(target)
        groups=[]
        for k,path in paths.items():
            members=_closure(k,active,edges)
            if members:
                groups.append((k,path,members))
        result={'trust':'historical_evidence','eligible_groups':len(groups),'groups':[],'pages':{}}
        _bounded(result,budget)
        cache={}
        for root,path,members in groups:
            if len(result['groups'])>=limit:
                break
            group={'root':_key(*root),'via':[_key(*m) for m in path],'members':[_key(*m) for m in members]}
            if sum(active[k]['quote_bytes'] for k in members if _key(*k) not in result['pages']) > budget-_size(result):
                continue
            additions={}
            for k in members:
                key=_key(*k)
                if key in result['pages']:
                    continue
                if key not in cache:
                    cache[key]=_body(store,scope,k,active)
                additions[key]=cache[key]
            candidate={**result,'groups':[*result['groups'],group],'pages':{**result['pages'],**additions}}
            if _size(candidate)<=budget:
                result=candidate
        return result


def backlinks(store,scope,session,*,target,offset=0,limit=20,budget=8192):
    """Read reverse dependencies without returning withdrawn original text."""
    integer(offset)
    integer(limit,1)
    _budget(budget)
    if limit>100 or not isinstance(target,dict):
        raise InvalidRequest('Provide an exact source or page version and limit up to 100.')
    source='source' in target
    if source:
        _shape(target,('source',))
        ref=_ref(target['source'])
        seed="""SELECT page,version FROM egraph_parts WHERE scope=:scope AND name=:name AND revision=:rev
            AND end>:start AND (:end IS NULL OR start<:end)"""
        args=dict(scope=scope.key,name=ref.name,rev=ref.revision,start=ref.start,end=ref.end)
    else:
        _shape(target,('page','version'))
        _page_id(target['page'])
        integer(target['version'],1)
        seed="""SELECT page,version FROM egraph_links WHERE scope=:scope AND target=:name AND target_version=:rev"""
        args=dict(scope=scope.key,name=target['page'],rev=target['version'])
    with store.read_transaction():
        store.session(scope,session)
        result={'entries':[],'total':0,'next_offset':None}
        if not _exists(store):
            if offset:
                raise InvalidRequest('Backlink offset exceeds available rows.')
            return _bounded(result,budget)
        if source:
            impacted=_parents(seed,':scope')
            base=f"""SELECT p.page,p.version,p.state,p.cause,
                CASE WHEN (p.page,p.version) IN ({seed}) THEN 'source' ELSE 'requires' END AS relation
                FROM egraph_pages p WHERE p.scope=:scope AND (p.page,p.version) IN ({impacted})"""
        else:
            base="""SELECT p.page,p.version,p.state,p.cause,l.relation FROM egraph_links l JOIN egraph_pages p USING(scope,page,version)
                WHERE l.scope=:scope AND l.target=:name AND l.target_version=:rev"""
        total=store.db.execute('SELECT COUNT(*) FROM ('+base+')',args).fetchone()[0]
        if offset>total:
            raise InvalidRequest('Backlink offset exceeds available rows.')
        active,edges=_catalog(store,scope)
        result['total']=total
        records=store.db.execute(base+' ORDER BY page,version LIMIT :limit OFFSET :offset',{**args,'offset':offset,'limit':limit})
        for r in records:
            item=dict(r)
            if item['state']=='active' and _closure((r['page'],r['version']),active,edges) is None:
                item.update(state='needs_review',cause='expired_or_missing_support')
            proposed=result['entries']+[item]
            end=offset+len(proposed)
            candidate={'entries':proposed,'total':total,'next_offset':end if end<total else None}
            if _size(candidate)>budget:
                if not result['entries']:
                    raise BudgetExceeded('A complete backlink entry does not fit.')
                break
            result=candidate
        return _bounded(result,budget)


def host_call(store,scope,session,op,data,*,epoch=None,budget=8192):
    from .models import Lease
    if op in ('publish','withdraw'):
        if epoch is None:
            raise InvalidRequest('Graph writes require the owner lease epoch.')
        if op=='publish':
            _shape(data,('page','title','parts','expected_version'),('links',))
            return publish(store,scope,Lease(session,epoch),**data)
        _shape(data,('page','expected_version'))
        return withdraw(store,scope,Lease(session,epoch),**data)
    if op=='query':
        _shape(data,('query',),('hops','limit'))
        return query(store,scope,session,budget=budget,**data)
    if op=='page':
        _shape(data,('page','version'))
        return read_page(store,scope,session,budget=budget,**data)
    if op=='backlinks':
        _shape(data,('target',),('offset','limit'))
        return backlinks(store,scope,session,budget=budget,**data)
    raise InvalidRequest('Unknown graph operation.')


def tool_definitions():
    limit={'type':'integer','minimum':1,'maximum':64}
    budget={'type':'integer','minimum':1,'maximum':65536}
    version={'type':'integer','minimum':1}
    page={'type':'string','minLength':1,'maxLength':80}
    source={'type':'object','properties':{'name':{'type':'string'},'revision':version,'start':{'type':'integer','minimum':0},
        'end':{'type':['integer','null'],'minimum':0}},'required':['name','revision'],'additionalProperties':False}
    def obj(properties,required):
        return {'type':'object','properties':properties,'required':required,'additionalProperties':False}
    return [
        {'name':'context.memory_graph','description':'Find whole scoped evidence groups and follow up to two explicit related links.',
         'input_schema':obj({'query':{'type':'string','minLength':1,'maxLength':512},'hops':{'type':'integer','minimum':0,'maximum':2},
                             'limit':limit,'budget':budget},['query'])},
        {'name':'context.memory_page','description':'Read an exact current page with all its required source spans and dependencies.',
         'input_schema':obj({'page':page,'version':version,'budget':budget},['page','version'])},
        {'name':'context.memory_backlinks','description':'Read scoped source impact or incoming page links, including review status without withdrawn text.',
         'input_schema':obj({'target':{'oneOf':[obj({'source':source},['source']),obj({'page':page,'version':version},['page','version'])]},
                             'offset':{'type':'integer','minimum':0},'limit':{'type':'integer','minimum':1,'maximum':100},'budget':budget},['target'])}]
