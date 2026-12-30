"""Real MCP clients must be able to use the managed Codex reader on core-only Python."""
import asyncio
from dataclasses import asdict
import json
import io
import threading
from pathlib import Path
import subprocess
import sys
import unittest

from contextrail import Target
from tests import test_phase2_rail_e_mcp as retrieval


class CodexReader(unittest.TestCase):
    setUp = retrieval.RetrievalTests.setUp
    put = retrieval.RetrievalTests.put

    def command(self, fast=True):
        session = 'owner'
        if fast:
            session = 'reader-codex-' + self.scope.key[:16]
            self.store.register_reader(self.scope, self.lease, Target(session, 'host', 'client-managed-model-unknown'))
        return [sys.executable, *(['-S'] if fast else []), '-m', 'contextrail', 'mcp',
                '--workspace', str(self.root), '--store', str(self.path), '--project-id', self.scope.project,
                '--task', self.scope.task, '--session', session]

    async def read(self, fast):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        cmd = self.command(fast)
        params = StdioServerParameters(command=cmd[0], args=cmd[1:], cwd=Path(__file__).resolve().parents[1])
        async with stdio_client(params) as pair:
            async with ClientSession(*pair) as client:
                await client.initialize()
                await client.send_ping()
                tools = (await client.list_tools()).tools
                self.assertIn('context.query', [t.name for t in tools])
                results = []
                for name, body in [('get', asdict(self.safe)), ('get', asdict(self.bad)),
                                   ('get', dict(asdict(self.safe), start=2, end=9)),
                                   ('get', dict(asdict(self.bad), forensic_include_quarantined=True)),
                                   ('capabilities', {})]:
                    value = await client.call_tool('context.' + name, body)
                    results.append((value.isError, json.loads(value.content[0].text)))
                return [t.model_dump(by_alias=True, exclude_none=True) for t in tools], results

    def test_no_sdk_child_returns_same_tools_and_protected_reads(self):
        tools, reads = asyncio.run(self.read(False))
        fast, actual = asyncio.run(self.read(True))
        self.assertEqual(tools, fast)
        self.assertEqual(actual, reads)
        self.assertEqual([r[0] for r in actual], [False, True, False, True, False])
        self.assertIn('共享 tokenview', actual[0][1]['content'])
        self.assertNotIn('hiddenpayload', str(actual))

    def test_managed_reader_requires_init_and_rejects_bad_frames(self):
        with subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              cwd=Path(__file__).resolve().parents[1]) as p:
            def call(method, expected=None, **args):
                msg = dict(jsonrpc='2.0', method=method, params=args, id='读取&')
                p.stdin.write((json.dumps(msg)+'\n').encode())
                p.stdin.flush()
                row = json.loads(p.stdout.readline())
                self.assertEqual(row['id'], '读取&')
                if expected:
                    self.assertEqual(row['error']['code'], expected)
                return row.get('result')
            try:
                call('tools/call', -32002, name='context.get', arguments=asdict(self.safe))
                call('server/discover', -32601)
                call('initialize', protocolVersion='2025-06-18', capabilities={},
                     clientInfo=dict(name='real',version='1'))
                p.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                call('initialize', -32600, protocolVersion='2025-06-18')
                call('tools/call', -32602, name='context.get', arguments=[])
                call('tools/call', -32602, name='context.get', arguments=asdict(self.safe), task={})
                call('engineering/native_hook', -32601)
                self.assertIn('共享 tokenview', call('tools/call', name='context.get',
                                   arguments=asdict(self.safe))['content'][0]['text'])
            finally:
                p.stdin.close()
                p.wait(5)

    def test_cancellation_stops_inflight_query_and_next_request_survives(self):
        from contextrail.codex_stdio import serve
        running, cancelled = threading.Event(), threading.Event()
        async def invoke(name, args, key):
            if key == 2:
                running.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return 'ok', False
        def frames():
            yield dict(id=1, method='initialize', params=dict(protocolVersion='2025-11-25',
                       clientInfo=dict(name='reader',version='1'), capabilities={}))
            yield dict(method='notifications/initialized')
            yield dict(method='tools/call', id=2, params=dict(name='context.query'))
            self.assertTrue(running.wait(2))
            yield dict(method='ping', id=3)
            yield dict(method='notifications/cancelled', params=dict(requestId=2))
            self.assertTrue(cancelled.wait(2))
            yield dict(method='tools/call', id=4, params=dict(name='context.capabilities'))
        class Client:
            source = frames()
            def readline(self, size):
                msg = next(self.source, None)
                if msg is None:
                    return b''
                return (json.dumps(dict(jsonrpc='2.0', **msg))+'\n').encode()
        output = io.BytesIO()
        asyncio.run(serve(list, invoke, reader=Client(), writer=output))
        rows = [json.loads(row) for row in output.getvalue().splitlines()]
        self.assertEqual([r['id'] for r in rows], [1,3,4])
        self.assertEqual(rows[-1]['result']['content'][0]['text'], 'ok')
