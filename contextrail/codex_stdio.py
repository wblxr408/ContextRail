"""Newline-framed MCP for managed, local Codex tool readers only.

No SDK import, database ownership, routing decisions or tool implementations
live here. The host binds one authorized session before opening these pipes.
"""
import asyncio
import json
import sys

_VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
_MAX_FRAME = 8 * 1024 * 1024
_MAX_IN_FLIGHT = 32


def _frame(stream):
    line = stream.readline(_MAX_FRAME + 1)
    if len(line) > _MAX_FRAME:
        while line and not line.endswith(b'\n'):
            line = stream.readline(65536)
        return None
    return line


def _reject_nonfinite(value):
    raise ValueError('Non-finite number')


async def serve(definitions, invoke, *, reader=None, writer=None):
    reader = reader or sys.stdin.buffer
    writer = writer or sys.stdout.buffer
    phase = 'new'
    pending = {}

    def emit(identity, result=None, code=None, message=None):
        frame = dict(jsonrpc='2.0', id=identity)
        if code is None:
            frame['result'] = result
        else:
            frame['error'] = dict(code=code, message=message)
        wire = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        writer.write(wire.encode('utf-8') + b'\n')
        writer.flush()

    async def run(identity, name, arguments):
        try:
            text, error = await invoke(name, arguments, identity)
            emit(identity, dict(content=[dict(type='text', text=text)], isError=error))
        except Exception:
            emit(identity, code=-32603, message='Local tool unavailable')

    def dispatch(msg):
        nonlocal phase
        if (not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0'
                or not isinstance(msg.get('method'), str)):
            emit(None, code=-32600, message='Invalid request')
            return
        method = msg['method']
        params = msg.get('params', {})
        if 'id' not in msg:
            if method == 'notifications/initialized' and phase == 'initializing':
                phase = 'ready'
            if method == 'notifications/cancelled' and isinstance(params, dict):
                key = params.get('requestId')
                if type(key) in (str, int) and key in pending:
                    pending[key].cancel()
            return
        key = msg['id']
        if type(key) not in (str, int) or key in pending:
            emit(None, code=-32600, message='Invalid request ID')
            return
        if not isinstance(params, dict):
            emit(key, code=-32602, message='Expected named parameters')
        elif method == 'initialize':
            version = params.get('protocolVersion')
            info = params.get('clientInfo')
            if phase != 'new':
                emit(key, code=-32600, message='Connection already initialized')
            elif (not isinstance(version, str) or not version or not isinstance(info, dict)
                  or not all(isinstance(info.get(k), str) for k in ('name', 'version'))
                  or not isinstance(params.get('capabilities'), dict)):
                emit(key, code=-32602, message='Invalid initialization')
            else:
                phase = 'initializing'
                emit(key, dict(protocolVersion=version if version in _VERSIONS else _VERSIONS[-1],
                               capabilities={'tools': {'listChanged': False}},
                               serverInfo=dict(name='contextrail', version='0.1.0')))
        elif method == 'ping':
            emit(key, {})
        elif method not in ('tools/list', 'tools/call'):
            emit(key, code=-32601, message='Method not found')
        elif phase != 'ready':
            emit(key, code=-32002, message='Reader is not initialized')
        elif method == 'tools/list':
            emit(key, dict(tools=definitions()))
        else:
            name = params.get('name')
            args = params.get('arguments', {})
            if (not isinstance(name, str) or not name or not isinstance(args, dict)
                    or 'task' in params or not isinstance(params.get('_meta', {}), dict)):
                emit(key, code=-32602, message='Invalid tool parameters')
                return
            if len(pending) >= _MAX_IN_FLIGHT:
                emit(key, code=-32000, message='Reader busy')
                return
            task = asyncio.create_task(run(key, name, args))
            pending[key] = task
            task.add_done_callback(lambda _: pending.pop(key, None))

    try:
        while True:
            wire = await asyncio.to_thread(_frame, reader)
            if wire == b'':
                break
            try:
                if wire is None:
                    raise ValueError('Frame too large')
                msg = json.loads(wire.decode('utf-8'), parse_constant=_reject_nonfinite)
                # Escape sequences can introduce unpaired surrogates even
                # after strict UTF-8 decoding. Reject before any dispatch.
                if b'\\u' in wire:
                    json.dumps(msg, ensure_ascii=False).encode('utf-8')
            except (ValueError, RecursionError):
                emit(None, code=-32700, message='Invalid JSON frame')
                continue
            dispatch(msg)
    finally:
        running = list(pending.values())
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
