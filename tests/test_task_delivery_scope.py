"""Consumer contracts for personal memory, file reminders and task delivery."""
from contextlib import closing
import json
import sqlite3
import sys
import unittest

from contextrail import Lease, Ref, Selection, SelectionGroup, Store
from contextrail.source_events import workspace_key
from tests import test_claude_mem_compact as compact
from tests import test_claude_mem_file_history as fixtures


class TaskDeliveryScope(unittest.TestCase):
    def setUp(self):
        self.history = fixtures.FileHistory()
        self.history.setUp()
        self.addCleanup(self.history.doCleanups)
        self.f = self.history.f

    def configure(self, mode):
        registry = json.loads(self.f.registry.read_bytes())
        for binding in registry['bindings']:
            binding['native_session_binding'] = mode
        self.f.registry.write_text(json.dumps(registry), encoding='utf-8')

    def test_explicit_submission_does_not_recover_a_task_from_cwd(self):
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                result = self.f.event(client, 'UserPromptSubmit', session_id='unrelated', prompt='整理本周笔记')
                self.assertEqual(list(result), [])

    def test_an_unbound_submit_uses_personal_memory_not_the_task_override(self):
        def existing_memory(source):
            answer = {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
                      'additionalContext': json.dumps({'evidence': [source]})}}
            return {'command': [sys.executable, '-c', f'print({json.dumps(answer)!r})']}

        registry = json.loads(self.f.registry.read_bytes())
        registry['memory'] = existing_memory(17)
        for binding in registry['bindings']:
            binding['memory'] = existing_memory(51)
        self.f.registry.write_text(json.dumps(registry), encoding='utf-8')
        response = self.f.cli('host-hook', '--registry', self.f.registry, '--client', 'codex', input={
            'hook_event_name': 'UserPromptSubmit', 'session_id': 'claude-native',
            'cwd': str(self.f.workspace), 'prompt': '整理本周笔记'})
        answer = json.loads(response['hookSpecificOutput']['additionalContext'])
        self.assertEqual(answer.get('evidence'), [17])

    def test_child_cannot_inherit_a_root_task_on_submit(self):
        self.configure('current_hook')
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                result = self.f.event(client, 'UserPromptSubmit', agent_id='nested', prompt='排查引用')
                self.assertEqual(list(result), [])

    def test_fresh_file_reads_work_without_a_task_even_after_compaction(self):
        self.configure('current_files')
        source = self.history.observation('retained-note', '修正多语查询的分词范围')
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                session = client + '-fresh'
                self.assertEqual(self.f.event(client, 'UserPromptSubmit', session_id=session, prompt='整理笔记'), {})
                self.f.event(client, 'PostCompact', session_id=session)
                with closing(sqlite3.connect(self.f.home / 'state.sqlite')) as db:
                    db.execute('INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) '
                               'VALUES(?,?,?,?,?,?,?)', (client+'-cycle', workspace_key(self.f.workspace), client,
                               session, 'lifecycle', 'context.compacted', '{}'))
                    db.commit()
                self.assertEqual(self.f.event(client, 'SessionStart', session_id=session, source='compact'), {})
                self.assertEqual(self.f.event(client, 'PostToolUse', session_id=session), {})
                read = dict(session_id=session, tool_name='Read', tool_input={'file_path': str(self.history.file)})
                first = self.f.event(client, 'PreToolUse', **read)
                history = json.loads(first['hookSpecificOutput']['additionalContext'])
                self.assertEqual([r['source_event'] for r in history['entries']], [source])
                again = self.f.event(client, 'PreToolUse', **read)
                self.assertNotIn('hookSpecificOutput', again)
        with Store(self.f.database) as store:
            task_events = {'native_compact.pending', 'native_compact.prepared', 'native_context.returned'}
            self.assertEqual([r['kind'] for r in store.events(self.f.scope) if r['kind'] in task_events], [])

    def test_registered_sessions_recover_once_and_stay_bound_to_their_client(self):
        self.configure('current_files')
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                other = 'codex-native' if client == 'claude' else 'claude-native'
                self.assertEqual(self.f.event(client, 'UserPromptSubmit', session_id=other, prompt='继续'), {})
                prompt = self.f.event(client, 'UserPromptSubmit', prompt='继续')
                original = json.loads(prompt['hookSpecificOutput']['additionalContext'])
                self.assertEqual(original['task']['task_id'], self.f.scope.task)
                self.f.event(client, 'PostCompact')
                self.f.capture_compact(client, client + '-bound')
                recovered = self.f.event(client, 'SessionStart', source='compact')
                packet = json.loads(recovered['hookSpecificOutput']['additionalContext'])
                self.assertEqual(packet['recovery']['source_event'], client + '-bound')
                self.assertEqual(packet['task']['snapshot'], original['task']['snapshot'])
                self.assertEqual(self.f.event(client, 'UserPromptSubmit', prompt='继续'), {})

    def test_old_pending_work_cannot_override_a_fresh_session_or_an_unrelated_tool(self):
        self.configure('current_hook')
        self.f.event('codex', 'PostCompact', session_id='fresh')
        self.configure('current_files')
        self.assertEqual(self.f.event('codex', 'PreToolUse', session_id='fresh',
                                      tool_name='ListTasks', tool_input={}), {})
        self.assertEqual(self.f.event('codex', 'UserPromptSubmit', session_id='fresh', prompt='分析索引'), {})
        self.assertEqual(self.f.event('codex', 'PostToolUse', session_id='fresh'), {})
        with Store(self.f.database) as store:
            events = [r['kind'] for r in store.events(self.f.scope)
                      if r['metadata'].get('native_session') == 'fresh']
        self.assertEqual(events, ['native_compact.pending'])

    def test_unseen_file_has_no_reminder_in_a_fresh_conversation(self):
        self.configure('current_files')
        self.assertEqual(self.f.event('claude', 'PreToolUse', session_id='new-topic', tool_name='Read',
                                     tool_input={'file_path': str(self.history.file)}), {})


class AutomaticEvidence(unittest.TestCase):
    def setUp(self):
        self.f = f = compact.CompactAssistance()
        f.setUp()
        self.addCleanup(f.doCleanups)
        with Store(f.database) as store:
            owner = Lease('owner', 0)
            base = store.load_snapshot(f.scope, f.exported['snapshot'])
            sources = [Selection(Ref(**row['ref']), required=row['required'], priority=row['priority'],
                                 current=row['current'], cache_stable=row.get('cache_stable', False))
                       for row in base['evidence']]
            texts = {'manual.md': '为什么改用新的编辑器？', 'support.md': '我想知道为什么退出。',
                     'grouping.md': '聚类按文档而非片段计算。', 'recovery.md': '阅读过期材料后重新评估。',
                     'guide.md': 'What can I do for the user?', 'tokens.md': 'input_tokens 缺报时单独列出。',
                     'messages.md': '消息可以使用旧的缓存。',
                     'billing.md': 'output_tokens_estimate 可以展示。',
                     'delivery.md': '记录重复注入的片段。',
                     'queue.md': '失败允许重新提交。',
                     'instructions.md': '原因和版本分别展示。',
                     'branch.md': 'main 是个人知识库。',
                     'workflow.md': '可选的工作流使用 skill 读取历史。',
                     'old.md': '重新评估文档时效。',
                     'index.md': '建立按页索引。',
                     'other.md': '外部仓库的设计记录。',
                     'progress.md': '已完成清理和升级，记录成功次数。',
                     'policy.md': '禁止直接推送。',
                     'large.md': '确认回复时间，核对办理事项。' * 160,
                     'window.md': '上下文窗口支持查看前后行。'}
            texts.update({f'faq-{i}.md': f'知识管理常见操作 {i}' for i in range(8)})
            for name, body in texts.items():
                sources.append(Selection(store.put(f.scope, owner, name, body.encode(), expected_revision=0)))
            f.exported['snapshot'] = store.snapshot(f.scope, owner, tuple(sources))
        f.prepare()

    def submit(self, text):
        result = self.f.event('codex', 'UserPromptSubmit', prompt=text)
        return json.loads(result.get('hookSpecificOutput', {}).get('additionalContext', '{}'))

    def optional(self, packet):
        return [row['ref']['name'] for row in packet['task']['context']['evidence'] if not row['required']]

    def test_question_words_do_not_beat_the_specific_subject(self):
        self.submit('查阅 input_tokens')
        sample = self.submit('为什么知识聚类太散？')
        self.assertEqual(self.optional(sample), ['grouping.md'])
        self.assertEqual(self.submit('能帮我看一下聚类吗？'), {})
        self.assertEqual(self.submit('我想知道为什么'), {})

    def test_filler_only_prompt_and_recovery_preserve_required_sources_only(self):
        initial = self.submit('What can I do?')
        self.assertEqual(initial['task']['task_id'], self.f.scope.task)
        self.assertEqual(self.optional(initial), [])
        self.f.event('codex', 'PostCompact')
        self.f.capture_compact('codex', 'cycle-without-a-question')
        result = self.f.event('codex', 'SessionStart', source='compact')
        restored = json.loads(result['hookSpecificOutput']['additionalContext'])
        self.assertEqual(restored['task']['required_ids'], initial['task']['required_ids'])
        self.assertEqual(self.optional(restored), [])
        self.assertEqual(self.optional(self.submit('What is input_tokens?')), ['tokens.md'])

    def test_automatic_selection_limits_broad_hits_but_explicit_search_is_complete(self):
        from contextrail.bridge import BridgeEvidence
        initial = self.submit('知识管理')
        picked = self.optional(initial)
        self.assertGreater(len(picked), 0)
        self.assertLessEqual(len(picked), 3)
        with Store(self.f.database) as store:
            explicit = BridgeEvidence(store, self.f.scope, 'owner').packet(
                initial['task']['snapshot'], query='知识管理', budget=65536)
        names = {row['ref']['name'] for row in explicit['context']['evidence']}
        self.assertTrue({f'faq-{i}.md' for i in range(8)} <= names)

    def test_an_identifier_cannot_fall_back_to_unrelated_words_or_a_longer_field(self):
        self.submit('查阅过期材料')
        self.assertEqual(self.submit('消息里 output_tokens 可以折算吗？'), {})
        self.assertEqual(self.optional(self.submit('消息里 input_tokens 可以折算吗？')), ['tokens.md'])
        self.assertEqual(self.optional(self.submit('请查 output_tokens_estimate')), ['billing.md'])

    def test_two_distinct_subject_terms_outweigh_overlapping_bigrams(self):
        names = self.optional(self.submit('为什么上下文重复注入？'))
        self.assertEqual(names, ['delivery.md'])

    def test_conversational_followup_is_not_a_topic(self):
        self.submit('查阅过期材料')
        self.assertEqual(self.submit('可以直接做'), {})
        self.assertEqual(self.submit('我希望我们可以继续实现'), {})

    def test_one_weak_overlap_does_not_attach_a_task_to_a_different_request(self):
        self.submit('查阅过期材料')
        self.assertEqual(self.submit('把这个操作录制成视频，添加开场字幕和旁白'), {})
        self.assertEqual(self.submit('帮我整理讲座，找一下 Hindsight 和 claude-mem 的知识管理思路'), {})

    def test_unmatched_subject_does_not_fall_back_to_a_shared_action(self):
        self.submit('查阅过期材料')
        self.assertEqual(self.submit('是否提交了比赛'), {})
        self.assertEqual(self.submit('把收款原因填到 Word 的补充说明栏，给我一份可以签字的版本'), {})

    def test_an_oversize_optional_table_remains_available_on_demand(self):
        from contextrail.bridge import BridgeEvidence
        registry = json.loads(self.f.registry.read_bytes())
        for binding in registry['bindings']:
            binding['context_bytes'] = 20000
        self.f.registry.write_text(json.dumps(registry), encoding='utf-8')
        initial = self.submit('确认回复时间')
        self.assertEqual(self.optional(initial), [])
        with Store(self.f.database) as store:
            result = BridgeEvidence(store, self.f.scope, 'owner').packet(
                initial['task']['snapshot'], query='确认回复时间', budget=65536)
        table = next(row for row in result['context']['evidence'] if row['ref']['name'] == 'large.md')
        self.assertEqual(len(table['text']), 160 * len('确认回复时间，核对办理事项。'))

    def test_shared_names_and_generic_actions_are_not_joint_evidence(self):
        self.submit('查阅过期材料')
        for text in ['合并到main', '使用强化后的skill做视频的录制和制作优化美化', '重新建立仓库', '是否完成了推送']:
            with self.subTest(prompt=text):
                self.assertEqual(self.submit(text), {})


class NativeGroupBudget(unittest.TestCase):
    def test_budget_keeps_optional_groups_whole_and_exempts_required_evidence(self):
        f = compact.CompactAssistance()
        f.setUp()
        self.addCleanup(f.doCleanups)
        owner = Lease('owner', 0)
        with Store(f.database) as store:
            base = store.load_snapshot(f.scope, f.exported['snapshot'])
            selections = [Selection(Ref(**r['ref']), required=r['required'], priority=r['priority'])
                          for r in base['evidence']]
            hard = store.put(f.scope, owner, 'required.md', b'z' * 2300, expected_revision=0)
            body = store.put(f.scope, owner, 'amount.md', b'invoice ' + b'a' * 1300, expected_revision=0)
            terms = store.put(f.scope, owner, 'conditions.md', b'b' * 1100, expected_revision=0)
            selections.extend([Selection(hard, required=True), Selection(body), Selection(terms)])
            f.exported['snapshot'] = store.snapshot(f.scope, owner, tuple(selections),
                                                    groups=(SelectionGroup('bill', (body, terms)),))
        f.prepare()
        registry = json.loads(f.registry.read_bytes())
        for binding in registry['bindings']:
            binding['context_bytes'] = 20000
        f.registry.write_text(json.dumps(registry), encoding='utf-8')
        result = f.event('codex', 'UserPromptSubmit', prompt='invoice')
        packet = json.loads(result['hookSpecificOutput']['additionalContext'])
        names = {row['ref']['name'] for row in packet['task']['context']['evidence']}
        self.assertIn(hard.name, names)
        self.assertTrue(names.isdisjoint([body.name, terms.name]))
        from contextrail.bridge import BridgeEvidence
        with Store(f.database) as store:
            expanded = BridgeEvidence(store, f.scope, 'owner').packet(
                packet['task']['snapshot'], query='invoice', budget=65536)
            names = {row['ref']['name'] for row in expanded['context']['evidence']}
            self.assertTrue({hard.name, body.name, terms.name} <= names)
