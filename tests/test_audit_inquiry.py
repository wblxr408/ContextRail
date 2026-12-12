"""Observable inquiry behavior with offline model responses in a temporary task."""

import json
import os
import unittest
from unittest.mock import patch

from contextrail import Scope, Store, Target
from contextrail.evaluation.models import ModelReply, ModelRequestError, ModelUsage
from contextrail.host import ContextTools


HOST = {
    'CONTEXT_RAIL_INQUIRY_BASE_URL': 'https://offline.invalid',
    'CONTEXT_RAIL_INQUIRY_API_KEY': 'offline',
    'CONTEXT_RAIL_INQUIRY_MODEL': 'archive-review',
}


class Inquiry(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.scope = Scope('local', 'project', 'main', 'audit')
        self.lease = self.store.create_task(self.scope, Target('reader', 'host', 'local'),
                                            'Trace decisions', allowed_providers=('host',))
        self.tools = ContextTools(self.store, self.scope, 'reader')

    def put(self, name, text):
        return self.store.put(self.scope, self.lease, name, text.encode(), expected_revision=0)

    def ask(self, **options):
        return self.tools.call('context.query', {'question': 'Who selected Cedar?', **options})

    def costs(self):
        return self.tools.call('context.metrics', {'view': 'task_cost'})['requests']

    def test_exhausting_concurrent_slots_does_not_bill_an_undispatched_operation(self):
        import asyncio
        import threading
        from contextrail.errors import Unavailable
        from contextrail.federation import run_query_async
        release = threading.Event()
        rendezvous = threading.Barrier(5, timeout=3)

        def decide(stage, payload):
            rendezvous.wait()
            release.wait(2)
            return {'queries':[]}

        self.tools.inquiry_model = decide
        async def compete():
            def invoke():
                return run_query_async(self.tools.query_steps({'question':'Which proposal?'}, async_model=True))
            busy = [asyncio.create_task(invoke()) for _ in range(4)]
            try:
                await asyncio.to_thread(rendezvous.wait)
                with self.assertRaises(Unavailable):
                    await invoke()
            finally:
                release.set()
                await asyncio.gather(*busy)

        asyncio.run(compete())
        self.assertEqual(self.costs()['attempts'],4)

    @patch.dict(os.environ, HOST)
    def test_invalid_plan_counts_as_failed_and_preserves_reported_spend(self):
        reply = ModelReply('{"queries": false}', usage=ModelUsage(700, 8))
        with patch('contextrail.inquiry.OpenAICompatibleModel.complete', return_value=reply):
            out = self.ask()
        self.assertEqual(out['status'], 'insufficient')
        totals = self.costs()
        self.assertEqual(totals['failed'], 1)
        self.assertEqual(totals['by_unit']['tokens']['input_units'], 700)

    def test_repeated_term_across_rounds_keeps_each_day_without_repeating_excerpt(self):
        self.put('one', 'Council chose red maple.' + 'x' * 1850)
        dates = ['2025-01-01','2025-01-02']
        stages = []
        def decide(stage, payload):
            stages.append(stage)
            if stage == 'expand':
                return {'events':[{'description':'charter','date':d} for d in dates]}
            if stage == 'plan':
                day = payload['round'] + 1
                return {'queries':['charter'], 'since':f'2025-01-0{day}T00:00:00Z',
                        'until':f'2025-01-0{day+1}T00:00:00Z'}
            if stage == 'excerpt':
                return {'quote':'Council chose red maple.'}
            if stage == 'reflect':
                return {'keep':[0]}
            return {'sufficient': stages.count('judge') == 2}
        self.tools.inquiry_model = decide
        result = self.ask(rounds=2)
        self.assertEqual(stages.count('excerpt'), 1)
        hit = result['evidence'][0]
        self.assertEqual(hit['time']['dates'], dates)
        self.assertEqual(hit.get('source_windows'), [
            {'start':0, 'end':1874, 'shape':'turn', 'dates':dates}])

    def test_excluding_task_sources_never_sends_task_material_for_indexing(self):
        from contextrail.errors import InvalidRequest
        self.put('a', 'Only the task owner knows the decision.')
        sent = []
        def decide(stage, data):
            sent.append(stage)
            if stage == 'plan':
                return {'queries':['decision']}
            if stage == 'reflect':
                return {'keep':[]}
            return {'sufficient':False}
        self.tools.inquiry_model = decide
        try:
            result = self.ask(sources=['events'], rounds=1)
        except InvalidRequest as exc:
            self.fail(f'The sender cannot restrict sources: {exc}')
        self.assertEqual(sent, ['plan','reflect','judge'])
        self.assertEqual(result['evidence'], [])
        self.assertEqual(result['unavailable_sources'], ['events'])
        with self.assertRaises(InvalidRequest):
            self.ask(sources=['outside'])
        self.assertEqual(self.costs()['attempts'], 3)

    @patch.dict(os.environ, {**HOST, 'NO_PROXY':'127.0.0.1'})
    def test_disconnect_interrupts_a_stalled_endpoint_before_its_deadline(self):
        import asyncio
        from contextrail.federation import run_query_async
        async def cancel():
            sent, closed = asyncio.Event(), asyncio.Event()
            async def offline(reader, writer):
                try:
                    await reader.readuntil(b'\r\n\r\n')
                    sent.set()
                    await reader.read()
                    closed.set()
                finally:
                    writer.close()
            async with await asyncio.start_server(offline, '127.0.0.1', 0) as endpoint:
                os.environ['CONTEXT_RAIL_INQUIRY_BASE_URL'] = 'http://127.0.0.1:' + str(endpoint.sockets[0].getsockname()[1])
                call = asyncio.create_task(run_query_async(self.tools.query_steps({'question':'Who selected Cedar?'})))
                try:
                    await asyncio.wait_for(sent.wait(), 2)
                    call.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await call
                    await asyncio.wait_for(closed.wait(), 2)
                except TimeoutError:
                    self.fail('The local model endpoint was not released upon cancellation')
                finally:
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)
        asyncio.run(cancel())
        self.assertEqual(self.costs()['failed'], 1)

    @patch.dict(os.environ, HOST)
    def test_actual_usage_survives_an_empty_initial_ledger_and_no_task_snapshot(self):
        self.put('decision', 'Council selected Cedar.')
        replies = [{'facts': ['Cedar']}, {'queries': ['Cedar']}, {'keep': [0]}, {'sufficient': True}]
        with patch('contextrail.inquiry.OpenAICompatibleModel.complete', side_effect=[
                ModelReply(json.dumps(reply), usage=ModelUsage(100, 5, 25), retries=0)
                for reply in replies]):
            out = self.ask()
        self.assertEqual(out['status'], 'sufficient')
        self.assertEqual(out['model_calls'], 4)
        totals = self.costs()
        self.assertEqual(totals['attempts'], 4)
        self.assertEqual(totals['by_unit']['tokens']['input_units'], 400)
        self.assertEqual(totals['by_unit']['tokens']['cached_input_units'], 100)
        self.assertEqual(totals['by_unit']['tokens']['output_units'], 20)
        self.assertEqual(totals['unknown_cost_attempts'], 4)
        rows = self.tools.call('context.metrics', {})['requests']['entries']
        self.assertEqual({row['observation']['phase'] for row in rows}, {'expand','plan','reflect','judge'})
        self.assertEqual({row['model'] for row in rows}, {'archive-review'})
        self.assertEqual(len({row['id'] for row in rows}), 4)
        self.assertEqual(len({row['run_id'] for row in rows}), 1)

    @patch.dict(os.environ, HOST)
    def test_failed_attempt_records_unknown_usage_and_internal_retries(self):
        failure = ModelRequestError('transport_error', ModelReply('', retries=2))
        with patch('contextrail.inquiry.OpenAICompatibleModel.complete', side_effect=failure):
            out = self.ask()
        self.assertEqual(out['status'], 'insufficient')
        totals = self.costs()
        self.assertEqual(totals['failed'], 1)
        self.assertEqual(totals['reported_internal_retries'], 2)
        self.assertIsNone(totals['by_unit']['tokens']['input_units'])

    def test_event_multiplicity_does_not_trigger_duplicate_excerpts_or_starve_another_source(self):
        self.put('a', 'A chose Oak. ' + 'a' * 1858)
        self.put('b', 'B chose Ash. ' + 'b' * 1858)
        calls = []
        dates = [f'2025-01-{day:02}' for day in range(1, 17)]
        evidence = {}

        def decide(stage, payload):
            calls.append(stage)
            if stage == 'expand':
                return {'events': [{'date': d, 'description': 'charter'} for d in dates]}
            if stage == 'plan':
                return {'queries': ['charter']}
            if stage == 'excerpt':
                return {'quote': payload['source'][:12]}
            evidence[stage] = list(payload['evidence'])
            if stage == 'reflect':
                return {'keep': list(range(len(payload['evidence'])))}
            return {'sufficient': len(payload['evidence']) == 2}

        self.tools.inquiry_model = decide
        result = self.ask()
        self.assertEqual(calls.count('excerpt'), 2)
        self.assertEqual(result['status'], 'sufficient')
        for hits in [evidence['reflect'], evidence['judge'], result['evidence']]:
            self.assertEqual({hit['ref']['name'] for hit in hits}, {'a', 'b'})
            for hit in hits:
                self.assertEqual(hit['time']['dates'], dates)
                self.assertEqual(hit['time']['basis'], 'model_extracted')
                self.assertEqual(hit['preview'], self.tools.call('context.get',
                    {k:v for k,v in hit['ref'].items() if k != 'reader'})['content'])

    def test_dates_are_half_open_and_survive_in_the_judgment_even_when_merged(self):
        self.put('a', 'The meeting approved the migration.')
        judged = []

        def decide(stage, payload):
            if stage == 'expand':
                return {'facts':['charter'], 'events': [
                    {'description':'charter', 'date':'2025-01-01'},
                    {'description':'motion', 'date':'2025-01-02'},
                    {'description':'motion', 'date':'2025-01-03'},
                    {'description':'motion'}]}
            if stage == 'plan':
                return {'queries': ['charter','motion']}
            if stage == 'reflect':
                return {'keep': [0]}
            judged.extend(payload['evidence'])
            return {'sufficient': bool(payload['evidence'])}

        self.tools.inquiry_model = decide
        result = self.ask(since='2025-01-01T00:00:00Z', until='2025-01-03T00:00:00Z')
        self.assertEqual(len(judged), 1)
        self.assertEqual(judged, result['evidence'])
        self.assertEqual(judged[0].get('time', {}).get('dates'), ['2025-01-01', '2025-01-02'])

    def test_four_queries_on_one_passage_keep_verdict_capacity_and_unknown_time(self):
        self.put('a', 'Council chose beech.' + 'a'*1851)
        terms = ['charter', 'motion', 'vote', 'outcome']
        calls = []

        def decide(stage, payload):
            calls.append(stage)
            if stage == 'expand':
                return {'events': [{'description':' '.join(terms)} for _ in range(20)]}
            if stage == 'plan':
                return {'queries': terms}
            if stage == 'excerpt':
                return {'quote': 'Council chose beech.'}
            if stage == 'reflect':
                return {'keep': [0]}
            return {'sufficient': bool(payload['evidence'])}

        self.tools.inquiry_model = decide
        result = self.ask()
        self.assertEqual(result['status'], 'sufficient', calls)
        self.assertEqual(result['model_calls'], 8)
        self.assertEqual(result['evidence'][0]['time']['state'], 'missing')

    def test_48_call_limit_reserves_decision_even_when_all_windows_are_unique(self):
        from contextrail.inquiry_index import build
        terms = ['charter', 'motion', 'vote', 'outcome']
        for i in range(12):
            self.put('minutes-'+str(i), f'Approved proposal {i}. ' + 'x'*1800)

        def decide(stage, payload):
            if stage == 'expand':
                return {'facts':terms}
            if stage == 'plan':
                return {'queries': terms}
            if stage == 'excerpt':
                return {'quote': payload['source'][:20]}
            if stage == 'reflect':
                return {'keep': list(range(len(payload['evidence'])))}
            return {'sufficient': len(payload['evidence']) == 12}

        build(self.tools, decide, 12)
        self.tools.inquiry_model = decide
        result = self.ask()
        self.assertEqual(result['status'], 'sufficient')
        self.assertLessEqual(result['model_calls'], 48)

    @patch.dict(os.environ, HOST)
    def test_expired_inquiry_cannot_commit_its_inflight_expansion(self):
        from contextrail.errors import InvalidRequest
        import time
        def late(*args):
            time.sleep(0.08)
            return ModelReply('{"facts":["charter"]}')

        self.put('a', 'Proposal accepted.')
        with patch('contextrail.inquiry.OpenAICompatibleModel.complete', side_effect=late):
            try:
                result = self.ask(deadline_ms=20)
            except InvalidRequest as exc:
                self.fail(f'Question did not accept a total deadline: {exc}')
        self.assertEqual(result['status'], 'insufficient')
        self.assertEqual(result['model_calls'], 1)
        self.assertEqual(self.costs()['failed'], 1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM inquiry_progress').fetchone()[0], 0)

    @patch.dict(os.environ, HOST)
    def test_async_cancellation_during_model_call_closes_the_request_and_keeps_receipt(self):
        import asyncio
        import threading
        from contextrail.errors import InvalidRequest
        from contextrail.federation import run_query_async
        entered = threading.Event()
        release = threading.Event()
        def blocked(*args):
            entered.set()
            release.wait(2)
            return ModelReply('{"facts":["charter"]}')

        async def cancel():
            try:
                steps = self.tools.query_steps({'question':'Who selected Cedar?'})
            except InvalidRequest as exc:
                self.fail(f'No cancellable inquiry route: {exc}')
            pending = asyncio.create_task(run_query_async(steps))
            try:
                started = await asyncio.to_thread(entered.wait, 1)
                self.assertTrue(started, 'MCP query could not cancel an in-flight question')
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)

        self.put('a', 'Proposal accepted.')
        with patch('contextrail.inquiry.OpenAICompatibleModel.complete', side_effect=blocked):
            asyncio.run(cancel())
        self.assertEqual(self.costs()['failed'],1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM inquiry_progress').fetchone()[0], 0)

    def test_one_long_passage_takes_five_calls_even_with_many_matching_events(self):
        text = 'The vote confirmed Cedar.' + 'x' * 1846
        self.put('notes', text)
        def decide(stage, payload):
            if stage == 'expand':
                return {'events':[{'description':'charter','date':'2025-01-01'} for _ in range(16)]}
            if stage == 'plan':
                return {'queries':['charter']}
            if stage == 'excerpt':
                return {'quote':text[:25]}
            if stage == 'reflect':
                return {'keep':[0]}
            return {'sufficient':bool(payload['evidence'])}
        self.tools.inquiry_model = decide
        result = self.ask()
        self.assertEqual(result['model_calls'], 5)
        self.assertEqual(result['evidence'][0]['preview'], text[:25])

    def test_mcp_catalog_exposes_model_side_effects_and_rejects_mixed_modes(self):
        import asyncio
        import sys
        import tempfile
        from pathlib import Path
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import jsonschema
        from contextrail.project import load_project
        with tempfile.TemporaryDirectory() as root:
            config = load_project(Path(root))
            config.store.parent.mkdir(exist_ok=True)
            with Store(config.store) as store:
                lease = store.create_task(config.scope, Target('s','p','m'), 'scope', allowed_providers=('p',))
                store.put(config.scope, lease, 'minutes', b'Approved Cedar.', expected_revision=0)

            async def query():
                args = ['-B','-m','contextrail','mcp','--workspace',root,'--session','s']
                async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        catalog = await session.list_tools()
                        result = await session.call_tool('context.query',{'queries':['Cedar'],'sources':['task']})
                        return next(tool for tool in catalog.tools if tool.name=='context.query'), json.loads(result.content[0].text)
            tool, hits = asyncio.run(query())
            self.assertEqual(hits['queries'][0]['hits'][0]['preview'], 'Approved Cedar.')
            spec = tool.model_dump(by_alias=True)
            self.assertEqual([spec['annotations'][k] for k in ('openWorldHint','readOnlyHint','idempotentHint')],
                             [True, False, False])
            schema = spec['inputSchema']
            jsonschema.validate({'question':'Who selected Cedar?', 'deadline_ms':5000}, schema)
            for invalid in ({'question':'X','queries':['Y']}, {'queries':['X'],'rounds':2},
                            {'question':'X','known_file':'unbound'}):
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.validate(invalid, schema)
