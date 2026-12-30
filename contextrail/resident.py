"""Explicitly bound task adapter for a trusted, already running Bridge."""
from contextvars import ContextVar
from pathlib import Path
from threading import get_ident
import json
import sqlite3
import sys

from .errors import AccessDenied, Unavailable
from .native_clients import (MemoryHookResult, delivered_memory_receipt, host_hook,
                             read_registry)
from .native_assistance import acknowledge_return


# Only a negative decision may cross this in-process boundary. The Bridge can
# still consult other registries and never receives permission to read a task.
_personal_turn = ContextVar('rail_personal_turn', default=None)


def _turn_key(registry, client, event):
    return (get_ident(), str(registry), client, event.get('hook_event_name'), event.get('cwd'),
            event.get('session_id'), event.get('turn_id'), event.get('agent_id'))


def unbound_personal_turn(registry, event):
    """True only inside the synchronous fetch for this unbound Codex turn."""
    active = _personal_turn.get()
    return bool(active and active['key'] == _turn_key(registry, event.get('_native_hook_client'), event))


def _offline_window(path, client, payload, home, name):
    """Only the user-owned service config can opt a route into joint startup."""
    try:
        settings = json.loads((home/'config.json').read_text(encoding='utf-8-sig'))['knowledge_context']
        route = settings['native_bindings'][name]
        if (route.get('joint_start') is not True or route.get('replaces_bridge') is not True
                or route.get('client') != client or route.get('rail_only') is not False
                or Path(route['registry']).resolve() != Path(path).resolve()):
            return
        sys.path.insert(0, str(home/'app'))
        try:
            from native_event_stream import begin_hook_window
            from memory_cli import _native_path
            event = dict(payload)
            for field in ('cwd','transcript_path'):
                if field in event and event[field] is not None:
                    event[field] = _native_path(event[field])
                    if not isinstance(event[field], str):
                        return
            begin_hook_window(home,client,event)
        finally:
            sys.path.pop(0)
    except (OSError, KeyError, ValueError, ImportError, sqlite3.Error):
        # As in standalone startup, an optional window must not block recovery.
        return


def fallback(path, client, payload, home, rail_only):
    """Local recovery before dispatch only, never start a command from the registry."""
    from .native_clients import existing_memory_hook
    registry = read_registry(path)
    match, = [b for b in registry['bindings'] if b['client']==client]
    route = match.get('resident',{})
    if route.get('rail_only') is not rail_only or Path(route['home']).resolve()!=home.resolve():
        raise AccessDenied('Fallback must use the original listener.')
    if not rail_only and payload.get('hook_event_name') == 'SessionStart':
        _offline_window(path, client, payload, home.resolve(), route['name'])
    def fetch(event):
        event = dict(event)
        for key in ('_context_hint','_native_hook_client','_native_codex_hook'):
            event.pop(key,None)
        result = existing_memory_hook(home,event)
        return dict(output=result,receipt=result.memory_receipt)
    import os
    # The fixed relay fallback may only tighten the client's inline budget.
    cap = 10000 if os.environ.get('CONTEXTRAIL_MCP_HOOK') == '1' else None
    resident = Resident(dict(registry=str(path),client=client,workspace=match['workspace'],
                             mcp_inline_units=cap),home,fetch)
    return host_hook(path,client,payload,native_memory=rail_only,resident=resident)


def installed(user_root, home, name, client):
    """Only the user's managed install receipt can name a dynamic binding."""
    from .client_config import USER_RECEIPT
    from .native_clients import _read_json
    root = Path(user_root).resolve()
    receipt = _read_json(root/USER_RECEIPT)
    if receipt.get('workspace')!=str(root) or receipt.get('config_scope')!='user' or receipt.get('schema')!=1:
        raise AccessDenied('Unexpected receipt owner.')
    item = receipt['clients'][client]
    approved = item['resident']
    route = approved['resident']
    if route['name']!=name or Path(route['home']).resolve()!=Path(home).resolve() or approved['client']!=client:
        raise AccessDenied('Inactive resident binding.')
    return dict(registry=str(Path(item['layout'])/'registry.json'), workspace=item['bound_workspace'],
                approved=approved, client=client, rail_only=route['rail_only'],
                replaces_bridge=bool(item.get('bridge_submit')))


class _MCPBinding(dict):
    """Runtime formatting metadata, never part of the registry or its identity."""
    inline_units = 10000


class Resident:
    def __init__(self, route, home, prepare):
        self.home = Path(home).resolve()
        self.fetch = prepare
        self.replaces_bridge = route.get('replaces_bridge', False)
        self.path = Path(route['registry'])
        if not self.path.is_absolute():
            raise AccessDenied('Local hook registry must be configured by the service.')
        self.registry = read_registry(self.path)
        matches = [b for b in self.registry['bindings'] if b['client'] == route['client']]
        if len(matches) != 1 or Path(matches[0]['workspace']).resolve() != Path(route['workspace']).resolve():
            raise AccessDenied('Listener binding must select exactly one workspace.')
        self.binding = matches[0]
        if self.binding.get('memory') or self.registry.get('memory'):
            raise AccessDenied('Custom command hooks require the separate command adapter.')
        if self.binding.get('memory_home') and Path(self.binding['memory_home']).resolve() != self.home:
            raise AccessDenied('Unexpected memory service.')
        if 'approved' in route and {k:v for k,v in self.binding.items() if k!='enabled'} != route['approved']:
            raise AccessDenied('The task binding changed since registration.')
        if route['client']=='codex' and route.get('mcp_inline_units')==10000:
            # A transport limit is not part of the on-disk authorization.
            # Check the unmodified registry again at delivery time.
            selected = self.binding
            self.binding = _MCPBinding(selected)
            self.registry = dict(self.registry, bindings=[
                self.binding if item is selected else item for item in self.registry['bindings']])

    def check_query(self, query):
        if query and query.memory_home and query.memory_home.resolve() != self.home:
            raise AccessDenied('Query source must belong to the selected listener.')

    def prepare(self, event):
        try:
            item = self.fetch(event)
        except (OSError, RuntimeError, sqlite3.Error, Unavailable):
            return {}, 'unavailable'
        return MemoryHookResult(item['output'], self.home, item['receipt']), 'returned'

    def personal(self, client, payload):
        if not self.replaces_bridge or payload.get('agent_id') not in (None,payload['session_id']):
            return {}
        event = dict(payload, _native_hook_client=client)
        if client != 'codex' or event.get('hook_event_name') != 'UserPromptSubmit':
            return self.prepare(event)[0]
        # host_hook already found no task binding for this turn. Suppress
        # only the optional re-read of the very same registry during prepare.
        active = {'key': _turn_key(self.path, client, event)}
        token = _personal_turn.set(active)
        try:
            return self.prepare(event)[0]
        finally:
            active.clear()  # A copied context must not outlive the fetch.
            _personal_turn.reset(token)


def dispatch(route, home, payload, prepare):
    resident = Resident(route, home, prepare)
    if not resident.binding['enabled']:
        if route.get('replaces_bridge') and payload.get('hook_event_name')=='UserPromptSubmit':
            return None
        return {}, None
    client = route['client']
    output = host_hook(resident.path, client, payload, native_memory=route['rail_only'], resident=resident)
    receipt = delivered_memory_receipt(output)
    if not receipt and not getattr(output, 'delivery', None):
        return output, None

    def flushed(ack):
        if resident.registry != read_registry(resident.path):
            return False
        if getattr(output, 'delivery', None) and not acknowledge_return(resident.path, client, payload, output):
            return False
        return ack(receipt) if receipt else True

    return output, flushed
