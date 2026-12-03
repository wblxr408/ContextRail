"""Behavior at the host CLI and the registered session boundary."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path

from contextrail import Store, Target
from contextrail.cli import main
from contextrail.models import canonical
from contextrail.project import load_project


class EvidenceMemoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = load_project(temp.name)
        self.config.store.parent.mkdir(parents=True)
        self.store = Store(self.config.store)
        self.addCleanup(self.store.close)
        self.scope = self.config.scope
        self.lease = self.store.create_task(self.scope, Target('owner', 'host', 'fixed'),
                                            'Prepare a release', allowed_providers=('host',))
        self.store.register_reader(self.scope, self.lease, Target('next', 'host', 'fixed'))

    def cli(self, command, *args, session='owner', success=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main([command, '--workspace', str(self.config.workspace), '--session', session, *args])
            except SystemExit as e:
                code = e.code
        if success:
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())
        self.assertNotEqual(code, 0)
        return json.loads(err.getvalue())['error']['code']

    def source(self, name, text, prev=0):
        return self.store.put(self.scope, self.lease, name, text.encode(), expected_revision=prev)

    def note(self, ref, text, **kwargs):
        return self.store.add_task_state(self.scope, self.lease, kind='decision', text=text, sources=(ref,), **kwargs)

    def rebuild(self):
        return self.cli('memory-consolidate', '--epoch', '0')

    def read(self, query='打包', budget=4096):
        return self.cli('memory-preload', '--query', query, '--response-bytes', str(budget), session='next')

    def test_next_session_gets_complete_current_evidence_only(self):
        text = '次日更正：打包成 TAR，保留目录。'
        source = self.source('user-log', '开始\r\n' + text + '\r\n结束')
        self.cli('memory-note', '--epoch', '0', '--kind', 'decision', '--text', text,
                 '--source-ref', canonical(asdict(source)))
        self.note(source, '打包成 TAR')  # strips a condition
        self.note(source, '打包成 ZIP，保留目录。')  # contradicts the source
        self.note(source, text, inferred=True)
        self.assertEqual(self.rebuild()['admitted'], 1)
        entries = self.read()['entries']
        self.assertEqual([e['text'] for e in entries], [text])
        evidence = entries[0]['source']
        self.assertEqual(self.store.get(self.scope, type(source)(**evidence)).content.decode(), text)
        self.assertEqual(self.read('火山')['entries'], [])
        self.assertEqual(self.cli('memory-preload', '--query', '打包', session='outsider', success=False), 'access_denied')

    def test_revision_withdrawal_and_supersession_apply_before_next_rebuild(self):
        old = self.source('release', '打包成 ZIP。')
        item = self.note(old, '打包成 ZIP。')
        self.rebuild()
        self.assertEqual([e['text'] for e in self.read()['entries']], ['打包成 ZIP。'])
        new = self.source('release', '打包成 TAR。', 1)
        self.assertEqual(self.read()['entries'], [])
        self.note(new, '打包成 TAR。', supersedes=(item.id,))
        self.rebuild()
        latest = self.read()['entries']
        self.assertEqual([e['text'] for e in latest], ['打包成 TAR。'])
        self.store.archive_task_state(self.scope, self.lease, latest[0]['item_id'])
        self.assertEqual(self.read()['entries'], [])

    def test_budget_keeps_whole_rows_and_prefers_two_useful_short_items(self):
        texts = ['release approval ' + 'check the release note ' * 8 + 'before packaging.',
                 'release approval requires QA.', 'release approval requires owner.']
        for i, s in enumerate(texts):
            self.note(self.source(f'log{i}', s), s)
        self.rebuild()
        full = self.read('release approval')
        short = [entry for entry in full['entries'] if entry['text'] in texts[1:]]
        self.assertEqual(len(short), 2)
        ceiling = len(canonical({**full, 'entries': short}).encode())
        actual = self.read('release approval', ceiling)
        self.assertLessEqual(len(canonical(actual).encode()), ceiling)
        self.assertEqual({row['text'] for row in actual['entries']}, set(texts[1:]))
        self.assertEqual(self.cli('memory-preload', '--query', 'release', '--response-bytes', '5',
                                  session='next', success=False), 'budget_exceeded')

    def test_adjacent_midline_range_cannot_turn_negation_into_a_note(self):
        text = 'Do not publish the release.'
        ref = self.source('raw', text)
        suffix = 'publish the release.'
        cut = type(ref)(ref.name, ref.revision, text.index(suffix), len(text))
        self.note(cut, suffix)
        self.assertEqual(self.rebuild()['admitted'], 0)
        self.assertEqual(self.read('release')['entries'], [])

    def test_optional_ranker_sees_only_live_notes_and_can_recall_a_paraphrase(self):
        from contextrail.evidence_memory import preload
        old = self.note(self.source('stale', '包裹应贴绿色标签。'), '包裹应贴绿色标签。')
        active = self.note(self.source('active', '出库前登记货运编号。'), '出库前登记货运编号。')
        self.rebuild()
        self.store.archive_task_state(self.scope, self.lease, old.id)
        class Synonyms:
            def rank_passages(self, query, passages, *, limit):
                self.passages = dict(passages)
                return [active.id]
        ranker = Synonyms()
        self.assertEqual(self.read('shipment identifier')['entries'], [])
        result = preload(self.store, self.scope, 'next', 'shipment identifier', budget=1024, ranker=ranker)
        self.assertEqual(ranker.passages, {active.id: active.text})
        self.assertEqual([e['text'] for e in result['entries']], [active.text])

    def test_retirement_while_model_ranks_suppresses_the_returned_note(self):
        from contextrail.evidence_memory import preload
        note = self.note(self.source('changed', 'Release on Wednesday.'), 'Release on Wednesday.')
        self.rebuild()
        test = self
        class Delayed:
            def rank_passages(self, query, passages, *, limit):
                test.store.archive_task_state(test.scope, test.lease, note.id)
                return [note.id]
        result = preload(self.store, self.scope, 'next', 'release', ranker=Delayed())
        self.assertEqual(result['entries'], [])

    def test_registered_agent_can_read_a_budgeted_memory_packet_through_context_tools(self):
        from contextrail import ContextTools
        from contextrail.errors import InvalidRequest
        text = 'Archive the release as TAR.'
        self.note(self.source('release-log', text), text)
        self.rebuild()
        tools = ContextTools(self.store, self.scope, 'next', max_read_bytes=1024)
        listed = {tool['name']: tool for tool in tools.definitions()}
        self.assertIn('context.memory_preload', listed, 'Client cannot discover the read operation')
        packet = tools.call(listed['context.memory_preload']['name'], {'query': 'release', 'budget': 512})
        self.assertEqual([e['text'] for e in packet['entries']], [text])
        with self.assertRaises(InvalidRequest):
            tools.call('context.memory_preload', {'query': 'release', 'budget': 1025})

    def test_compact_format_spends_budget_on_citable_whole_lines_and_rechecks_withdrawal(self):
        from contextrail import ContextTools
        text = 'The release package must retain the directory.'
        item = self.note(self.source('registered-release-contract', text), text)
        self.rebuild()
        baseline = self.read('release', 165)
        self.assertEqual(baseline['entries'], [])
        packet = self.cli('memory-preload', '--query', 'release', '--form', 'compact', '--response-bytes', '165', session='next')
        self.assertLessEqual(len(canonical(packet).encode()), 165)
        self.assertEqual([x['text'] for x in packet['evidence']], [text])
        ref = packet['evidence'][0]['ref']
        tools = ContextTools(self.store, self.scope, 'next')
        result = tools.call('context.memory_source', {'ref': ref})
        self.assertEqual(result['source']['name'], 'registered-release-contract')
        self.assertEqual(result['text'], text)
        self.assertEqual(self.cli('memory-source', '--ref', ref, session='stranger', success=False), 'access_denied')
        self.cli('project-init', '--task', 'other', '--objective', 'Different scope', session='next')
        self.assertEqual(self.cli('memory-source', '--task', 'other', '--ref', ref, session='next', success=False), 'not_found')
        self.store.archive_task_state(self.scope, self.lease, item.id)
        self.assertEqual(self.cli('memory-source', '--ref', ref, session='next', success=False), 'not_found')

    def test_versioned_feedback_counts_delivery_use_and_attributed_results_separately(self):
        text = 'The release requires an owner.'
        source = self.source('decision', text)
        old = self.note(source, text)
        self.rebuild()
        def handle():
            packet = self.cli('memory-preload', '--query', 'release', '--form', 'compact', session='next')
            return packet['evidence'][0]['ref']
        ref = handle()
        def record(stage, req, *flags, success=True):
            return self.cli('memory-feedback', stage, '--epoch', '0', '--delivery', req, '--ref', ref, *flags, success=success)
        def report(h):
            return self.cli('memory-feedback-report', '--epoch', '0', '--ref', h)
        stats = report(ref)
        self.assertEqual((stats['delivered'], stats['used'], stats['failed']), (0, 0, 0))
        for i in range(3):
            delivery = f'action-{i}'
            proof = self.source(f'trace-{i}', f'Attempt {i}: receiver applied this revision and the verified action failed.')
            obs = ('--observation-ref', canonical(asdict(proof)))
            for _ in range(2):
                record('delivered', delivery, '--receiver', 'next')
            self.assertEqual(record('outcome', delivery, '--result', 'failure', *obs, success=False), 'conflict')
            for _ in range(2):
                record('used', delivery, *obs)
                record('outcome', delivery, '--result', 'failure', *obs)
        stats = report(ref)
        self.assertEqual((stats['delivered'], stats['used'], stats['failed'], stats['successful']), (3, 3, 3, 0))
        self.assertTrue(stats['review_recommended'])
        self.assertEqual([row['delivery'] for row in stats['recent_outcomes']], ['action-2','action-1','action-0'])
        self.assertEqual(self.store.get(self.scope, type(source)(**stats['recent_outcomes'][0]['observation'])).content.decode(),
                         'Attempt 2: receiver applied this revision and the verified action failed.')
        self.assertEqual(handle(), ref, 'A review recommendation must not suppress the current instruction')
        self.assertEqual(record('outcome', 'action-0', '--result', 'success', *obs, success=False), 'conflict')
        updated = 'The release requires two owners.'
        self.note(self.source('decision', updated, 1), updated, supersedes=(old.id,))
        self.rebuild()
        new = handle()
        self.assertNotEqual(new, ref)
        self.assertEqual(report(new)['delivered'], 0)
        self.assertFalse(report(new)['review_recommended'])
        self.assertTrue(report(ref)['review_recommended'])
        self.assertEqual(record('delivered', 'unseen-withdrawn', '--receiver', 'next', success=False), 'not_found')

    def test_feedback_cannot_attribute_use_to_an_unsent_item_or_mutate_as_a_reader(self):
        for n in ('release A', 'release B'):
            self.note(self.source(n, n), n)
        self.rebuild()
        packet = self.cli('memory-preload', '--query', 'release', '--form', 'compact', session='next')
        a,b = [e['ref'] for e in packet['evidence']]
        trace = canonical(asdict(self.source('receipt', 'Human reviewer checked the cited release card.')))
        self.cli('memory-feedback', 'delivered', '--epoch', '0', '--delivery', 'r', '--ref', a, '--receiver', 'next')
        self.assertEqual(self.cli('memory-feedback', 'used', '--epoch', '0', '--delivery', 'r', '--ref', b,
                                  '--observation-ref', trace, success=False), 'conflict')
        self.assertEqual(self.cli('memory-feedback', 'used', '--epoch', '0', '--delivery', 'r', '--ref', a,
                                  '--observation-ref', trace, session='next', success=False), 'access_denied')
        self.assertEqual(self.cli('memory-feedback', 'delivered', '--epoch', '0', '--delivery', 'r', '--ref', b,
                                  '--receiver', 'next', success=False), 'conflict')

    def test_the_original_instruction_cannot_attest_use_and_equivalent_receipt_ranges_count_once(self):
        text = 'A release requires a recorded approval.'
        original = self.source('policy', text)
        self.note(original, text)
        self.rebuild()
        h = self.cli('memory-preload', '--query', 'release', '--form', 'compact', session='next')['evidence'][0]['ref']
        for delivery in ('request-one', 'request-two'):
            self.cli('memory-feedback', 'delivered', '--epoch', '0', '--delivery', delivery, '--ref', h, '--receiver', 'next')
        def used(delivery, proof, success=True):
            return self.cli('memory-feedback', 'used', '--epoch', '0', '--delivery', delivery, '--ref', h,
                            '--observation-ref', canonical(asdict(proof)), success=success)
        self.assertEqual(used('request-one', original, success=False), 'invalid_request')
        evidence = 'Receiver applied the rule in action one.'
        proof = self.source('use-proof', evidence)
        used('request-one', proof)
        exact = type(proof)(proof.name, proof.revision, 0, len(evidence.encode()))
        self.assertFalse(used('request-one', exact)['recorded'])
        self.assertEqual(used('request-two', exact, success=False), 'conflict')
