"""Host-observed request accounting and durable read-side diagnostics."""
import base64
import asyncio
from dataclasses import asdict
import json
import sqlite3
import time
from uuid import uuid4

from .errors import BudgetExceeded,Conflict,InvalidRequest,RailError
from .models import Lease,Packet,Ref,canonical,digest,identifier,integer
from .policy import UsageLedger
from .inquiry_accounting import REQUEST_USAGE

SCHEMA_V10='''
ALTER TABLE request_usage ADD COLUMN observation_json TEXT;
CREATE UNIQUE INDEX request_usage_observation ON request_usage(scope,session,json_extract(observation_json,'$.id'))
 WHERE observation_json IS NOT NULL;
'''


def count(value):
    if value is not None:
        integer(value)
        if value>2**63-1:raise InvalidRequest('Measurement exceeds supported integer range')
    return value


def cache_ratio(numerator, denominator):
    """Return numerator / denominator when both are known ints and denominator > 0; else None."""
    if type(numerator) is not int or type(denominator) is not int or denominator <= 0:
        return None
    return numerator / denominator


def openai_usage(value):
    if value is None:return {k:None for k in ('input_tokens','output_tokens','cached_input_tokens','cache_write_tokens','reasoning_output_tokens')}
    if not isinstance(value,dict):raise InvalidRequest('Usage must be an object or null')
    source={**value}
    for key in ('input_tokens_details','output_tokens_details'):
        if source.get(key) is not None and not isinstance(source[key],dict):raise InvalidRequest('Invalid usage details')
    incoming=source.get('input_tokens_details') or {};outgoing=source.get('output_tokens_details') or {}
    result={'input_tokens':count(source.get('input_tokens')),'output_tokens':count(source.get('output_tokens')),
            'cached_input_tokens':count(incoming.get('cached_tokens')),'cache_write_tokens':count(incoming.get('cache_write_tokens')),
            'reasoning_output_tokens':count(outgoing.get('reasoning_tokens'))}
    for sub,total in (('cached_input_tokens','input_tokens'),('reasoning_output_tokens','output_tokens')):
        if result[sub] is not None and result[total] is not None and result[sub]>result[total]:raise InvalidRequest('Usage subset exceeds its total')
    if source.get('total_tokens') is not None:
        total=count(source['total_tokens'])
        if result['input_tokens'] is not None and result['output_tokens'] is not None and total!=result['input_tokens']+result['output_tokens']:raise InvalidRequest('Usage total is inconsistent')
    return result


def _request_row(row):
    value=dict(row);raw=value.pop('observation_json',None)
    value.pop('sort_key',None)
    value.pop('sort_source',None)
    obs=json.loads(raw) if raw else None
    value['observation']=obs
    value['transport']=obs.get('transport') if isinstance(obs,dict) else None
    value['cache_read_ratio']=cache_ratio(value.get('cached_input_units'),value.get('input_units'))
    value['cache_write_ratio']=cache_ratio(value.get('cache_write_units'),value.get('input_units'))
    return value


class HostAccounting:
    def __init__(self,store,scope,session):
        self.store,self.scope,self.session=store,scope,session
        store.session(scope,session)

    def record_request(self,packet,*,observation_id,final_request=None,components=None,reserves=None,
                       usage=None,usage_format=None,token_counter=None,counter_id=None,
                       request_id=None,run_id=None,attempt=1,latency_ms=None,timestamp=None,price_version=None,
                       request_cost=None,ttft_ms=None,tool_calls=None,retries=None,error_code=None,strategy=None,
                       model_revision=None, operation_id=None, phase=None, transport=None):
        identifier(observation_id)
        if operation_id is not None:
            identifier(operation_id)
        if phase is not None and phase not in ('task','retrieval','recovery','summary'):
            raise InvalidRequest('Unsupported request phase')
        if transport is not None:
            identifier(transport)
        if not isinstance(packet,Packet) or packet.target.session!=self.session:raise InvalidRequest('Packet must belong to the bound accounting session')
        if final_request is not None and (not isinstance(final_request,bytes) or len(final_request)>16*1024*1024):raise InvalidRequest('Final request must be at most 16 MiB serialized bytes')
        components={} if components is None else components
        if not isinstance(components,dict) or components.keys()-{'system','tools','history','working_set','other'}:raise InvalidRequest('Unsupported final request component')
        parts={};ranges=[]
        for name,span in components.items():
            if final_request is None or not isinstance(span,(tuple,list)) or len(span)!=2:raise InvalidRequest('Components require exact ranges in an observed final request')
            start,end=span;count(start);count(end)
            if start is None or end is None or end<start or end>len(final_request):raise InvalidRequest('Component range is outside the final request')
            if start!=end and any(a!=b and start<b and end>a for a,b in ranges):raise InvalidRequest('Final request component ranges overlap')
            ranges.append((start,end));parts[name]=end-start
        if reserves is not None:
            if not isinstance(reserves,dict) or reserves.keys()-{'unit','output','tool','history','safety','context_window'} or not isinstance(reserves.get('unit'),str):raise InvalidRequest('Reserves require a unit and explicit counts')
            identifier(reserves['unit'])
            for k,v in reserves.items():
                if k!='unit':count(v)
        if usage is not None and usage_format!='openai_responses':raise InvalidRequest('Declare supported usage_format for reported usage')
        counts=openai_usage(usage)
        counted=None
        if token_counter is not None:
            if not callable(token_counter) or final_request is None or not counter_id:raise InvalidRequest('A trusted counter requires final bytes and its explicit identity')
            identifier(counter_id);counted=count(token_counter(final_request))
            if counted is None:raise InvalidRequest('Token counter did not return an integer')
        elif counter_id is not None:raise InvalidRequest('Counter identity without an actual counter is unsupported')
        inputs=counts['input_tokens'] if counts['input_tokens'] is not None else counted
        observation={'id':observation_id,'schema':'contextrail.request-observation.v1','source':'trusted_host_submission',
            'final_request_bytes':len(final_request) if final_request is not None else None,
            'component_bytes':parts,'framing_or_unclassified_bytes':len(final_request)-sum(parts.values()) if final_request is not None else None,
            'packet_utf8_bytes':len(packet.body.encode()),'packet_unit':packet.unit,'packet_units':packet.units,
            'packet_inclusion':'host_declared_link_not_outbound_control','reserves':reserves,
            'input_tokens':inputs,'counted_input_tokens':counted,'counter_id':counter_id,
            'reasoning_output_tokens':counts['reasoning_output_tokens'],
            'usage_source':'openai_reported_usage' if usage is not None else 'trusted_counter' if counted is not None else 'not_observed',
            'payload_retention':'counts_only; equal_length_payload_content_is_not_verified'}
        unit='tokens' if usage is not None or counted is not None else 'unknown'
        if operation_id is not None:
            observation['operation_id'] = operation_id
        if phase is not None:
            observation['phase'] = phase
        if transport is not None:
            observation['transport'] = transport
        metadata = dict(timestamp=timestamp, price_version=price_version, request_cost=request_cost,
                        ttft_ms=ttft_ms, tool_calls=tool_calls, retries=retries, error_code=error_code,
                        strategy=strategy, model_revision=model_revision)
        expected={'unit':unit,'input_units':inputs,'output_units':counts['output_tokens'],'cached_input_units':counts['cached_input_tokens'],
                  'cache_write_units':counts['cache_write_tokens'],'latency_ms':latency_ms,'request_id':request_id,'run_id':run_id,'attempt':attempt,
                  'snapshot':packet.snapshot,'packet_sha256':packet.sha256,**metadata}
        def existing():
            row=self.store.db.execute("SELECT * FROM request_usage WHERE scope=? AND session=? AND json_extract(observation_json,'$.id')=?",(self.scope.key,self.session,observation_id)).fetchone()
            if row is None:return None
            value=_request_row(row)
            if value['observation']!=observation or any(value[k]!=v for k,v in expected.items()):raise Conflict('Observation identity already has different measurements or attribution')
            return value
        previous=existing()
        if previous is not None:return previous
        try:
            record=UsageLedger(self.store).record_request(self.scope,packet,unit=unit,input_units=inputs,output_units=counts['output_tokens'],
                cached_input_units=counts['cached_input_tokens'],cache_write_units=counts['cache_write_tokens'],latency_ms=latency_ms,
                request_id=request_id,run_id=run_id,attempt=attempt,observation=observation,**metadata)
        except Conflict:
            previous=existing()
            if previous is not None:return previous
            raise
        return _request_row(self.store.db.execute('SELECT * FROM request_usage WHERE scope=? AND id=?',(self.scope.key,record.id)).fetchone())

    def record_task_outcome(self, lease, status, *, request_attempts):
        """Close accounting with the host's final outcome and independently observed send count."""
        if status not in ('succeeded', 'failed', 'cancelled') or lease.session != self.session:
            raise InvalidRequest('An owner lease and terminal task outcome are required')
        if request_attempts is not None:
            integer(request_attempts)
        receipt = {'status': status, 'request_attempts': request_attempts}
        with self.store.transaction():
            self.store._lease(self.scope, lease)
            row = self.store.db.execute(
                "SELECT metadata FROM events WHERE scope=? AND kind='telemetry.task_outcome'",
                (self.scope.key,),
            ).fetchone()
            if row is None:
                self.store._event(self.scope, 'telemetry.task_outcome', **receipt)
            elif json.loads(row[0]) != receipt:
                raise Conflict('Task already has a different final accounting receipt')
        return receipt

    def _record_delivery(self, observation_id, arguments, result, *, item_id=None):
        """One receipt per delivered invocation, including retries of the same observation."""
        size = readback_bytes(result)
        if size is None or (not size and "excerpts" in result):
            return
        task = self.store.task(self.scope)
        # A registered reader must never acquire the owner's write authority.
        if task["owner"] != self.session or task["handoff"] is not None:
            return
        ref = Ref(**result["ref"])
        identity = canonical([self.session, observation_id, item_id]).encode()
        args = arguments
        # The Store caps canonical arguments at 4096 bytes. Long Unicode queries
        # can exceed that even though they are valid focused-read requests.
        encoded = canonical(args).encode()
        if len(encoded) > 4096:
            args = {"arguments_sha256": digest(encoded), "focused": "excerpts" in result}
        self.store.record_completed_read(
            self.scope, Lease(self.session, task["epoch"]), tool="context.get",
            args=args, ref=ref, read_id="delivery-" + digest(identity),
        )

    def call_tool(self,tools,name,arguments,*,observation_id=None,request_observation_id=None,invoke=None,started_at=None):
        if tools.scope!=self.scope or tools.session_id!=self.session:raise InvalidRequest('Tool meter scope/session differs')
        observation_id=observation_id or 'tool-'+uuid4().hex;identifier(observation_id)
        if request_observation_id is not None:identifier(request_observation_id)
        started=time.perf_counter() if started_at is None else started_at
        status='succeeded';result=None;code=None
        try:
            result=invoke() if invoke is not None else tools.call(name,arguments)
            if name == "context.get":
                self._record_delivery(observation_id, arguments, result)
            elif name == "context.batch":
                for entry in result["results"]:
                    if (entry["tool"] == "context.get" and entry["status"] == "succeeded"
                            and entry["delivery"] == "full"):
                        self._record_delivery(observation_id, entry["request"], entry["result"], item_id=entry["id"])
            return result
        except (asyncio.CancelledError, KeyboardInterrupt):
            status='cancelled';code='cancelled';raise
        except Exception as exc:
            status='failed';code=exc.code if isinstance(exc,RailError) else 'tool_failed';raise
        finally:
            returned=len(canonical(result).encode()) if result is not None and status == 'succeeded' else None
            readback = readback_bytes(result) if status == 'succeeded' and name == 'context.get' else None
            value={'measurement_id':self.session+':'+observation_id,'id':observation_id,'session':self.session,'tool':name,
                   'request_observation_id':request_observation_id,'status':status,'error_code':code,
                   'returned_bytes':returned,'readback_bytes':readback,'latency_ms':max(0,int((time.perf_counter()-started)*1000)),
                   'byte_boundary':'application_result_json_not_transport_wire_or_model_input',
                   'ref':result.get('ref') if isinstance(result,dict) and name=='context.get' else None}
            if status == 'succeeded' and name == 'context.batch' and isinstance(result, dict):
                value.update(batch_items=len(result.get('results', ())), batch_failed=result.get('failed', 0),
                             batch_omitted=result.get('omitted', 0))
                delivered = []
                for entry in result.get('results', ()):
                    if (entry.get('tool') == 'context.get' and entry.get('status') == 'succeeded'
                            and entry.get('delivery') == 'full'):
                        item = entry.get('result')
                        size = readback_bytes(item)
                        if size and isinstance(item.get('ref'), dict):
                            delivered.append({'ref': item['ref'], 'readback_bytes': size})
                value['delivered_reads'] = delivered
            try:
                # A completed or cancelled query must not wait for the default
                # 10-second write lock just to persist its transport observation.
                if name == 'context.query':
                    db = self.store.db
                    timeout = db.execute('PRAGMA busy_timeout').fetchone()[0]
                    try:
                        db.execute('PRAGMA busy_timeout=0')
                        save_tool(self.store,self.scope,value,record_repeat=True)
                    finally:
                        db.execute(f'PRAGMA busy_timeout={timeout}')
                else:
                    save_tool(self.store,self.scope,value,record_repeat=True)
            except (sqlite3.Error,RailError,OSError):
                tools._accounting_errors=(getattr(tools,'_accounting_errors',[])+[{'tool':name,'reason':'measurement_not_persisted'}])[-10:]


def readback_bytes(result):
    if not isinstance(result, dict):
        return None
    try:
        if result.get("encoding") == "utf-8" and isinstance(result.get("excerpts"), list):
            return sum(len(excerpt["text"].encode("utf-8")) for excerpt in result["excerpts"])
        content = result.get("content")
        if not isinstance(content, str):
            return None
        if result.get('encoding') == 'base64':
            return len(base64.b64decode(content, validate=True))
        if result.get('encoding') == 'utf-8':
            return len(content.encode('utf-8'))
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def save_tool(store,scope,value,*,record_repeat=False):
    # Original Store's write boundary serializes competing process receipts.
    with store.transaction():
        row=store.db.execute("SELECT 1 FROM events WHERE scope=? AND kind='telemetry.tool' AND json_extract(metadata,'$.measurement_id')=?",(scope.key,value['measurement_id'])).fetchone()
        if row is None:store._event(scope,'telemetry.tool',**value)
        elif record_repeat:store._event(scope,'telemetry.tool_retry',**value)


def record_capture(store,scope,session,result,projection):
    value={'measurement_id':session+':capture-'+uuid4().hex,'session':session,'tool':'capture-result','id':'capture-'+uuid4().hex,
           'request_observation_id':None,'status':result.status(),'error_code':None,'returned_bytes':len(canonical(projection).encode()),
           'readback_bytes':None,'latency_ms':None,'raw_bytes':len(result.stdout)+len(result.stderr),'source_call_id':result.metadata['call_id'],
           'byte_boundary':'capture_projection_json_not_model_input'}
    try:save_tool(store,scope,value)
    except (sqlite3.Error,RailError):pass  # Business capture remains authoritative.


def efficiency(**value):
    allowed={'action','trigger','unit','before_input','after_input','future_turns','generation_cost','validation_cost','expected_recovery_cost','cache_loss_cost','cache_write_cost'}
    if value.keys()-allowed or value.get('action') not in {'compaction','cache'} or not isinstance(value.get('unit'),str):raise InvalidRequest('Invalid efficiency proposal')
    identifier(value['unit']);trigger=value.get('trigger')
    answer={'schema':'contextrail.efficiency.v1','action':value['action'],'unit':value['unit'],'model_calls':0,'basis':'explicit_estimates_not_verified_savings','inputs':value,
            'decision':'insufficient_data','net_savings':None,'break_even_turns':None}
    if trigger not in {'phase_boundary','source_changed','budget_pressure','recovery_spike','explicit_request'}:
        return {**answer,'decision':'keep_current','reason':'no_material_event_trigger'}
    names=allowed-{'action','trigger','unit'}
    for name in names:count(value.get(name))
    missing=sorted(name for name in names if value.get(name) is None)
    if missing:return {**answer,'missing':missing,'reason':'comparable_costs_or_future_use_unknown'}
    per_turn=value['before_input']-value['after_input'];turns=value['future_turns']
    costs=value['generation_cost']+value['validation_cost']+value['expected_recovery_cost']+value['cache_loss_cost']+value['cache_write_cost']
    from .compaction import CompactionEstimate
    estimate=CompactionEstimate(max(0,per_turn)*turns,value['generation_cost'],value['validation_cost']+value['cache_loss_cost']+value['cache_write_cost'],value['expected_recovery_cost'])
    net=per_turn*turns-costs
    return {**answer,'decision':'consider' if per_turn>0 and estimate.worthwhile else 'keep_current','net_savings':net,
            'break_even_turns':costs//per_turn+1 if per_turn>0 else None,'reason':'estimated_positive_net_gain' if net>0 else 'generation_recovery_and_cache_cost_not_amortized'}


# The observation view groups retries by logical call. Task cost includes every attempt.
_TOOL_TOTALS = """
    sum(json_extract(metadata,'$.returned_bytes')) known_returned_bytes,
    sum(coalesce(json_extract(metadata,'$.readback_bytes'),
        (SELECT sum(json_extract(value,'$.readback_bytes'))
         FROM json_each(metadata,'$.delivered_reads')))) known_readback_bytes,
    count(CASE WHEN json_extract(metadata,'$.tool')='context.batch' THEN 1 END) batch_attempts,
    coalesce(sum(json_extract(metadata,'$.batch_items')),0) batch_items,
    coalesce(sum(json_extract(metadata,'$.batch_failed')),0) batch_failed,
    coalesce(sum(json_extract(metadata,'$.batch_omitted')),0) batch_omitted,
    coalesce(sum(json_array_length(metadata,'$.delivered_reads')),0) batch_delivered_reads
"""


def _transport_breakdown(db, scope_key):
    """Aggregate request cache KPIs by transport/channel without coercing unknown values."""
    fields = ('input_units', 'output_units', 'cached_input_units', 'cache_write_units')
    measures = ', '.join(f'sum({f}) known_{f}, count({f}) n_{f}' for f in fields)
    rows = db.execute(f"""
        SELECT coalesce(json_extract(observation_json,'$.transport'),'unattributed') transport,
               unit, count(*) attempts, sum(request_cost) known_cost_usd,
               count(*) - count(request_cost) unknown_cost_attempts, {measures}
        FROM {REQUEST_USAGE} WHERE scope=? GROUP BY transport, unit
    """, (scope_key,)).fetchall()
    grouped = {}
    for row in rows:
        t = row['transport']
        entry = grouped.setdefault(t, {
            'attempts': 0, 'known_cost_usd': None, 'unknown_cost_attempts': 0, 'by_unit': {},
        })
        entry['attempts'] += row['attempts']
        entry['unknown_cost_attempts'] += row['unknown_cost_attempts']
        if row['known_cost_usd'] is not None:
            entry['known_cost_usd'] = (entry['known_cost_usd'] or 0.0) + row['known_cost_usd']
        u = {f: row[f'known_{f}'] if row[f'n_{f}'] == row['attempts'] else None for f in fields}
        u['attempts'] = row['attempts']
        u['cache_read_ratio'] = cache_ratio(u['cached_input_units'], u['input_units'])
        u['cache_write_ratio'] = cache_ratio(u['cache_write_units'], u['input_units'])
        u['known'] = {f: row[f'known_{f}'] for f in fields}
        entry['by_unit'][row['unit']] = u
    for entry in grouped.values():
        if len(entry['by_unit']) == 1:
            sole = next(iter(entry['by_unit'].values()))
            entry['input_units'] = sole['input_units']
            entry['cached_input_units'] = sole['cached_input_units']
            entry['cache_write_units'] = sole['cache_write_units']
            entry['cache_read_ratio'] = sole['cache_read_ratio']
            entry['cache_write_ratio'] = sole['cache_write_ratio']
        else:
            entry['input_units'] = None
            entry['cached_input_units'] = None
            entry['cache_write_units'] = None
            entry['cache_read_ratio'] = None
            entry['cache_write_ratio'] = None
    return grouped


def task_cost(store, scope):
    """Read one task's attributed costs in the caller's consistent read transaction."""
    db = store.db
    params = (scope.key,)
    outcome = db.execute(
        "SELECT metadata FROM events WHERE scope=? AND kind='telemetry.task_outcome'", params
    ).fetchone()
    outcome = json.loads(outcome[0]) if outcome else None
    expected = outcome['request_attempts'] if outcome else None
    successful = int(outcome['status'] == 'succeeded') if outcome else None
    charges = db.execute(f"""
        SELECT count(*) attempts, count(error_code) failed, sum(request_cost) known_cost_usd,
               count(*) - count(request_cost) unknown_cost_attempts,
               count(CASE WHEN json_extract(observation_json,'$.operation_id') IS NOT NULL
                          AND attempt > 1 THEN 1 END) retry_attempts,
               sum(retries) reported_internal_retries
        FROM {REQUEST_USAGE} WHERE scope=?""", params).fetchone()
    requests = dict(charges)
    attempts = requests['attempts']
    requests['missing_attempts'] = None if expected is None else max(0, expected - attempts)
    legacy = db.execute("SELECT count(*) FROM usage_records WHERE scope=?", params).fetchone()[0]
    complete = (expected == attempts and legacy == 0 and not requests['reported_internal_retries'])
    cost = None
    if complete and not requests['unknown_cost_attempts']:
        cost = requests['known_cost_usd'] if attempts else 0

    fields = ('input_units','output_units','cached_input_units','cache_write_units')
    # A missing subset does not invalidate an independently reported input/output total.
    measures = ', '.join(f'sum({field}) known_{field}, count({field}) n_{field}' for field in fields)
    units = {}
    for row in db.execute(f'SELECT unit, count(*) n, {measures} FROM {REQUEST_USAGE} WHERE scope=? GROUP BY unit', params):
        u = {
            field: row[f'known_{field}'] if row[f'n_{field}'] == row['n'] else None for field in fields
        }
        u['cache_read_ratio'] = cache_ratio(u['cached_input_units'], u['input_units'])
        u['cache_write_ratio'] = cache_ratio(u['cache_write_units'], u['input_units'])
        u['known'] = {field: row[f'known_{field}'] for field in fields}
        units[row['unit']] = u
    requests['by_unit'] = units
    if len(units) == 1:
        sole = next(iter(units.values()))
        requests['cache_read_ratio'] = sole['cache_read_ratio']
        requests['cache_write_ratio'] = sole['cache_write_ratio']
    else:
        requests['cache_read_ratio'] = None
        requests['cache_write_ratio'] = None
    requests['by_transport'] = _transport_breakdown(db, scope.key)
    requests['by_phase'] = {
        row['phase']: {'attempts': row['attempts'], 'known_cost_usd': row['known_cost_usd'],
                       'unknown_cost_attempts': row['unknown_cost_attempts']}
        for row in db.execute(f"""
            SELECT coalesce(json_extract(observation_json,'$.phase'),'unattributed') phase,
                   count(*) attempts, sum(request_cost) known_cost_usd,
                   count(*)-count(request_cost) unknown_cost_attempts
            FROM {REQUEST_USAGE} WHERE scope=? GROUP BY phase""", params)
    }
    tools = dict(db.execute(f"""
        WITH calls AS (
            SELECT metadata, kind, json_extract(metadata,'$.tool') name
            FROM events WHERE scope=? AND kind IN ('telemetry.tool','telemetry.tool_retry')
        )
        SELECT count(*) attempts, count(CASE WHEN kind='telemetry.tool_retry' THEN 1 END) repeat_attempts,
               count(CASE WHEN name IN ('context.query','context.search','context.search_indexed','context.list')
                          THEN 1 END) retrieval_attempts,
               count(CASE WHEN name IN ('context.get','context.material_get') THEN 1 END) recovery_attempts,
               count(CASE WHEN json_extract(metadata,'$.status')='failed' THEN 1 END) failed,
               count(json_extract(metadata,'$.request_observation_id')) linked_attempts,
               count(CASE WHEN json_extract(metadata,'$.status')='cancelled' THEN 1 END) cancelled,
               {_TOOL_TOTALS}
        FROM calls""", params).fetchone())
    actions = {r['state']: r['n'] for r in db.execute(
        "SELECT state,count(*) n FROM actions WHERE scope=? GROUP BY state", params)}
    per_success = None
    if successful and complete:
        per_success = {unit: values['input_units'] + values['output_units']
                       if values['input_units'] is not None and values['output_units'] is not None else None
                       for unit, values in units.items()}
    return {
        'schema': 'contextrail.task-cost.v1', 'scope': asdict(scope), 'outcome': outcome,
        'successful_tasks': successful, 'requests': requests, 'tools': tools, 'actions': actions,
        'legacy_unattributed_records': legacy, 'attempt_coverage_complete': complete,
        'total_cost_usd': cost, 'cost_per_success_usd': cost if successful else None,
        'units_per_success': per_success,
        'boundary': 'host-attributed request costs; tool bytes separate; native cumulative reports excluded',
    }


def metrics(tools,*,offset=0,limit=20,budget=16384,view='observations',request_offset=None,tool_offset=None):
    request_offset = offset if request_offset is None else request_offset
    tool_offset = offset if tool_offset is None else tool_offset
    integer(request_offset); integer(tool_offset)
    integer(offset);integer(limit,1);integer(budget,1)
    if offset>1000000 or limit>100 or budget<2048 or budget>tools.max_read_bytes:raise InvalidRequest('Invalid metrics page/budget')
    if view=='task_cost':
        with tools.store.read_transaction():
            report=task_cost(tools.store,tools.scope)
        if len(canonical(report).encode())>budget:raise BudgetExceeded('Task cost totals exceed the reporting budget')
        return report
    if view!='observations':raise InvalidRequest('Unsupported metrics view')
    db=tools.store.db;scope=tools.scope
    with tools.store.read_transaction():
        total=db.execute(f'SELECT count(*) FROM {REQUEST_USAGE} WHERE scope=?',(scope.key,)).fetchone()[0]
        requests=[_request_row(r) for r in db.execute(
            f'SELECT * FROM {REQUEST_USAGE} WHERE scope=? ORDER BY at DESC,sort_source DESC,sort_key DESC LIMIT ? OFFSET ?',
            (scope.key,limit,request_offset))]
        tool_total=db.execute("SELECT count(*) FROM events WHERE scope=? AND kind='telemetry.tool'",(scope.key,)).fetchone()[0]
        calls=[{**json.loads(r['metadata']),'sequence':r['sequence'],'observed_at':r['at']} for r in db.execute("SELECT sequence,at,metadata FROM events WHERE scope=? AND kind='telemetry.tool' ORDER BY sequence DESC LIMIT ? OFFSET ?",(scope.key,limit,tool_offset))]
        sums=dict(db.execute(f"""SELECT {_TOOL_TOTALS},
            sum(json_extract(metadata,'$.latency_ms')) known_latency_ms,
            count(CASE WHEN json_extract(metadata,'$.returned_bytes') IS NULL THEN 1 END) unknown_returned_bytes,
            count(CASE WHEN json_extract(metadata,'$.latency_ms') IS NULL THEN 1 END) unknown_latency
            FROM events WHERE scope=? AND kind='telemetry.tool'""",(scope.key,)).fetchone())
        indexed=db.execute("SELECT sum(a.size) FROM evidence_index_state s JOIN artifacts a ON a.scope=s.scope AND a.name=s.name AND a.revision=s.revision WHERE s.scope=? AND s.status='indexed' AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)",(scope.key,tools.store.clock())).fetchone()[0]
        captures=db.execute("SELECT sum(bytes) FROM (SELECT json_extract(metadata,'$.source_call_id') id,max(json_extract(metadata,'$.raw_bytes')) bytes FROM events WHERE scope=? AND kind='telemetry.tool' AND json_extract(metadata,'$.tool')='capture-result' GROUP BY id)",(scope.key,)).fetchone()[0]
        unit_totals=[]
        for r in db.execute(f'SELECT unit,count(*) requests,sum(input_units) known_input_units,sum(output_units) known_output_units,sum(cached_input_units) known_cached_input_units,sum(cache_write_units) known_cache_write_units,count(input_units) n_input,count(cached_input_units) n_cached,count(cache_write_units) n_write,sum(input_units IS NULL) unknown_input_requests,sum(output_units IS NULL) unknown_output_requests FROM {REQUEST_USAGE} WHERE scope=? GROUP BY unit',(scope.key,)):
            row=dict(r)
            reqs=row['requests'];n_in=row.pop('n_input');n_cached=row.pop('n_cached');n_write=row.pop('n_write')
            row['cache_read_ratio']=cache_ratio(row['known_cached_input_units'],row['known_input_units']) if n_in==reqs and n_cached==reqs else None
            row['cache_write_ratio']=cache_ratio(row['known_cache_write_units'],row['known_input_units']) if n_in==reqs and n_write==reqs else None
            unit_totals.append(row)
        by_transport={
            name:{
                'attempts':entry['attempts'],
                'input_units':entry['input_units'],
                'cached_input_units':entry['cached_input_units'],
                'cache_write_units':entry['cache_write_units'],
                'cache_read_ratio':entry['cache_read_ratio'],
                'cache_write_ratio':entry['cache_write_ratio'],
                **({'by_unit':entry['by_unit']} if len(entry['by_unit'])>1 else {}),
            }
            for name,entry in _transport_breakdown(db,scope.key).items()
        }
        legacy=[dict(r) for r in db.execute('SELECT unit,count(*) aggregate_records FROM usage_records WHERE scope=? GROUP BY unit',(scope.key,))]
    result={'schema':'contextrail.metrics.v1','scope':asdict(scope),'reader_session':tools.session_id,'task_cost_view':{'view':'task_cost'},
        'requests':{'total':total,'scope':'recorded_usage_rows_not_all_native_requests','entries':requests,'totals_by_unit':unit_totals,'by_transport':by_transport,'legacy_aggregate_ledger':legacy,'legacy_overlap':'not_automatically_combined'},
        'tools':{'total':tool_total,'entries':calls,**sums},
        'storage':{'indexed_source_bytes':indexed,'unique_captured_raw_bytes':captures,'boundary':'stored_or_processed_source_bytes_not_provider_input_savings'},
        'native_usage':native_usage(tools),'comparison':{'provider_input_savings':None,'cost_savings':None,'reason':'no_paired_final_request_baseline'},
        'instrumentation':{'coverage':'observed_calls_only; unrecorded_or_predeployment_calls_unknown','excluded_tools':['context.metrics','context.efficiency'],'host_final_request_control':'not_observed_by_this_adapter','errors_in_this_reader':getattr(tools,'_accounting_errors',[])},
        'continue':None,'unit_boundary':'bytes_tokens_and_latency_are_not_added'}
    # Try both streams independently when only one fits. Never consume a row
    # just because the other stream advanced.
    first_request = requests[:1]
    first_call = calls[:1]
    tried_single = False
    # Each stream advances by the rows actually returned. A clipped page must still
    # deliver at least one row or fail explicitly, never skip or stall.
    while True:
        req_next = request_offset + len(requests)
        tool_next = tool_offset + len(calls)
        result['requests'].update(offset=request_offset,
            next_offset=req_next if req_next < total else None,
            unknown_final_payloads_in_page=sum(
                row['observation'] is None or row['observation'].get('final_request_bytes') is None
                for row in requests))
        result['tools'].update(offset=tool_offset, next_offset=tool_next if tool_next < tool_total else None)
        if req_next < total or tool_next < tool_total:
            if not requests and not calls:
                raise BudgetExceeded('No metrics entry fits the reporting budget')
            result['continue'] = {'tool':'context.metrics','arguments':{
                'request_offset':req_next, 'tool_offset':tool_next, 'limit':limit, 'budget':budget}}
        if len(canonical(result).encode()) <= budget:
            return result
        if not requests and not calls:
            raise BudgetExceeded('Metrics source summaries exceed budget; increase it')
        if len(requests) + len(calls) == 1 and first_request and first_call and not tried_single:
            tried_single = True
            if calls:
                requests[:] = first_request
                calls.clear()
            else:
                calls[:] = first_call
                requests.clear()
            continue
        (calls if calls and len(calls) >= len(requests) else requests).pop()


def native_usage(tools):
    from contextlib import closing
    from .federation import bound_sources
    from .query_sources import event_selection
    binding=bound_sources(tools)
    if not binding or not binding.memory_home or not binding.native_sessions:return {'status':'not_configured','sessions':[]}
    try:
        with closing(sqlite3.connect((binding.memory_home/'state.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row;where,args=event_selection(binding)
            total=db.execute("SELECT count(*) FROM normalized_events n WHERE "+where+" AND event_type='usage.reported'",args).fetchone()[0]
            rows=db.execute("SELECT n.metadata,s.content FROM normalized_events n JOIN source_events s ON s.id=n.event_id WHERE "+where+" AND n.event_type='usage.reported' ORDER BY n.sequence DESC LIMIT 200",args).fetchall()
            sessions={}
            for row in rows:
                meta=json.loads(row['metadata']);data=json.loads(row['content'])['final'];key=(meta['client'],meta['native_session'])
                value=sessions.setdefault(key,{'client':key[0],'native_session':key[1],'latest_cumulative':None,'latest_report_ref':None,'reports_in_window':0,'unknown_reports_in_window':0,'cache_read_ratio':None,'cache_write_ratio':None})
                value['reports_in_window']+=1
                if data.get('counts') is None:value['unknown_reports_in_window']+=1
                cumulative=data.get('cumulative')
                if value['latest_cumulative'] is None and isinstance(cumulative,dict):
                    in_tok=cumulative.get('input_tokens')
                    cached_tok=cumulative.get('cached_input_tokens') if 'cached_input_tokens' in cumulative else cumulative.get('cache_read_input_tokens')
                    write_tok=cumulative.get('cache_write_tokens') if 'cache_write_tokens' in cumulative else cumulative.get('cache_creation_input_tokens')
                    value.update(latest_cumulative=cumulative,reported_model=data.get('model'),latest_report_ref={'reader':'memory.stream_get','workspace':binding.workspace,'client':key[0],'native_session':key[1],'event_id':meta['id']},occurred_at=meta['occurred_at'],
                                 cache_read_ratio=cache_ratio(cached_tok,in_tok),cache_write_ratio=cache_ratio(write_tok,in_tok))
            return {'status':'observed' if total else 'no_usage_observed','sessions':list(sessions.values()),'total_reports':total,'returned_reports':len(rows),
                    'granularity':'native_session_reports_not_rail_requests','aggregation':'latest_reported_cumulative_never_sum_cumulative','coverage':'latest_200_bound_reports; predeployment_reports_not_backfilled'}
    except (sqlite3.Error,OSError,ValueError,KeyError,TypeError):return {'status':'unavailable','sessions':[],'reason':'existing_native_usage_source_unavailable'}
