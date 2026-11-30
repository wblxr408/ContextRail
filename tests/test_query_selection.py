"""Query selection must deliver usable, snapshot-bound original evidence."""

from dataclasses import asdict
import json

from contextrail import ChunkedEvidenceSelector, ContextTools, Ref, Selection, SelectionGroup
from contextrail.errors import InvalidRequest
from .common import RailTest
from . import test_claude_mem_compact
from contextrail import Lease, Store
import unittest
import asyncio
import tomllib
from pathlib import Path


class QuerySelectionTests(RailTest):
    def compile_query(self, sid, query, **options):
        try:
            return self.compiler.compile(self.scope, sid, self.a.session, query=query, budget=options.pop('budget', 6000), **options)
        except TypeError:
            self.fail('The compiled evidence must use the current query.')

    def texts(self, packet):
        value = json.loads(packet.body)
        return '\n'.join(row['text'] for row in value.get('stable_evidence', []) + value['evidence'])

    def test_query_selects_function_with_imports_before_irrelevant_high_priority_page(self):
        hard = self.put('contract', b'Preserve rounding policy.')
        code = self.put('calculator.py', b'import math\n\ndef calculate(value):\n    return math.ceil(value)\n\n'
                        + b'def unrelated():\n    return "' + b'x' * 12000 + b'"\n')
        irrelevant = self.put('old-log', b'unrelated history ' * 400)
        sid = self.snapshot(Selection(hard, required=True), Selection(code), Selection(irrelevant, priority=10000))
        packet = self.compile_query(sid, 'calculate', prefer_frequent_reads=True)
        text = self.texts(packet)
        self.assertIn('return math.ceil(value)', text)
        self.assertIn('import math', text)
        self.assertIn('Preserve rounding policy.', text)
        self.assertNotIn('def unrelated', text)
        self.assertNotIn('unrelated history', text)
        for ref in packet.included:
            self.assertEqual(self.store.get(self.scope, ref).content.decode(),
                             next(row['text'] for row in json.loads(packet.body)['evidence'] if row['ref'] == asdict(ref)))

    def test_chunked_selection_on_authorized_range_uses_absolute_utf8_offsets(self):
        prefix = 'outside: secret退款金额\n\n'.encode()
        wanted = '授权范围：退款金额为42元。\n\n'.encode()
        source = self.put('facts.txt', prefix + wanted + 'outside tail'.encode())
        allowed = Ref(source.name, 1, len(prefix), len(prefix) + len(wanted))
        try:
            plan = ChunkedEvidenceSelector(self.store).select(self.scope, '退款金额', candidate_refs=(allowed,))
        except TypeError:
            self.fail('Query selection must accept an exact authorized candidate range.')
        self.assertTrue(plan.ranked)
        for ranked in plan.ranked:
            self.assertGreaterEqual(ranked.chunk.ref.start, allowed.start)
            self.assertLessEqual(ranked.chunk.ref.end, allowed.end)
            self.assertIn('退款金额为42元', self.store.get(self.scope, ranked.chunk.ref).content.decode())
        packet = self.compile_query(self.snapshot(Selection(allowed)), '退款金额')
        self.assertIn('退款金额为42元', self.texts(packet))
        self.assertNotIn('secret', self.texts(packet))

    def test_atomic_group_keeps_all_conditions_even_when_only_one_member_matches(self):
        root = self.put('refund', b'refund retries are permitted')
        condition = self.put('condition', b'only after checking transaction status')
        sid = self.store.snapshot(self.scope, self.lease, (Selection(root), Selection(condition)),
                                  groups=(SelectionGroup('refund-rule', (root, condition)),))
        packet = self.compile_query(sid, 'refund')
        self.assertEqual(set(packet.included), {root, condition})

    def test_no_match_does_not_substitute_unrelated_or_out_of_snapshot_source(self):
        hard = self.put('contract', b'Keep current constraints.')
        old = self.put('old', b'An unrelated previous task.')
        self.put('outside', b'The unselected zebracode answer is 91.')
        sid = self.snapshot(Selection(hard, required=True), Selection(old))
        packet = self.compile_query(sid, 'zebracode')
        self.assertEqual(packet.included, (hard,))
        self.assertEqual(json.loads(packet.body)['task']['query_selection']['matches'], 0)
        self.assertIn(old, packet.omitted)

    def test_explicit_recovery_survives_a_different_query(self):
        evidence = self.put('evidence', b'keep recovered rule\n\n' + b'x' * 9000)
        other = self.put('answer', b'answer=42')
        recovered = Ref(evidence.name, 1, 0, len(b'keep recovered rule\n'))
        sid = self.snapshot(Selection(evidence), Selection(other))
        packet = self.compile_query(sid, 'answer', requested=(recovered,))
        self.assertIn('keep recovered rule', self.texts(packet))
        self.assertIn('answer=42', self.texts(packet))

    def test_query_budget_never_keeps_function_without_required_import(self):
        code = self.put('calculator.py', b'import ' + b'm' * 7000 + b'\n\ndef calculate(value):\n    return value\n')
        sid = self.snapshot(Selection(code))
        packet = self.compile_query(sid, 'calculate', budget=4500)
        self.assertNotIn('def calculate', self.texts(packet))
        self.assertTrue(packet.omitted)

    def test_model_facing_brief_accepts_query_and_returns_exact_relevant_span(self):
        source = self.put('facts.md', b'# unrelated\n' + b'x' * 10000 + b'\n# refund\nrefund limit is 42\n')
        sid = self.snapshot(Selection(source))
        try:
            result = ContextTools(self.store, self.scope, self.a.session).call('context.brief',
                        {'snapshot': sid, 'query': 'refund', 'budget': 7000})
        except InvalidRequest:
            self.fail('The actual read tool must expose query-aware evidence selection.')
        rows = result['required'] + result['optional']
        delivered = [row for row in rows if row.get('tier') == 'L2']
        self.assertTrue(delivered)
        self.assertIn('refund limit is 42', '\n'.join(row['text'] for row in delivered))
        self.assertNotIn('# unrelated', '\n'.join(row.get('text', '') for row in rows))

    def test_selected_python_keeps_decorators_constants_and_transitive_helpers(self):
        code = self.put('calculate.py', b'FACTOR = 2\n\ndef decorate(fn):\n    return fn\n\n'
                        b'def helper(value):\n    return value * FACTOR\n\n'
                        b'@decorate\ndef calculate(value):\n    return helper(value)\n\n'
                        b'def unrelated():\n    return "' + b'x' * 9000 + b'"\n')
        packet = self.compile_query(self.snapshot(Selection(code)), 'calculate', budget=7000)
        rows = sorted(json.loads(packet.body)['evidence'], key=lambda row: row['ref']['start'])
        selected = '\n'.join(row['text'] for row in rows)
        self.assertIn('@decorate', selected)
        self.assertIn('FACTOR = 2', selected)
        namespace = {}
        exec(selected, namespace)
        self.assertEqual(namespace['calculate'](21), 42)
        self.assertNotIn('def unrelated', selected)

    def test_markdown_preface_can_supply_answer_before_the_first_heading(self):
        source = self.put('policy.md', b'Refund eligibility requires receipt.\n\n# Unrelated\n' + b'x' * 9000)
        packet = self.compile_query(self.snapshot(Selection(source)), 'eligibility')
        self.assertIn('Refund eligibility requires receipt.', self.texts(packet))

    def test_required_import_does_not_make_an_optional_function_mandatory(self):
        source = self.put('calculator.py', b'import math\n\ndef calculate(value):\n    return math.ceil(value) # '
                          + b'x' * 10000 + b'\n')
        imports = Ref(source.name, 1, 0, len(b'import math\n'))
        packet = self.compile_query(self.snapshot(Selection(imports, required=True), Selection(source)), 'calculate', budget=4000)
        self.assertIn('import math', self.texts(packet))
        self.assertNotIn('def calculate', self.texts(packet))

    def test_relevant_brief_span_is_not_hidden_behind_unmatched_high_priority_directory(self):
        unrelated = [self.put('old-' + str(index), b'unrelated old content') for index in range(25)]
        target = self.put('answer.md', b'# needle\nneedle answer is 42.\n')
        sid = self.snapshot(*(Selection(ref, priority=1000000) for ref in unrelated), Selection(target))
        packet = self.compiler.brief(self.scope, sid, self.a.session, query='needle', budget=7000, limit=5)
        self.assertIn('needle answer is 42.', packet.body)

    def test_leading_python_comment_remains_searchable_as_exact_original_text(self):
        source = self.put('main.py', b'# Migration requires an explicit maintenance window.\n\ndef run():\n    pass\n')
        packet = self.compile_query(self.snapshot(Selection(source)), 'migration')
        self.assertIn('Migration requires an explicit maintenance window.', self.texts(packet))


class NativeQuerySelectionTests(unittest.TestCase):
    def test_native_hook_uses_prompt_and_punctuation_only_prompt_retains_hard_constraints(self):
        fixture = test_claude_mem_compact.CompactAssistance()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with Store(fixture.database) as store:
            original = store.load_snapshot(fixture.scope, fixture.exported['snapshot'])
            source = store.put(fixture.scope, Lease('owner', 0), 'answers.md',
                               b'# Unrelated\n' + b'x' * 18000 + b'\n# refund\nRefund limit is 42.\n', expected_revision=0)
            selections = tuple(Selection(Ref(**row['ref']), required=row['required'], priority=row['priority'],
                                         current=row['current'], cache_stable=row.get('cache_stable', False))
                               for row in original['evidence'])
            fixture.exported['snapshot'] = store.snapshot(fixture.scope, Lease('owner', 0), (*selections, Selection(source)))
        layout = fixture.prepare()
        async def read_packet():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            profile = layout['clients']['codex']
            server = tomllib.loads(Path(profile['mcp_config']).read_text(encoding='utf-8'))['mcp_servers']['contextrail']
            params = StdioServerParameters(command=server['command'], args=server['args'], cwd=str(fixture.workspace))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    packet = await client.call_tool('context.packet', {'snapshot': fixture.exported['snapshot'], 'query': 'refund'})
                    self.assertFalse(packet.isError)
                    value = json.loads(packet.content[0].text)
                    self.assertIn('Refund limit is 42.', '\n'.join(row['text'] for row in value['context']['evidence']))
                    rejected = await client.call_tool('context.packet', {'snapshot': fixture.exported['snapshot'], 'query': 'x' * 2049})
                    self.assertTrue(rejected.isError)
        asyncio.run(read_packet())
        result = fixture.event('codex', 'UserPromptSubmit', prompt='refund', turn_id='query-turn')
        text = result['hookSpecificOutput']['additionalContext']
        self.assertIn('Refund limit is 42.', text)
        self.assertNotIn('# Unrelated', text)
        self.assertIn(fixture.quote, text)
        punctuation = fixture.event('claude', 'UserPromptSubmit', prompt='?', turn_id='punctuation')
        self.assertIn(fixture.quote, punctuation['hookSpecificOutput']['additionalContext'])
