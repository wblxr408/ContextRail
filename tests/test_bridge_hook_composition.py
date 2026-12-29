"""The existing Rail Hook consumes the selected Bridge owner and final receipts.

CONTEXTRAIL_BRIDGE_APP selects the real Bridge candidate for this cross-project
contract. No paid model is used; sources, review, database and RPC are real.
"""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

APP = Path(os.environ.get('CONTEXTRAIL_BRIDGE_APP', Path.home() / '.codex/services/engineering-memory/app'))
sys.path.insert(0, str(APP))
from memory_runtime import MemoryRuntime, markdown, parse_note
from admission import review
from resource_broker import ResourceBroker
from resource_client import RemoteRuntime


class BridgeHookComposition(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        shutil.copytree(APP, self.home / 'app', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        self.vault = self.home / 'vault'; self.vault.mkdir()
        self.workspace = self.home / 'workspace'; self.workspace.mkdir()
        self.config = {'vault': str(self.vault), 'memory_models': False, 'model_cache': str(self.home / 'models'),
                       'resource_manager': {'enabled': True, 'request_seconds': 30}}
        (self.home / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        native = self.home / 'native'; native.mkdir()
        (native / 'config.json').write_text(json.dumps({'projects': {'main': {'path': str(self.vault)}},
            'default_project': 'main', 'semantic_search_enabled': False, 'reranker_enabled': False,
            'sync_changes': True, 'logfire_enabled': False, 'logfire_send_to_logfire': False}), encoding='utf-8')
        env = patch.dict(os.environ, {'ENGINEERING_MEMORY_HOME': str(self.home),
            'BASIC_MEMORY_CONFIG_DIR': str(native), 'BASIC_MEMORY_HOME': str(self.vault),
            'BASIC_MEMORY_AUTO_UPDATE': 'false', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'})
        env.start(); self.addCleanup(env.stop)
        self.memory = MemoryRuntime(self.vault, self.home / 'state.sqlite', use_models=False)
        self.addCleanup(self.memory.close)
        from datetime import datetime, timezone
        for filename, scope, body in [('current', str(self.workspace), 'ORBIT refund requires exactly one business effect.'),
                                      ('foreign', 'D:/foreign-application', 'ORBIT private foreign instruction.')]:
            path = self.vault / (filename + '.md')
            path.write_text(markdown({'title': filename, 'scope': scope, 'permalink': 'main/' + filename}, body), encoding='utf-8')
            note = parse_note(path, self.vault)
            review(self.memory.db, note, 'accepted', scope, 'Isolated reviewed source',
                {'current_spans': [note['content']], 'effective_metadata': {'status': 'verified',
                 'type': 'pattern', 'verified_at': datetime.now(timezone.utc).isoformat()}})
        self.owner = ResourceBroker(self.home, self.config)
        self.addCleanup(self.owner.close)
        self.owner.start()
        client = RemoteRuntime(self.home)
        try:
            found = client.recall('ORBIT', scope=str(self.workspace), mode='text')
            self.assertEqual([r['permalink'] for r in found['results']], ['main/current'])
        finally:
            client.close()
        self.payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'claude-contract',
                        'cwd': str(self.workspace), 'prompt': 'ORBIT refund', 'task_id': 'refund',
                        'context_generation': 0}
        self.registry = self.home / 'registry.json'
        self.registry.write_text(json.dumps({'schema': 1, 'bindings': [], 'memory': {'command': [
            sys.executable, '-m', 'contextrail', 'existing-memory-hook', '--home', str(self.home),
            '--mode', 'text'], 'timeout_seconds': 5}}), encoding='utf-8')

    def consume(self, payload=None):
        command = [sys.executable, '-m', 'contextrail', 'host-hook', '--registry', str(self.registry), '--client', 'claude']
        completed = subprocess.run(command, input=json.dumps(payload or self.payload).encode(),
                                   capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode('utf-8', 'replace'))
        return json.loads(completed.stdout)

    def test_existing_claude_hook_delivers_scoped_source_once_and_new_generation_again(self):
        first = self.consume()
        self.assertIn('exactly one business effect', first.get('hookSpecificOutput', {}).get('additionalContext', ''))
        self.assertNotIn('foreign instruction', json.dumps(first))
        self.assertEqual(self.consume(), {})
        renewed = self.consume({**self.payload, 'context_generation': 1})
        self.assertIn('exactly one business effect', renewed['hookSpecificOutput']['additionalContext'])

    def test_outer_stdout_failure_does_not_consume_inner_prepared_evidence(self):
        from contextrail.cli import main
        class Disconnected:
            def write(self, value):
                raise BrokenPipeError('Outer Claude consumer disconnected')
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(self.payload).encode()), encoding='utf-8')
        argv = ['contextrail', 'host-hook', '--registry', str(self.registry), '--client', 'claude']
        with patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', stdin), patch.object(sys, 'stdout', Disconnected()):
            self.assertEqual(main(), 1)
        recovered = self.consume()
        self.assertIn('exactly one business effect', recovered.get('hookSpecificOutput', {}).get('additionalContext', ''))
        self.assertEqual(self.consume(), {})

    def test_bound_task_truncation_and_original_compaction_control_memory_delivery(self):
        from tests.test_native_client_context import NativeContextTests
        from contextrail import Store
        fixture = NativeContextTests()
        fixture.setUp(); self.addCleanup(fixture.doCleanups)
        fixture.prepare('--context-bytes', '6000')
        registry = json.loads(fixture.registry_path.read_text(encoding='utf-8'))
        registry['memory'] = json.loads(self.registry.read_text(encoding='utf-8'))['memory']
        for binding in registry['bindings']:
            binding['hook_bytes'] = 7500
        self.registry = fixture.registry_path
        self.registry.write_text(json.dumps(registry), encoding='utf-8')
        self.payload.update(cwd=str(fixture.workspace), task_id='untrusted-payload-task')
        path = self.vault / 'current.md'
        body = 'ORBIT refund requires exactly one business effect. ' + '引用完整原文。' * 900
        path.write_text(markdown({'title': 'current', 'scope': str(fixture.workspace), 'permalink': 'main/current'}, body), encoding='utf-8')
        note = parse_note(path, self.vault)
        review(self.memory.db, note, 'accepted', str(fixture.workspace), 'Reviewed moved project source',
               {'current_spans': [note['content']], 'effective_metadata': {'status': 'verified', 'type': 'preference'}})
        initial = self.consume()
        self.assertIn('hookSpecificOutput', initial, initial)
        truncated = json.loads(initial['hookSpecificOutput']['additionalContext'])
        self.assertTrue(truncated['memory']['truncated'])
        for binding in registry['bindings']:
            binding['hook_bytes'] = 24576
        self.registry.write_text(json.dumps(registry), encoding='utf-8')
        # The task was flushed already. Only Bridge's unacknowledged original
        # excerpt is due, with the same citation and no repeated task wrapper.
        complete = self.consume()['hookSpecificOutput']['additionalContext']
        _, block = complete.split('\n\n', 1)
        meta, _, excerpt = block.partition('\n')
        self.assertEqual(json.loads(meta)['readback']['arguments']['identifier'], 'main/current')
        excerpt = excerpt.strip().strip('…')
        self.assertGreater(len(excerpt), len(body.split(' 引用')[0]))
        self.assertEqual(excerpt, body[:len(excerpt)])
        self.assertEqual(self.consume({**self.payload, 'task_id': 'another-untrusted-task'}), {})
        for notification in range(2):
            with Store(fixture.initial['store']) as store:
                with store.transaction():
                    store._event(fixture.scope, 'native_compact.pending', client='claude', native_session=self.payload['session_id'])
                    store._event(fixture.scope, 'native_compact.returned', client='claude', native_session=self.payload['session_id'],
                                 source_event='original-compact-1')
            output = self.consume()
            if notification == 0:
                result = json.loads(output['hookSpecificOutput']['additionalContext'])
                self.assertEqual(result['task']['task_id'], fixture.scope.task)
                self.assertEqual(result['memory']['text'], complete)
                self.assertFalse(result['memory']['truncated'])
            else:
                self.assertEqual(output, {}, 'A replay of one original compaction is still the same generation.')


if __name__ == '__main__':
    unittest.main()
