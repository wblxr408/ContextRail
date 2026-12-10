"""Keep live consumer behavior when moving the daily entry to the integrated tree."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from contextrail.evaluation.models import OpenAICompatibleModel
from contextrail import explicit_memory
from contextrail.ui_server import Backend
from . import test_claude_mem_compact


class SourceConvergenceTests(unittest.TestCase):
    def test_explicit_thinking_setting_reaches_model_without_losing_usage(self):
        received = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                body = json.dumps({'choices': [{'message': {'content': '42'}}],
                                   'usage': {'prompt_tokens': 20, 'completion_tokens': 2,
                                             'prompt_tokens_details': {'cached_tokens': 8}}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        for setting in ('disabled', 'enabled', None):
            try:
                model = OpenAICompatibleModel(base_url=f'http://127.0.0.1:{server.server_port}/v1',
                                              api_key='fixture', model='fixture', thinking_mode=setting)
            except TypeError:
                self.fail('The live explicit thinking option must remain supported in the integrated client.')
            reply = model.complete([{'role': 'user', 'content': 'answer'}], [])
            self.assertEqual(reply.content, '42')
            self.assertEqual(reply.usage.cached_input_tokens, 8)
            if setting is None:
                self.assertNotIn('thinking', received[-1])
            else:
                self.assertEqual(received[-1]['thinking'], {'type': setting})

    def test_saved_unreviewed_note_can_be_read_using_returned_recall_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = 'Only publish after my explicit request.'
            class Archive:
                def retain(self, event, claims, evidence):
                    self.text = evidence['user']
                    return {'event_id': event, 'source': str(root / 'note.md')}
                def recall(self, query, scope, include_history=False, **_):
                    return [self.text] if include_history and scope == str(root.resolve()) else []
            archive = Archive()
            @contextmanager
            def owner(_):
                yield archive, RuntimeError
            normalized = {'title': 'Publication preference', 'type': 'discovery', 'narrative': text}
            with patch.object(explicit_memory, 'runtime', owner), patch.object(explicit_memory, 'invoke', return_value=normalized):
                result = explicit_memory.save(root, root, {'event_id': 'source-1', 'text': text})
            self.assertEqual(archive.recall(**result['recall']['arguments']), [text])
            self.assertEqual(archive.recall(**result['recall']['offline_sdk']['arguments']), [text])
            self.assertEqual(result.get('knowledge_admission'), 'separate_source_bound_review_required')

    def test_archive_ui_keeps_current_admission_state_separate_from_original_note(self):
        fixture = test_claude_mem_compact.CompactAssistance()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.prepare()
        vault = fixture.root / 'vault'
        vault.mkdir()
        (vault / 'note.md').write_text('# Deployment\nThe old deployment instruction is superseded.', encoding='utf-8')
        backend = Backend(fixture.registry, memory_root=vault)
        audit = {'records': [{'path': 'note.md', 'state': 'superseded', 'scope': str(fixture.workspace),
                              'usable_as_current': False}]}
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit):
            result = backend.observations(project='Basic Memory main', session='main', platform='basic-memory')
        row = result['items'][0]
        self.assertEqual(row.get('knowledge_state'), 'superseded')
        self.assertEqual(row.get('knowledge_scope'), str(fixture.workspace))
        self.assertIs(row.get('usable_as_current'), False)
        self.assertIn('old deployment instruction', row['narrative'])
