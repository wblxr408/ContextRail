from dataclasses import asdict
from contextrail import ContextTools, Selection
from contextrail.accounting import HostAccounting
from contextrail.errors import BudgetExceeded
from .common import RailTest


class LedgerViews(RailTest):
    def setUp(self):
        super().setUp()
        self.tools = ContextTools(self.store, self.scope, self.a.session)
        self.meter = HostAccounting(self.store, self.scope, self.a.session)
        self.refs = [self.put('log'+str(i), b'x' * n) for i, n in enumerate((5, 10))]

    def metrics(self, **args):
        return self.tools.call('context.metrics', args)

    def test_delivered_batch_bytes_count_once_in_both_views(self):
        calls = [dict(id='call'+str(i), tool='context.get', arguments=asdict(ref))
                 for i, ref in enumerate(self.refs)]
        calls.append(dict(id='missing', tool='context.get', arguments={'name':'absent','revision':1}))
        self.meter.call_tool(self.tools, 'context.batch', {'calls':calls})
        for view in ('observations', 'task_cost'):
            report = self.metrics(view=view)['tools']
            self.assertEqual(report['known_readback_bytes'], 15)
            self.assertEqual(report['batch_items'], 3)
            self.assertEqual(report['batch_failed'], 1)
            self.assertEqual(report['batch_delivered_reads'], 2)

    def test_follow_continuation_without_skipping_either_stream(self):
        sid = self.snapshot(Selection(self.refs[0]))
        packet = self.compiler.compile(self.scope, sid, self.a.session, budget=3000)
        for i in range(9):
            self.meter.record_request(packet, observation_id='req'+str(i))
        for i in range(13):
            self.meter.call_tool(self.tools, 'context.get', asdict(self.refs[0]), observation_id='read'+str(i))
        requests, reads = [], []
        args = {'budget':4500, 'limit':10}
        for _ in range(23):
            r = self.metrics(**args)
            requests.extend(row['observation']['id'] for row in r['requests']['entries'])
            reads.extend(row['id'] for row in r['tools']['entries'])
            if not r['continue']:
                break
            args = r['continue']['arguments']
        self.assertCountEqual(requests, ['req'+str(i) for i in range(9)])
        self.assertCountEqual(reads, ['read'+str(i) for i in range(13)])
        self.assertIsNone(r['continue'])
        self.assertEqual(args['budget'], 4500)

    def test_small_tool_page_can_advance_before_an_oversized_request(self):
        sid = self.snapshot(Selection(self.refs[0]))
        packet = self.compiler.compile(self.scope, sid, self.a.session, budget=4096)
        self.meter.record_request(packet, observation_id='request')
        self.meter.call_tool(self.tools, 'context.get', asdict(self.refs[0]))
        try:
            page = self.metrics(budget=2300, limit=1)
        except BudgetExceeded:
            self.fail("The delivered read fits in the available space")
        self.assertEqual(len(page['tools']['entries']),1)
        self.assertEqual(page['requests']['next_offset'],0)
        args = page['continue']['arguments']
        with self.assertRaises(BudgetExceeded):
            self.metrics(**args)
        args['budget'] = 6000
        last = self.metrics(**args)
        self.assertEqual(last['requests']['entries'][0]['observation']['id'],'request')
        self.assertEqual(last['tools']['entries'],[])

    def test_expired_query_is_not_delayed_by_telemetry_writer(self):
        import sqlite3
        import time
        from contextlib import closing
        self.store.db.execute('PRAGMA busy_timeout=800')
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            start = time.monotonic()
            value = self.meter.call_tool(self.tools, 'context.query', {'question':'goal','deadline_ms':20},
                                         invoke=lambda: {'status':'insufficient','deadline_exceeded':True})
            elapsed = time.monotonic()-start
            self.assertTrue(value['deadline_exceeded'])
            self.assertLess(elapsed,0.45)
        report = self.metrics()
        self.assertEqual(report['tools']['total'],0)
        self.assertEqual(len(report['instrumentation']['errors_in_this_reader']),1)

    def test_page_cannot_return_a_stalled_cursor(self):
        self.meter.call_tool(self.tools, 'context.get', asdict(self.refs[0]))
        try:
            response = self.metrics(budget=2048)
        except BudgetExceeded:
            return
        self.assertEqual(len(response['tools']['entries']), 1)
