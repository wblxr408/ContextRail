"""Exercise real Codex recovery and file delivery with no executable dependency."""
import json
import unittest
from unittest.mock import patch

from contextrail.native_clients import host_hook
from tests import test_claude_mem_file_history as fixtures


class ResidentPaths(unittest.TestCase):
    def setUp(self):
        self.history = fixtures.FileHistory()
        self.history.setUp()
        self.addCleanup(self.history.doCleanups)
        self.f = self.history.f

    def send(self, event, **fields):
        with patch('subprocess.Popen', side_effect=AssertionError('unexpected child')):
            return host_hook(self.f.registry, 'codex', dict(
                session_id='codex-native', hook_event_name=event,
                cwd=str(self.f.workspace), **fields), native_memory=True)

    def test_compaction_recovery_once_per_cycle(self):
        for cycle in ('after-first', 'after-second'):
            self.send('PostCompact')
            self.f.capture_compact('codex', cycle)
            reply = self.send('PostToolUse', turn_id=cycle)
            answer = json.loads(reply['hookSpecificOutput']['additionalContext'])
            self.assertEqual(answer['recovery']['source_event'], cycle)
            self.assertIn(self.f.quote, json.dumps(answer, ensure_ascii=False))
            self.assertEqual(self.send('PostToolUse', turn_id=cycle), {})

    def test_mcp_file_hint_has_exact_refs_and_no_permission_decision(self):
        for seq in (1, 2):
            note = '中文历史 ' + str(seq)
            event = self.history.observation(str(seq), note)
            read = dict(tool_name='mcp__files__read_files',
                        tool_input={'paths': [None, 'missing', self.history.file.name, self.history.file.name]})
            result = self.send('PreToolUse', **read)['hookSpecificOutput']
            self.assertNotIn('permissionDecision', result)
            body = json.loads(result['additionalContext'])
            self.assertIn(event, [r['ref']['event_id'] for r in body['entries']])
            self.assertIn(note, body['text'])
            self.assertEqual(body['recover']['arguments']['file'], self.history.file.name)
            self.assertEqual(self.send('PreToolUse', **read), {})

    def test_nonliteral_and_pipelines_do_not_consume_the_file_claim(self):
        self.history.observation('real', '保留后续提示')
        command = "Get-Content -LiteralPath '设计 notes.py'"
        for cmd in [command+' | Select-Object -First 3', 'Get-Content -LiteralPath $p', command+'; git status']:
            self.assertEqual(self.send('PreToolUse', tool_name='exec_command', tool_input={'cmd':cmd}), {})
        reply = self.send('PreToolUse', tool_name='exec_command', tool_input={'cmd':command})
        self.assertIn('保留后续提示', reply['hookSpecificOutput']['additionalContext'])
