"""The host masks old original-backed output and gates actual summary work."""
import json
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest

from contextrail import Compiler, ContextController, ContextTools, RequestBudget, Scope, Selection, Store, Target
from contextrail.compaction import CompactionLifecycle, SummaryDraft
from contextrail.evaluation.agent import MinimalApiAgent
from contextrail.evaluation.models import ModelReply, ModelUsage, ToolCall
from contextrail.evaluation.tasks import Evidence, StressTask


class HistoryPolicy(unittest.TestCase):
    maxDiff = 1000
    def test_sdk_loop_retains_old_tool_call_with_exact_reference_and_latest_body(self):
        case = self
        body = 'SOURCE-ORIGINAL ' + 'long evidence ' * 700
        class Reader:
            provider = 'fixture'; model = 'history-reader'
            calls = 0
            def complete(self, messages, tools):
                self.calls += 1
                if self.calls <= 2:
                    return ModelReply('', (ToolCall('read-'+str(self.calls), 'context.get', {'name':'source','revision':1}),),
                                      usage=ModelUsage(100, 2), retries=0)
                rows = {r['tool_call_id']:r for r in messages if r['role']=='tool'}
                case.assertIn('read-1', tuple(rows), 'The old observation must retain a recoverable reference and protocol pairing.')
                old = json.loads(rows['read-1']['content'])
                case.assertEqual(old.get('reader'), 'context.get')
                case.assertEqual(old['ref']['name'], 'source')
                case.assertNotIn(body, rows['read-1']['content'])
                case.assertIn(body, rows['read-2']['content'])
                return ModelReply('{"facts":["SOURCE-ORIGINAL"]}', usage=ModelUsage(100, 2), retries=0)
        task = StressTask('masking', 'History', 'Read the original twice', ('SOURCE-ORIGINAL',),
                          (Evidence('source', body, fact='SOURCE-ORIGINAL'),))
        self.assertTrue(MinimalApiAgent(Reader(), context_budget=20000).run(task, 'C').success)

    def test_unbacked_outputs_user_corrections_and_current_exchange_remain_intact(self):
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder)/'rail.sqlite') as store:
            scope = Scope('t','p','b','task'); target=Target('owner','local','fixture')
            lease=store.create_task(scope,target,'Preserve corrections',allowed_providers=('local',))
            ref=store.put(scope,lease,'source',b'Original '*900,expected_revision=0)
            snap=store.snapshot(scope,lease,(Selection(ref),))
            controller=ContextController(Compiler(store),scope,snap,'owner',budget=RequestBudget(20000))
            real=ContextTools(store,scope,'owner').call('context.get',asdict(ref))
            messages=[{'role':'user','content':'Keep the negative clause.'},
                {'role':'assistant','tool_calls':[{'id':'old','function':{'name':'context.get'}}]},
                {'role':'tool','tool_call_id':'old','content':json.dumps(real)},
                {'role':'assistant','tool_calls':[{'id':'unbacked','function':{'name':'workspace.run'}}]},
                {'role':'tool','tool_call_id':'unbacked','content':'This error is only present here.'},
                {'role':'assistant','tool_calls':[{'id':'latest','function':{'name':'context.get'}}]},
                {'role':'tool','tool_call_id':'latest','content':json.dumps(real)}]
            projected=controller.mask_history(messages)
            self.assertEqual(projected[0],messages[0]);self.assertEqual(projected[4:],messages[4:])
            masked=json.loads(projected[2]['content'])
            read=ContextTools(store,scope,'owner').call(masked['reader'],masked['ref'])
            self.assertEqual(read['content'],real['content'])
            self.assertEqual(messages[2]['content'],json.dumps(real), 'Projection cannot overwrite original host history.')
            # A tool-shaped claim that is not in its cited original is evidence
            # in its own right; replacing it would erase the discrepancy.
            altered={**real,'content':real['content']+'Unbacked extra assertion.'}
            messages[2]['content']=json.dumps(altered)
            self.assertEqual(controller.mask_history(messages)[2],messages[2])

    def test_same_slice_from_another_task_or_an_unbound_reader_keeps_its_original(self):
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder)/'rail.sqlite') as store:
            prefix = b'Shared excerpt ' * 120
            current = Scope('t', 'p', 'b', 'current')
            previous = Scope('t', 'p', 'b', 'previous')
            results = {}
            for scope in (current, previous):
                lease = store.create_task(scope, Target('owner', 'local', 'fixture'),
                                          'Read the source', allowed_providers=('local',))
                ref = store.put(scope, lease, 'source', prefix + scope.task.encode(), expected_revision=0)
                reader = ContextTools(store, scope, 'owner')
                results[scope] = reader.call('context.get', {**asdict(ref), 'end': len(prefix)})
                if scope == current:
                    snap = store.snapshot(scope, lease, (Selection(ref),))
            controller = ContextController(Compiler(store), current, snap, 'owner', budget=RequestBudget(20000))
            current_result = results[current]
            legacy = {k: v for k, v in current_result.items() if k != 'scope_key'}
            cases = [('foreign result', results[previous], {}),
                     ('unbound result', legacy, {}),
                     ('foreign call', current_result, {'scope_key': previous.key})]
            for label, result, extra in cases:
                with self.subTest(label=label):
                    arguments = json.dumps({**result['ref'], **extra})
                    messages = [
                        {'role':'assistant', 'tool_calls':[{'id':'old', 'function':{
                            'name':'context.get', 'arguments':arguments}}]},
                        {'role':'tool', 'tool_call_id':'old', 'content':json.dumps(result)},
                        {'role':'assistant', 'tool_calls':[{'id':'latest', 'function':{'name':'workspace.run'}}]},
                        {'role':'tool', 'tool_call_id':'latest', 'content':'Done'}]
                    self.assertEqual(controller.mask_history(messages)[1]['content'], messages[1]['content'])
            messages[0]['tool_calls'][0]['function']['arguments'] = json.dumps(current_result['ref'])
            messages[1]['content'] = json.dumps(current_result)
            masked = json.loads(controller.mask_history(messages)[1]['content'])
            reader = ContextTools(store, current, 'owner')
            self.assertEqual(reader.call(masked['reader'], masked['ref'])['content'], prefix.decode())
            self.assertEqual(masked['artifact_bytes'], len(prefix) + len(current.task))
            self.assertEqual(masked['media_type'], current_result['media_type'])

    def test_summary_generator_is_not_called_until_net_gain_and_semantic_gate(self):
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder)/'rail.sqlite') as store:
            scope=Scope('t','p','b','task');lease=store.create_task(scope,Target('owner','local','fixture'),'Preserve the prohibition',allowed_providers=('local',))
            ref=store.put(scope,lease,'rule',b'Never erase originals.',expected_revision=0)
            snap=store.snapshot(scope,lease,(Selection(ref,required=True),))
            calls=[]
            def validate(draft):
                self.assertIn('Never erase originals.',draft.text)
            def generate():
                calls.append('model')
                return SummaryDraft(scope,snap,'Rule','Never erase originals.',(ref,))
            lifecycle=CompactionLifecycle(store,validate=validate)
            proposal={'action':'compaction','trigger':'budget_pressure','unit':'tokens',
                      'before_input':1000,'after_input':900,'future_turns':1,'generation_cost':200,
                      'validation_cost':0,'expected_recovery_cost':0,'cache_loss_cost':0,'cache_write_cost':0}
            kept=lifecycle.generate_if_efficient(scope,lease,snap,proposal,generate)
            self.assertEqual(kept['status'],'kept_current');self.assertEqual(calls,[])
            unknown={**proposal,'future_turns':None}
            self.assertEqual(lifecycle.generate_if_efficient(scope,lease,snap,unknown,generate)['status'],'kept_current')
            self.assertEqual(calls,[])
            proposal['future_turns']=10
            completed=lifecycle.generate_if_efficient(scope,lease,snap,proposal,generate)
            self.assertEqual(completed['status'],'completed');self.assertEqual(calls,['model'])
            self.assertEqual(store.get(scope,ref).content,b'Never erase originals.')

    def test_rejected_summary_keeps_the_exact_original_and_closes_preparation(self):
        with tempfile.TemporaryDirectory() as folder, Store(Path(folder)/'rail.sqlite') as store:
            scope=Scope('t','p','b','reject')
            lease=store.create_task(scope,Target('owner','local','fixture'),'Retain the constraint',allowed_providers=('local',))
            ref=store.put(scope,lease,'rule',b'Never erase originals.',expected_revision=0)
            snap=store.snapshot(scope,lease,(Selection(ref,required=True),))
            prepared=[]
            def validate(draft):
                if 'Never erase originals.' not in draft.text:raise ValueError('Lost prohibition')
            lifecycle=CompactionLifecycle(store,before=lambda c:prepared.append(c.id),validate=validate)
            proposal={'action':'compaction','trigger':'budget_pressure','unit':'tokens',
                      'before_input':1000,'after_input':100,'future_turns':2,'generation_cost':20,
                      'validation_cost':0,'expected_recovery_cost':0,'cache_loss_cost':0,'cache_write_cost':0}
            with self.assertRaisesRegex(ValueError,'Lost prohibition'):
                lifecycle.generate_if_efficient(scope,lease,snap,proposal,
                    lambda:SummaryDraft(scope,snap,'Unsafe','Erase originals.',(ref,)))
            self.assertEqual(store.compaction(scope,prepared[0]).phase,'aborted')
            self.assertEqual(store.get(scope,ref).content,b'Never erase originals.')
            self.assertEqual(store.compaction_attempts(scope,prepared[0])[0]['status'],'rejected')


if __name__ == '__main__':
    unittest.main()
