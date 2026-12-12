import json
import sqlite3
import unittest

from contextrail import ContextTools, Ref, Selection
from contextrail.errors import RailError, Unavailable
from contextrail.models import canonical
from .common import RailTest
from . import test_layered_recovery_stage as layered_cases


class AuditContext(RailTest):
    def test_query_chunks_do_not_duplicate_a_requested_range(self):
        original = b'z' * 10 + b'REFUNDRATE' + b' ' * 980
        source = self.put('guide', original)
        sid = self.snapshot(Selection(source))
        exact = Ref('guide', 1, 10, 20)
        for method in (self.compiler.compile, self.compiler.brief):
            pack = method(self.scope, sid, self.a.session, requested=(exact,),
                          query='REFUNDRATE', budget=16000)
            self.assertIn(exact, pack.included)
            body = json.loads(pack.body)
            rows = body.get('evidence', body.get('optional'))
            live = [item for item in rows if 'text' in item]
            spans = [(item['ref']['start'], item['ref']['end'] or len(original)) for item in live]
            self.assertEqual(sum(b-a for a,b in spans),len(original))
            for row, (a,b) in zip(live, spans):
                self.assertEqual(row['text'].encode(), original[a:b])

    def test_only_load_one_copy_of_each_blob_for_a_brief(self):
        data = b'a'*12000
        root = self.put('log', data)
        sid = self.snapshot(Selection(root), Selection(Ref('log',1,10,23),required=True))
        transferred = []
        def count_bytes(cursor, values):
            transferred.extend(len(v) for v in values if isinstance(v,bytes))
            return sqlite3.Row(cursor,values)
        self.store.db.row_factory = count_bytes
        packet = self.compiler.brief(self.scope,sid,self.a.session,budget=20000)
        self.assertEqual(json.loads(packet.body)['required'][0]['text'],'a'*13)
        self.assertEqual(sum(transferred),len(data))
        self.store.invalidate(self.scope,self.lease,root)
        with self.assertRaises(Unavailable):
            self.store.get(self.scope, root)

    def test_cached_read_respects_expiry_and_changed_visibility(self):
        r = self.put('message', b'timed', expires_at=1001)
        with self.store.read_transaction():
            self.assertEqual(self.store.get(self.scope, r).content, b'timed')
            self.now = 1001
            with self.assertRaises(Unavailable):
                self.store.get(self.scope, r)

    def test_brief_defers_explanation_without_losing_original(self):
        r = self.put()
        sid = self.snapshot(Selection(r, required=True))
        t = ContextTools(self.store,self.scope,self.a.session)
        args = {'snapshot':sid,'budget':12000}
        compact = t.call('context.brief',args)
        details = t.call('context.explain',args)
        self.assertEqual(compact['required'],details['required'])
        self.assertLess(len(canonical(compact).encode()),len(canonical(details).encode()))
        self.assertEqual(t.call('context.brief',{**args,'include_trace':True})['explanation'],details['explanation'])

    def test_balanced_profile_covers_the_real_reader_workload(self):
        try:
            defs = ContextTools.definitions('balanced')
        except RailError:
            self.fail('The reader cannot select the workload profile')
        required = {'context.brief','context.file_history','context.get','context.status',
                    'context.query','context.workscene','context.deliverables'}
        self.assertLessEqual(required,{tool['name'] for tool in defs})
        self.assertLess(len(canonical(defs).encode()),len(canonical(ContextTools.definitions()).encode())*0.45)


class BridgeQuery(unittest.TestCase):
    def test_ledger_id_is_one_authority_even_when_the_manifest_matches(self):
        case = layered_cases.LayeredRecoveryStage()
        self.addCleanup(case.doCleanups)
        case.setUp()
        bundle = case.bridge()
        args = {'snapshot':case.sid,'budget':20000,'query':'R001'}
        try:
            brief = case.tools.call('context.brief',args)
        except RailError as exc:
            self.fail(str(exc))
        self.assertEqual(brief['bridge']['required_ids'],['R001'])
        self.assertTrue(next(row['loaded'] for row in brief['bridge']['requirements'] if row['id']=='R001'))
        (bundle/'user.md').write_text('revised requirement',encoding='utf-8')
        with self.assertRaises(RailError):
            case.tools.call('context.brief',args)
