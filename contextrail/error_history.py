"""Source-bound attempts over the original Rail evidence/task-state owner."""
from dataclasses import asdict
from itertools import chain, islice
import json
from uuid import uuid5, NAMESPACE_URL

from .errors import InvalidRequest, Conflict, BudgetExceeded
from .models import Ref, canonical, identifier, integer
from .sanitization import sanitize_capture, require_safe_identity
from ._vendor.context_mode_errors import CATEGORIES, classify_error
from ._vendor.context_mode_scene import call_facts, result_info
from .workscene import WorkScene, ensure


TABLES=(
    'CREATE TABLE IF NOT EXISTS repair_results(scope TEXT,session TEXT,call_id TEXT,payload TEXT,PRIMARY KEY(scope,session,call_id))',
    'CREATE TABLE IF NOT EXISTS repair_cases(scope TEXT,id TEXT,session TEXT,call_id TEXT,category TEXT,payload TEXT,PRIMARY KEY(scope,id))',
    'CREATE TABLE IF NOT EXISTS repair_attempts(scope TEXT,id TEXT,case_id TEXT,session TEXT,treatment TEXT,verification TEXT,payload TEXT,PRIMARY KEY(scope,id))',
)


class ErrorHistory:
    _tables = TABLES
    ensure = WorkScene.ensure

    def __init__(self,store,scope,lease,workspace):
        self.scene=WorkScene(store,scope,lease,workspace)
        self.store,self.scope,self.lease=store,scope,lease

    def observe(self,session,call,tool,request,result,refs,*,status=None,info=None,failed_output=""):
        """Called only with original frozen/host result evidence, in its transaction."""
        from .workscene_extract import bounded
        with self.scene.tx():
            self.store._lease(self.scope,self.lease);self.ensure();db=self.store.db
            for ref in refs:self.store.get(self.scope,ref)
            facts=call_facts({'tool':tool,'arguments':request})
            command=next((v for v in facts if v['category']=='command'),{})
            paths = (v['path'] for v in facts if v['category']=='file' and isinstance(v.get('path'),str))
            if isinstance(request,dict) and isinstance(request.get('source_paths'),list):
                paths = chain(paths, (p for p in request['source_paths'] if isinstance(p,str)))
            info=info or result_info(result);details=result.get('output')
            if isinstance(details,str):
                try:details=json.loads(details)
                except (ValueError,RecursionError):details={}
            if not isinstance(details,dict):details={}
            terminal=not details.get('partial') and not details.get('timed_out')
            observed='unknown' if not terminal else 'succeeded' if info['status']=='observed' else info['status']
            if status is not None:observed=status
            safe=sanitize_capture({'request':request,'result':result},'evidence').value
            text=canonical(safe['result'])
            value={'call_id':call,'session':session,'status':observed,'exit_code':info['exit_code'],
                'command':bounded(command),'paths':list(islice(paths, 32)),'preview':text[:1024],
                'ref':asdict(refs[-1]),'sources':[asdict(r) for r in refs]}
            key=(self.scope.key,session,call)
            prior=db.execute('SELECT payload FROM repair_results WHERE scope=? AND session=? AND call_id=?',key).fetchone()
            encoded = canonical(value)
            if prior:
                if prior[0] == encoded:
                    return
                # Older Codex captures stored multi-block output as unknown.
                # Upgrade only the same frozen call, result and source revisions.
                legacy = {**value, "status":"unknown", "exit_code":None}
                if not info.get("exit_codes") or prior[0] != canonical(legacy):
                    raise Conflict("Result call identity has conflicting recovery evidence")
                db.execute("UPDATE repair_results SET payload=? WHERE scope=? AND session=? AND call_id=?",
                           (encoded, *key))
            else:
                db.execute('INSERT INTO repair_results VALUES(?,?,?,?)',(*key,encoded))
            if observed=='failed' or details.get('timed_out'):
                category='timeout' if details.get('timed_out') else classify_error((failed_output or text)[:65536],tool)
                identity=uuid5(NAMESPACE_URL,canonical([*key,'error'])).hex
                payload={**value,'id':identity,'error_category':category,'resolution':'unconfirmed'}
                db.execute('INSERT INTO repair_cases VALUES(?,?,?,?,?,?)',(self.scope.key,identity,session,call,category,canonical(payload)))
                self.scene._record('error:'+identity,'error','error:'+identity,'unconfirmed',payload,refs)
            for attempt in db.execute('SELECT id,payload FROM repair_attempts WHERE scope=? AND session=? AND verification=?',(self.scope.key,session,call)):
                self.scene._record('verification:'+attempt['id'],'repair_verification','error:'+json.loads(attempt['payload'])['case_id'],
                    'verification_passed' if observed=='succeeded' else observed,{'attempt':attempt['id'],'verification':value,'meaning':'only_this_check_result_not_proof_of_resolution'},refs,
                    reclassify_from="unknown" if prior else None)

    def attempt(self,case_id,attempt_id,text,treatment_call,verification_call,source):
        for value in (case_id,attempt_id):identifier(value)
        for value in (treatment_call,verification_call):require_safe_identity(value)
        if not isinstance(text,str) or not text.strip() or len(text)>4096:raise InvalidRequest('Describe the attempted treatment')
        with self.scene.tx():
            self.store._lease(self.scope,self.lease);self.ensure();db=self.store.db
            case=db.execute('SELECT session,call_id FROM repair_cases WHERE scope=? AND id=?',(self.scope.key,case_id)).fetchone()
            if not case:raise InvalidRequest('Select an exact existing error case')
            self.store.get(self.scope,source)
            payload=sanitize_capture({'id':attempt_id,'case_id':case_id,'text':text,'treatment_call':treatment_call,'verification_call':verification_call,'source':asdict(source)},'evidence').value
            old=db.execute('SELECT payload FROM repair_attempts WHERE scope=? AND id=?',(self.scope.key,attempt_id)).fetchone()
            if old:
                if old[0]!=canonical(payload):raise Conflict('Attempt identity was already used')
                return {'attempt':attempt_id,'replayed':True}
            if db.execute('SELECT 1 FROM repair_results WHERE scope=? AND session=? AND call_id=?',(self.scope.key,case['session'],verification_call)).fetchone():raise Conflict('Verification evidence predates its binding')
            if verification_call==case['call_id'] or treatment_call==verification_call:raise InvalidRequest('Treatment and fresh verification must be distinct calls')
            if db.execute('SELECT 1 FROM repair_attempts WHERE scope=? AND session=? AND verification=?',(self.scope.key,case['session'],verification_call)).fetchone():raise Conflict('Verification is already bound to an attempt')
            db.execute('INSERT INTO repair_attempts VALUES(?,?,?,?,?,?,?)',(self.scope.key,attempt_id,case_id,case['session'],treatment_call,verification_call,canonical(payload)))
            self.scene._record('attempt:'+attempt_id,'repair_attempt','error:'+case_id,'awaiting',payload,(source,))
            return {'attempt':attempt_id,'replayed':False}


def _attempts(db, scope, cases, offset, limit):
    ids = canonical([case["id"] for case in cases])
    attempts = {case["id"]: [] for case in cases}
    totals = dict.fromkeys(attempts, 0)
    rows = db.execute("""
        WITH ranked AS (
            SELECT rowid AS id,case_id,
                   row_number() OVER (PARTITION BY case_id ORDER BY rowid) AS pos,
                   count(*) OVER (PARTITION BY case_id) AS total
            FROM repair_attempts WHERE scope=? AND case_id IN (SELECT value FROM json_each(?))
        )
        SELECT r.case_id,r.total,a.payload,t.payload,v.payload FROM ranked r
        LEFT JOIN repair_attempts a ON a.rowid=r.id AND r.pos>? AND r.pos<=?
        LEFT JOIN repair_results t ON t.scope=a.scope AND t.session=a.session AND t.call_id=a.treatment
        LEFT JOIN repair_results v ON v.scope=a.scope AND v.session=a.session AND v.call_id=a.verification
        WHERE r.pos=1 OR a.id IS NOT NULL ORDER BY r.case_id,r.pos""",
        (scope.key, ids, offset, min(offset+limit, 2**63-1)))
    for case, count, raw, treatment, verification in rows:
        totals[case] = count
        if not raw:
            continue
        attempt = json.loads(raw)
        attempt.update(status="awaiting", treatment=json.loads(treatment) if treatment else None,
                       verification=json.loads(verification) if verification else None)
        if verification:
            state = attempt["verification"]["status"]
            attempt["status"] = "verification_passed" if state=="succeeded" else state
        attempts[case].append(attempt)
    return attempts, totals


def _related(db, scope, cases):
    # Fetch one extra row because each case excludes its own call from the 200 candidates.
    groups = {case["session"]: [] for case in cases}
    rows = db.execute("""
        SELECT r.session,r.payload FROM json_each(?) s JOIN repair_results r
          ON r.rowid IN (SELECT rowid FROM repair_results WHERE scope=? AND session=s.value
                         ORDER BY rowid DESC LIMIT 201)
        ORDER BY r.rowid DESC""", (canonical(list(groups)),scope.key))
    for session, raw in rows:
        candidate = json.loads(raw)
        groups[session].append({k:candidate[k] for k in ("command","paths","call_id","ref","status")})
    return groups


def _page(store, scope, category, case_id, offset, limit, attempt_offset, attempt_limit):
    from .projection_sources import refresh
    store._task(scope)
    db = store.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='repair_cases'").fetchone():
        return 0, []
    where, args = "scope=?", [scope.key]
    for key, value in (("category",category), ("id",case_id)):
        if value is not None:
            where += " AND "+key+"=?"
            args.append(value)
    total = db.execute("SELECT count(*) FROM repair_cases WHERE "+where,args).fetchone()[0]
    cases = db.execute("SELECT id,session,call_id,payload FROM repair_cases WHERE "+where+" ORDER BY rowid DESC LIMIT ? OFFSET ?",
                       (*args,limit,offset)).fetchall()
    if not cases:
        return total, []
    attempts, totals = _attempts(db, scope, cases, attempt_offset, attempt_limit)
    related = _related(db, scope, cases)
    values, projections = [], []
    for case in cases:
        value = json.loads(case["payload"])
        values.append(value)
        projections.append((value, value["sources"], "error"))
        selected = attempts[case["id"]]
        for attempt in selected:
            for kind in ("treatment", "verification"):
                result = attempt[kind]
                if result:
                    projections.append((result, result["sources"], "error"))
        count = totals[case["id"]]
        end = attempt_offset+len(selected)
        value.update(attempts=selected,attempt_total=count,attempt_offset=attempt_offset,
                     next_attempt_offset=end if end<count else None,related_results=[],related_scan_limit=200)
        scanned = 0
        paths = set(value["paths"])
        for candidate in related[case["session"]]:
            if candidate["call_id"] == case["call_id"]:
                continue
            scanned += 1
            if ((value["command"] and candidate["command"] == value["command"])
                    or paths.intersection(candidate["paths"])):
                value["related_results"].append({"call_id":candidate["call_id"],"ref":candidate["ref"],
                    "status":candidate["status"],"basis":"candidate_same_command_or_file_not_causal"})
            if len(value["related_results"])==8 or scanned==200:
                break
    refresh(store, scope, projections)
    return total, values


def read(store,scope,*,category=None,case_id=None,offset=0,limit=20,budget=8192,attempt_offset=0,attempt_limit=3):
    from contextlib import nullcontext
    integer(offset);integer(limit,1);integer(budget,1)
    integer(attempt_offset);integer(attempt_limit,1)
    if case_id is not None:identifier(case_id)
    if limit>100 or attempt_limit>20 or category is not None and category not in CATEGORIES:raise InvalidRequest('Invalid error history filter')
    with nullcontext() if store.db.in_transaction else store.read_transaction():
        total, page = _page(store,scope,category,case_id,offset,limit,attempt_offset,attempt_limit)
    result={'schema':'contextrail.error-history.v1','entries':[],'total':total,'offset':offset,'next_offset':None,'authority':'recorded_attempts_and_check_results_not_resolution_proof'}
    for value in page:
        result['entries'].append(value)
        result['next_offset']=offset+len(result['entries']) if offset+len(result['entries'])<total else None
        if len(canonical(result).encode())>budget:result['entries'].pop();break
    result['next_offset']=offset+len(result['entries']) if offset+len(result['entries'])<total else None
    if len(canonical(result).encode())>budget or page and not result['entries']:raise BudgetExceeded('Error history case cannot fit; increase budget')
    return result
