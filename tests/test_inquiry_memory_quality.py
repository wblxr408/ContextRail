"""Consumer contract for scoped memory evidence in normal search and model-assisted inquiry."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contextrail import Scope, Store, Target
from contextrail.host import ContextTools
from contextrail.models import canonical
from contextrail.query_sources import ExistingMemory, SourceFailure


class InquiryMemory(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / 'rail.sqlite')
        self.addCleanup(self.store.close)
        self.scope = Scope('local', 'project', 'workspace', 'orders')
        self.store.create_task(self.scope, Target('reader', 'host', 'local'),
                               'Recover the current refund rules', allowed_providers=('host',))
        self.tools = ContextTools(self.store, self.scope, 'reader')
        self.tools.query_binding = dict(schema=1, workspace=str(self.root), task='orders',
                                        memory_home=str(self.root/'managed'), memory_mode='text')
        self.tools.inquiry_model = self.model
        self.revision = 'current'
        self.body = '适用普通退货。' + '请提交订单明细。' * 200 + '冻结期间拒绝退款。' + '按月归档。' * 180
        self.bodies = [self.body]
        self.queries = ['订单退货']
        self.conflict = False
        self.authorized = True
        self.legacy = False
        self.reject_full = False
        self.changes = False
        self.stages = {}
        self.reads = 0
        self.enterContext(patch.object(ExistingMemory, 'invoke', self.service))

    def service(self, name, args, options, deadline):
        if name == 'query_revision':
            return {'revision': self.revision}
        if name != 'recall' or options['scope'] != str(self.root):
            raise SourceFailure('out_of_scope')
        self.reads += 1
        preview = options.get('compact', True)
        if not preview and self.reject_full:
            raise SourceFailure('existing_memory_unavailable')
        records = []
        for index, body in enumerate(self.bodies):
            if self.conflict and self.reads > 1:
                body = '退款已全部停用。'
            note = dict(permalink='main/orders/'+str(index), title='退货',
                        excerpt=body[:1200] if preview or self.legacy else body)
            if not self.legacy:
                note.update(excerpt_complete=self.authorized and not preview, excerpt_start=0)
            records.append(note)
        return dict(results=records, mode='text', catalog_revision=self.revision, total=len(records))

    def model(self, stage, data):
        if stage == 'plan':
            return {'queries': self.queries}
        self.stages[stage] = [item['preview'] for item in data['evidence']]
        if stage == 'reflect':
            return {'keep': list(range(len(data['evidence']))), 'gap': ''}
        if self.changes:
            self.revision = 'withdrawn'
        return {'sufficient': True, 'gap': ''}

    def question(self, budget=16384):
        return self.tools.call('context.query', dict(question='冻结期间可以退款吗？', rounds=1,
                                                     sources=['memory'], budget=budget))

    def listing(self):
        packet = self.tools.call('context.query', dict(queries=['订单退货'], sources=['memory']))
        return packet['queries'][0]['hits'][0]

    def test_reflection_judgment_and_result_use_the_same_complete_authorized_body(self):
        packet = self.question()
        self.assertEqual(packet['status'], 'sufficient')
        self.assertTrue(self.stages == {'reflect': [self.body], 'judge': [self.body]})
        self.assertEqual(packet['evidence'][0]['preview'], self.body)
        self.assertEqual(self.reads, 1)
        listing = self.listing()
        self.assertTrue(listing['preview_truncated'])
        self.assertEqual(listing['preview'], self.body[:520])

    def test_a_short_incomplete_hit_is_still_a_preview(self):
        self.bodies = ['一般允许退款。']
        self.assertTrue(self.listing()['preview_truncated'])
        self.authorized = False
        packet = self.question()
        self.assertEqual(packet['status'], 'insufficient')
        self.assertEqual(packet['evidence'], [])
        self.assertEqual(self.stages, {})

    def test_several_terms_for_one_note_need_room_for_only_one_complete_document(self):
        self.queries = ['订单退货', '冻结规则', '回款']
        packet = self.question()
        self.assertEqual(packet['status'], 'sufficient')
        self.assertTrue(self.stages == {'reflect': [self.body], 'judge': [self.body]})
        self.assertEqual(self.reads, 3)
        self.assertLessEqual(len(canonical(packet).encode()), 16384)

    def test_conflicting_bodies_with_the_same_reference_cannot_be_merged(self):
        self.queries = ['订单退货', '冻结规则']
        self.conflict = True
        self.bodies = ['普通订单允许退款。']
        packet = self.question()
        self.assertEqual(packet['status'], 'insufficient')
        self.assertEqual(packet['evidence'], [])
        self.assertEqual(self.stages, {})

    def test_legacy_window_without_completeness_is_not_judged_as_current_fact(self):
        self.legacy = True
        packet = self.question()
        self.assertEqual(packet['status'], 'insufficient')
        self.assertEqual(self.stages, {})
        self.assertIn('memory', packet['unavailable_sources'])

    def test_reader_that_cannot_return_the_scoped_body_does_not_fall_back_to_a_preview(self):
        self.reject_full = True
        packet = self.question()
        self.assertEqual(packet['status'], 'insufficient')
        self.assertEqual(self.stages, {})
        self.assertIn('memory', packet['unavailable_sources'])

    def test_budget_cannot_drop_an_overriding_second_record_and_keep_a_positive_judgment(self):
        self.bodies = ['一般允许退款。', self.body]
        packet = self.question(4096)
        self.assertEqual(packet['status'], 'insufficient')
        self.assertNotIn('judge', self.stages)
        self.assertLessEqual(len(canonical(packet).encode()), 4096)

    def test_a_source_withdrawn_while_judging_is_not_released(self):
        self.changes = True
        packet = self.question()
        self.assertEqual(packet['status'], 'insufficient')
        self.assertEqual(packet['evidence'], [])
        self.assertIn('memory', packet['unavailable_sources'])
