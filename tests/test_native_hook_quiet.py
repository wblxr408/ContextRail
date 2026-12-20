"""Consumer behavior for optional native assistance on ordinary tool events."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import unittest

from contextrail import Store
from contextrail.models import canonical
from contextrail.native_clients import host_hook
from tests import test_claude_mem_file_history as fixtures


class NativeHookQuiet(unittest.TestCase):
    def setUp(self):
        self.history = fixtures.FileHistory()
        self.history.setUp()
        self.addCleanup(self.history.doCleanups)
        self.f = self.history.f

    def configure(self, **options):
        registry = json.loads(self.f.registry.read_bytes())
        for binding in registry['bindings']:
            binding.update(options)
        self.f.registry.write_text(json.dumps(registry), encoding='utf-8')

    def dispatch(self, client, event, **options):
        return host_hook(self.f.registry, client, {
            'session_id': client + '-native', 'hook_event_name': event,
            'cwd': str(self.f.workspace), **options}, native_memory=True)

    def test_unrelated_hooks_are_empty_and_cannot_claim_a_task(self):
        for client in ('codex', 'claude'):
            for reason, fields in [
                    ('unlisted', {'session_id': 'separate'}),
                    ('other-client', {'session_id': 'claude-native' if client == 'codex' else 'codex-native'}),
                    ('other-worktree', {'cwd': str(self.f.root)}),
                    ('child', {'agent_id': 'child'})]:
                with self.subTest(client=client, reason=reason):
                    for event in ('SessionStart', 'PostCompact', 'PreToolUse', 'PostToolUse'):
                        self.assertEqual(self.dispatch(client, event, source='compact', **fields), {})
        with Store(self.f.database) as store:
            self.assertEqual([row['kind'] for row in store.events(self.f.scope)
                              if row['kind'] in {'native_compact.pending', 'native_context.prepared',
                                                 'native_file_history.prepared'}], [])

    def test_disabled_or_unconfigured_assistance_does_not_notify_the_client(self):
        for options in ({'enabled': False}, {'enabled': True, 'context_assistance': False}):
            self.configure(**options)
            for client in ('codex', 'claude'):
                with self.subTest(client=client, options=options):
                    self.assertEqual(self.dispatch(client, 'PostToolUse'), {})
                    self.assertEqual(self.dispatch(client, 'PreToolUse', tool_name='Read',
                                                   tool_input={'file_path': str(self.history.file)}), {})

    def test_non_file_tools_are_quiet_for_each_binding_mode(self):
        for mode in ('explicit', 'current_hook', 'current_files'):
            self.configure(native_session_binding=mode)
            for client in ('codex', 'claude'):
                with self.subTest(mode=mode, client=client):
                    self.assertEqual(self.f.event(client, 'PreToolUse', tool_name='ListTasks', tool_input={}), {})

    def test_unusable_path_or_empty_history_does_not_emit_a_notification(self):
        for tool, args in [
                ('exec_command', {'cmd': 'git status --short'}),
                ('exec_command', {'cmd': 'Get-Content -LiteralPath $file'}),
                ('exec', {'input': 'text(await tools.exec_command({cmd: command}))'}),
                ('Read', {'file_path': ''}),
                ('Read', {'file_path': str(self.f.root / 'other' / self.history.file.name)}),
                ('Read', {'file_path': str(self.history.file)})]:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.dispatch('claude', 'PreToolUse', tool_name=tool, tool_input=args), {})

    def test_fresh_non_file_event_does_not_need_the_old_store(self):
        self.configure(native_session_binding='current_files', store=str(self.f.root))
        self.assertEqual(self.dispatch('codex', 'PreToolUse', session_id='fresh', tool_name='ListTasks'), {})
        result = self.dispatch('codex', 'PreToolUse', session_id='fresh', tool_name='Read',
                               tool_input={'file_path': str(self.history.file)})
        self.assertEqual(set(result), {'systemMessage'})

    def test_unrelated_child_does_not_evaluate_the_parent_sources(self):
        self.f.query.write_text('{}', encoding='utf-8')
        self.assertEqual(self.dispatch('codex', 'PostToolUse', agent_id='other'), {})
        failed = self.dispatch('codex', 'PostToolUse')
        self.assertIs(failed.get('continue'), False)
        self.assertTrue(failed.get('stopReason'))

    def test_unavailable_history_reports_a_gap_without_deciding_tool_permission(self):
        with closing(sqlite3.connect(self.f.home / 'state.sqlite')) as db:
            db.execute('DROP TABLE timeline_paths')
            db.commit()
        result = self.f.event('codex', 'PreToolUse', tool_name='Read',
                              tool_input={'file_path': str(self.history.file)})
        self.assertEqual(set(result), {'systemMessage'})
        self.assertTrue(result['systemMessage'])

    def test_recovery_precedes_non_file_skip_and_replayed_marker_stays_retryable(self):
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                self.f.event(client, 'PostCompact')
                self.f.capture_compact(client, client + '-first')
                fields = dict(tool_name='ListTasks', tool_input={})
                response = self.f.event(client, 'PreToolUse', **fields)
                body = json.loads(response['hookSpecificOutput']['additionalContext'])
                self.assertEqual(body['recovery']['source_event'], client + '-first')
                self.assertEqual(body['task']['task_id'], self.f.scope.task)
                self.assertNotIn('permissionDecision', response['hookSpecificOutput'])
                self.f.event(client, 'PostCompact')
                self.assertEqual(self.f.event(client, 'PreToolUse', **fields), {})
                self.f.capture_compact(client, client + '-second')
                result = self.f.event(client, 'PostToolUse')
                packet = json.loads(result['hookSpecificOutput']['additionalContext'])
                self.assertEqual(packet['recovery']['source_event'], client + '-second')
                self.assertEqual(self.f.event(client, 'PostToolUse'), {})

    def test_listener_lag_notifies_once_and_retries_without_guessed_context(self):
        self.f.event('codex', 'PostCompact')
        first = self.f.event('codex', 'PostToolUse')
        self.assertEqual(set(first), {'systemMessage'})
        self.assertEqual(self.f.event('codex', 'SessionStart', source='compact'), {})
        self.assertEqual(self.f.event('codex', 'PreToolUse', tool_name='ListTasks'), {})
        self.assertEqual(self.f.event('codex', 'UserPromptSubmit', prompt='继续'), {})
        self.f.event('claude', 'PostCompact')
        self.assertEqual(set(self.f.event('claude', 'PostToolUse')), {'systemMessage'})
        self.f.capture_compact('codex', 'late-source')
        restored = self.f.event('codex', 'PostToolUse')
        packet = json.loads(restored['hookSpecificOutput']['additionalContext'])
        self.assertEqual(packet['recovery']['source_event'], 'late-source')
        self.assertEqual(self.f.event('codex', 'PostToolUse'), {})
        with Store.open_readonly(self.f.database) as store:
            self.assertEqual([row['metadata']['source_event'] for row in store.events(self.f.scope)
                              if row['kind']=='native_compact.returned'], ['late-source'])

    def test_a_broken_listener_remains_visible_after_a_wait_notice(self):
        self.f.event('codex', 'PostCompact')
        self.assertEqual(set(self.f.event('codex', 'PostToolUse')), {'systemMessage'})
        with closing(sqlite3.connect(self.f.home / 'state.sqlite')) as db:
            db.execute('ALTER TABLE normalized_events RENAME TO under_repair')
            db.commit()
        failed = self.f.event('codex', 'PostToolUse')
        self.assertIs(failed.get('continue'), False)
        self.assertTrue(failed.get('stopReason'))
        self.assertNotIn('hookSpecificOutput', failed)
        with closing(sqlite3.connect(self.f.home / 'state.sqlite')) as db:
            db.execute('ALTER TABLE under_repair RENAME TO normalized_events')
            db.commit()
        self.f.capture_compact('codex', 'repaired')
        restored = self.f.event('codex', 'PostToolUse')
        packet = json.loads(restored['hookSpecificOutput']['additionalContext'])
        self.assertEqual(packet['recovery']['source_event'], 'repaired')

    def test_active_claim_is_quiet_and_process_loss_retries_after_expiry(self):
        self.f.event('codex', 'PostCompact')
        self.f.capture_compact('codex', 'unacknowledged')
        first = self.dispatch('codex', 'PostToolUse')
        prepared = json.loads(first['hookSpecificOutput']['additionalContext'])['recovery']
        self.assertEqual(self.dispatch('codex', 'PreToolUse', tool_name='ListTasks'), {})
        self.assertEqual(self.dispatch('codex', 'UserPromptSubmit', prompt='继续'), {})
        with Store(self.f.database) as store:
            store.db.execute('UPDATE native_context_deliveries SET claim_until=0')
            store.db.commit()
        retried = self.f.event('codex', 'PostToolUse')
        recovered = json.loads(retried['hookSpecificOutput']['additionalContext'])['recovery']
        self.assertEqual(recovered['source_event'], prepared['source_event'])
        self.assertNotEqual(recovered['attempt'], prepared['attempt'])
        self.assertEqual(self.f.event('codex', 'PostToolUse'), {})

    def test_idle_hook_does_not_contend_with_a_writer_for_unrelated_work(self):
        ref = self.history.observation('prior-read', '历史仅交付一次')
        read = dict(tool_name='Read', tool_input={'file_path': str(self.history.file)})
        initial = self.dispatch('claude', 'PreToolUse', **read)
        packet = json.loads(initial['hookSpecificOutput']['additionalContext'])
        self.assertEqual([row['source_event'] for row in packet['entries']], [ref])
        with closing(sqlite3.connect(self.f.database)) as other:
            other.execute('BEGIN IMMEDIATE')
            try:
                self.assertEqual(self.dispatch('codex', 'PostToolUse'), {})
                self.assertEqual(self.dispatch('claude', 'PreToolUse', **read), {})
                self.assertEqual(self.dispatch('claude', 'PreToolUse', tool_name='Read',
                                               tool_input={'file_path': 'unrelated.md'}), {})
            finally:
                other.rollback()
        changed = self.history.observation('next-read', '有新证据时允许再次交付')
        latest = self.dispatch('claude', 'PreToolUse', **read)
        update = json.loads(latest['hookSpecificOutput']['additionalContext'])
        self.assertEqual({row['source_event'] for row in update['entries']}, {ref, changed})

    def test_shell_file_history_uses_the_tool_directory_and_never_guesses_the_first_path(self):
        ref = self.history.observation('directory', '修正目录的选择')
        nested = self.f.workspace / 'subdir'
        nested.mkdir()
        cmd = "Get-Content -LiteralPath '" + self.history.file.name + "'"
        for args in ({'cmd': cmd, 'workdir': str(self.f.root)},
                     {'cmd': cmd, 'workdir': str(nested)},
                     {'cmd': cmd + " -Path 'other.md'"},
                     {'cmd': cmd, 'command': 'Get-ChildItem'}):
            with self.subTest(args=args):
                self.assertEqual(self.dispatch('claude', 'PreToolUse', tool_name='exec_command',
                                               tool_input=args), {})
        wrapped = 'text(await tools.exec_command(' + json.dumps({
            'cmd': cmd, 'workdir': str(self.f.workspace)}) + '));'
        result = self.f.event('claude', 'PreToolUse', cwd=str(nested), tool_name='exec',
                              tool_input={'input': wrapped})
        packet = json.loads(result['hookSpecificOutput']['additionalContext'])
        self.assertEqual([item['source_event'] for item in packet['entries']], [ref])
        self.assertNotIn('permissionDecision', result['hookSpecificOutput'])
        self.assertEqual(self.dispatch('claude', 'PreToolUse', tool_name='Read',
                                       tool_input={'file_path': str(self.history.file)}), {})

    def test_small_file_hint_preserves_exact_sources_and_full_history_navigation(self):
        sources = [self.history.observation('note-' + str(i), '多字节文件的改动依据' * 14)
                   for i in range(6)]
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                read = dict(tool_name='Read', tool_input={'file_path': str(self.history.file)})
                output = self.f.event(client, 'PreToolUse', **read)
                text = output['hookSpecificOutput']['additionalContext']
                self.assertLessEqual(len(text.encode('utf-8')), 3072)
                packet = json.loads(text)
                self.assertTrue(packet['truncated'])
                self.assertEqual([row['source_event'] for row in packet['entries']], sources[:-4:-1])
                with Store.open_readonly(self.f.database) as store:
                    reader = self.history.tools(store)
                    recover = packet['recover']
                    full = reader.call(recover['tool'], recover['arguments'])
                    self.assertEqual({row['source_event'] for row in full['entries']}, set(sources))
                    refs = [row['ref'] for row in packet['entries']]
                    self.assertEqual(refs, [row['ref'] for row in full['entries'][:3]])
                    details = reader.call('context.history_details', {'refs': refs, 'budget': 65536})
                    self.assertEqual([item['status'] for item in details['items']], ['available'] * 3)
                self.assertEqual(self.dispatch(client, 'PreToolUse', **read), {})

    def test_small_budget_never_claims_an_undelivered_file_hint(self):
        for i in range(3):
            latest = self.history.observation('small-' + str(i), '新证据')
        read = dict(tool_name='Read', tool_input={'file_path': str(self.history.file)})
        self.configure(hook_bytes=480)
        self.assertEqual(set(self.dispatch('claude', 'PreToolUse', **read)), {'systemMessage'})
        self.configure(hook_bytes=1650)
        output = self.dispatch('claude', 'PreToolUse', **read)
        self.assertLessEqual(len(canonical(output).encode('utf-8')), 1650)
        packet = json.loads(output['hookSpecificOutput']['additionalContext'])
        self.assertTrue(packet['truncated'])
        self.assertEqual(packet['entries'][0]['source_event'], latest)
        self.assertEqual(self.dispatch('claude', 'PreToolUse', **read), {})
        with Store.open_readonly(self.f.database) as store:
            receipts = [e for e in store.events(self.f.scope) if e['kind']=='native_file_history.prepared']
            self.assertEqual(len(receipts), 1)
            versions = json.loads(receipts[0]['metadata']['source_versions'])
            self.assertEqual({item[1] for item in versions}, {r['source_event'] for r in packet['entries']})

    def test_concurrent_reads_deliver_one_hint_then_only_new_history(self):
        first = self.history.observation('concurrent', '首次提醒')
        def read(_):
            return self.dispatch('claude', 'PreToolUse', tool_name='Read',
                                 tool_input={'file_path': str(self.history.file)})
        with ThreadPoolExecutor(max_workers=3) as pool:
            outputs = list(pool.map(read, range(3)))
        self.assertEqual(outputs.count({}), 2)
        result, = [row for row in outputs if row]
        packet = json.loads(result['hookSpecificOutput']['additionalContext'])
        self.assertEqual([row['source_event'] for row in packet['entries']], [first])
        new = self.history.observation('concurrent-new', '有新来源')
        packet = json.loads(read(0)['hookSpecificOutput']['additionalContext'])
        self.assertEqual([row['source_event'] for row in packet['entries']], [new, first])
        self.assertEqual(read(0), {})

    @unittest.skipUnless(os.name == 'nt', 'Windows extended drive spelling')
    def test_extended_drive_spelling_delivers_only_the_registered_task(self):
        self.configure(native_session_binding='current_files')
        extended = '\\\\?\\' + str(self.f.workspace)
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                self.assertEqual(self.f.event(client, 'UserPromptSubmit', session_id='fresh',
                                              cwd=extended, prompt='开始一项新工作'), {})
                answer = self.f.event(client, 'UserPromptSubmit', cwd=extended, prompt='接着做')
                self.assertIn('hookSpecificOutput', answer)
                packet = json.loads(answer['hookSpecificOutput']['additionalContext'])
                self.assertEqual(packet['task']['task_id'], self.f.scope.task)
                self.assertEqual(self.f.event(client, 'UserPromptSubmit', prompt='接着做'), {})
                self.f.event(client, 'PostCompact', cwd=extended)
                self.f.capture_compact(client, client + '-long-path')
                resumed = self.f.event(client, 'PostToolUse')
                recovered = json.loads(resumed['hookSpecificOutput']['additionalContext'])
                self.assertEqual(recovered['recovery']['source_event'], client + '-long-path')

    @unittest.skipUnless(os.name == 'nt', 'Windows extended drive spelling')
    def test_new_thread_reads_history_across_equivalent_paths_without_crossing_worktrees(self):
        self.configure(native_session_binding='current_files')
        ref = self.history.observation('extended-file', '文件的来源仍可回读')
        base = '\\\\?\\' + str(self.f.workspace)
        file = '\\\\?\\' + str(self.history.file)
        for cwd, target in [(base, self.history.file.name), (str(self.f.workspace), file)]:
            with self.subTest(cwd=cwd):
                sid = 'fresh-' + str(len(cwd))
                def read(directory, name):
                    return self.dispatch('codex', 'PreToolUse', cwd=directory, session_id=sid,
                                         tool_name='Read', tool_input={'file_path': name})
                self.assertEqual(read(base + '-elsewhere', file), {})
                self.assertEqual(read(base, base + '\\..\\other\\' + self.history.file.name), {})
                self.assertEqual(read(base, '\\\\?\\GLOBALROOT\\Device\\' + str(self.history.file)), {})
                answer = read(cwd, target)
                self.assertIn('hookSpecificOutput', answer)
                packet = json.loads(answer['hookSpecificOutput']['additionalContext'])
                self.assertEqual([r['source_event'] for r in packet['entries']], [ref])
                self.assertEqual(read(str(self.f.workspace), str(self.history.file)), {})

    def test_stale_required_source_still_blocks_until_repaired(self):
        self.f.event('codex', 'PostCompact')
        self.f.capture_compact('codex', 'required')
        source = self.f.bundle / 'user.md'
        source.write_text('尚未导入的纠正', encoding='utf-8')
        failed = self.f.event('codex', 'PostToolUse')
        self.assertIs(failed.get('continue'), False)
        self.assertTrue(failed.get('stopReason'))
        self.assertNotIn('hookSpecificOutput', failed)
        source.write_text(self.f.quote, encoding='utf-8')
        retry = self.f.event('codex', 'PostToolUse')
        packet = json.loads(retry['hookSpecificOutput']['additionalContext'])
        self.assertEqual(packet['recovery']['source_event'], 'required')
        self.assertEqual(self.f.event('codex', 'PostToolUse'), {})
