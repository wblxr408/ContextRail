"""Replay the published rule lifecycle over official MCP stdio and real Bridge HTTP."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import timedelta
from importlib.metadata import version
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import Request, urlopen

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

RAIL = Path(__file__).resolve().parents[1]
TOOL = 'context.organization_rule'
RULE = '差旅报销'
TEXT = '报销差旅须提交原始票据。'


def require(condition, message):
    if not condition:
        raise AssertionError(message)


@asynccontextmanager
async def session(workspace, task, env):
    params = StdioServerParameters(command=sys.executable, cwd=str(RAIL), env=env,
        args=['-m', 'contextrail', 'mcp', '--workspace', str(workspace), '--task', task, '--session', 'reader'])
    async with stdio_client(params) as (rd, wr):
        async with ClientSession(rd, wr, read_timeout_seconds=timedelta(seconds=25)) as client:
            await client.initialize()
            yield client


async def replay(workspace, server):
    from contextrail import Store, Target
    from contextrail.project import load_project
    scope, team = '财务/出差', 'office'
    origin = f'http://127.0.0.1:{server.server_port}'
    db = server.registry
    a = db.enroll(team, 'author')['token']
    b = db.enroll(team, 'reviewer', 'reviewer')['token']
    db.access_admin('project', team=team, scope=scope)
    for member, level in [('author', 'write'), ('reviewer', 'review')]:
        db.access_admin('grant', team=team, scope=scope, subject_type='member', subject=member, level=level)

    def http(token, action, **data):
        req = Request(origin + '/api', data=json.dumps(dict(action=action, data=data)).encode(),
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'Origin': origin})
        with urlopen(req, timeout=8) as resp:
            return json.load(resp)

    configs = [load_project(workspace, overrides={'task': task}) for task in ('expense', 'unbound')]
    configs[0].store.parent.mkdir(parents=True, exist_ok=True)
    with Store(configs[0].store) as store:
        for cfg in configs:
            store.create_task(cfg.scope, Target('reader', 'local', 'external'), 'Read the pinned organization rule.',
                              allowed_providers=('local',))
    env = dict(RAIL_ORG_BRIDGE=json.dumps(dict(endpoint=origin, team=team, scope=scope, rail_scope=asdict(configs[0].scope))),
               BRIDGE_MEMBER_TOKEN=a, PYTHONIOENCODING='utf-8')
    proposal = http(a, 'propose-reviewed', scope=scope, rule=RULE, base=0, text=TEXT, source='规则手册 §5',
                    source_text=TEXT, quote=TEXT, operation='办理差旅报销', outside_operation='采购办公桌',
                    outcome='review', fact_at='2026-12-01T09:00:00+08:00')
    n = proposal['version']
    args = dict(rule=RULE, version=n, budget=1024)
    http(b, 'publish', rule=RULE, version=n)
    async with session(workspace, 'expense', env) as bound:
        require(TOOL in [t.name for t in (await bound.list_tools()).tools], 'Bound task cannot discover the rule tool')
        answer = await bound.call_tool(TOOL, args)
        require(not answer.isError, 'Bound task cannot read the active rule')
        active = json.loads(answer.content[0].text)
        require((active['team'], active['scope'], active['rule'], active['version'], active['status'], active['text'])
                == (team, scope, RULE, n, 'active', TEXT), 'A different rule, scope, version, or text was returned')
        async with session(workspace, 'unbound', env) as other:
            require(TOOL not in [t.name for t in (await other.list_tools()).tools], 'Tool was advertised in another task')
            denied = await other.call_tool(TOOL, args)
            require(denied.isError and TEXT not in denied.content[0].text, 'Direct unbound invocation returned rule text')
            reason = json.loads(denied.content[0].text)['error']['code']
            require(reason == 'access_denied', 'Direct unbound call did not return a scope denial')
        require(not http(b, 'view')['uses'], 'Reading active text created a use')
        http(b, 'withdraw', rule=RULE, version=n, reason='政策到期')
        later = await bound.call_tool(TOOL, args)
        require(not later.isError, 'The current session lost the historical reference')
        historical = json.loads(later.content[0].text)
        require(historical == {**{k: active[k] for k in ('schema','team','scope','rule','version')}, 'status':'withdrawn'},
                'Withdrawn rule returned stale content or incorrect identity')
        require(not http(b, 'view')['uses'], 'Reading historical status created a use')
    return dict(mcp=version('mcp'), bound_tool_listed=True, pinned_version=n, active_text_matched=True,
                unbound_tool_listed=False, direct_unbound_call=reason, after_withdrawal=historical['status'],
                after_withdrawal_content=False, uses_after_active_read=0, uses_after_historical_read=0)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bridge-checkout', type=Path, required=True)
    args = p.parse_args()
    sys.path[:0] = [str(RAIL), str(args.bridge_checkout.resolve()/'app')]
    from org_web import make_server
    with TemporaryDirectory(prefix='rail-org-mcp-') as tmp:
        workspace = Path(tmp)
        with make_server(workspace/'org.sqlite3', 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                print(json.dumps(asyncio.run(replay(workspace, server)), indent=2))
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    main()
