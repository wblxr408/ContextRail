"""One set of authorized tools shared by managed and general MCP readers."""

import asyncio
import os
import sqlite3
import time

from .capabilities import HostCapabilities
from .errors import InvalidRequest, RailError
from .host import ContextTools
from .models import canonical
from .project import CONTEXT_DEFAULTS


class QueryCancelled(RailError):
    code = "query_cancelled"


def _handlers(tools, tool_profile):
    from uuid import uuid4
    generation=uuid4().hex
    capabilities = HostCapabilities.read_only()
    project = getattr(tools, "config_view", {})
    default_packet_budget = min(project.get("context_bytes", CONTEXT_DEFAULTS["context_bytes"]), tools.max_read_bytes)

    def definitions_for_client():
        definitions = ContextTools.definitions(tool_profile) + [{"name": "context.capabilities",
            "description": "Report trusted adapter capabilities and explicit unknown host controls.",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}}]
        definitions.append({"name": "context.packet", "description": "Read a source-checked Bridge task packet at an exact snapshot. No refresh or write access.",
            "input_schema": {"type": "object", "properties": {"snapshot": {"type": "string", "minLength": 1},
                "budget": {"type": "integer", "minimum": 1, "maximum": tools.max_read_bytes},
                "query": {"type": "string", "minLength": 1, "maxLength": 2048},
                "prefer_frequent_reads": {"type": "boolean"}},
                "required": ["snapshot"], "additionalProperties": False}})
        if os.environ.get('RAIL_ORG_BRIDGE'):
            from . import org_knowledge
            if org_knowledge.binding(tools.scope):
                definitions.append(org_knowledge.TOOL)
        result=[]
        for item in definitions:
            schema = item['input_schema']
            if item['name'] == 'context.get' and 'focus_bytes' in schema.get('properties', {}):
                props = dict(schema['properties'])
                props['focus_bytes'] = {**props['focus_bytes'], 'maximum': tools.max_read_bytes}
                schema = {**schema, 'properties': props}
            elif item['name'] == 'context.repo_map' and 'budget' in schema.get('properties', {}):
                props = dict(schema['properties'])
                props['budget'] = {**props['budget'], 'maximum': tools.max_read_bytes}
                schema = {**schema, 'properties': props}
            inquiry = item['name'] == 'context.query'
            external = inquiry or item['name'] == 'context.organization_rule'
            hints = dict(readOnlyHint=not inquiry, destructiveHint=False, idempotentHint=not inquiry, openWorldHint=external)
            result.append(dict(name=item['name'], description=item['description'], annotations=hints, inputSchema=schema))
        return result


    # ContextTools validates every field and produces our stable error envelope;
    # the SDK's default validator returns free-form, non-JSON errors instead.
    async def call_tool(name, arguments, request_id):
        cancellation = None
        try:
            accounting_options = {}
            query_result = None
            query_error = None
            if name == 'context.query':
                from .federation import run_query_async
                accounting_options['started_at'] = time.perf_counter()
                try:
                    query_result = await run_query_async(tools.query_steps(arguments, async_model=True))
                except asyncio.CancelledError as exc:
                    cancellation = exc
                    query_error = QueryCancelled('The caller cancelled this query.')
                except (RailError, sqlite3.Error) as exc:
                    query_error = exc
            def invoke():
                if name=='context.organization_rule':
                    from .org_knowledge import call
                    return call(tools,arguments)
                if name == 'context.query':
                    if query_error is not None:
                        raise query_error
                    return query_result
                if name=='context.capabilities':
                    tools.store.session(tools.scope,tools.session_id)
                    if arguments!={}:raise InvalidRequest('Capability reporting accepts no arguments.')
                    return capabilities.describe()
                if name=='context.packet':
                    from .bridge import BridgeEvidence
                    from .models import integer
                    tools._keys(arguments,required={'snapshot'},optional={'budget','prefer_frequent_reads','query'})
                    budget=arguments.get('budget',default_packet_budget);integer(budget,1)
                    if budget>tools.max_read_bytes:raise InvalidRequest('Packet context budget exceeds the bound reader limit.')
                    packet = BridgeEvidence(tools.store,tools.scope,tools.session_id).packet(
                        arguments['snapshot'], budget=budget,
                        prefer_frequent_reads=arguments.get('prefer_frequent_reads', False),query=arguments.get('query'))
                    if tools.query_binding is not None:
                        from .federation import bound_sources
                        from .profile_brief import attach_profile
                        packet = attach_profile(packet,bound_sources(tools),packet['context']['task'],budget)
                    return packet
                if name == "context.get":
                    return tools.call(name, arguments, include_provenance=True)
                return tools.call(name,arguments)
            from .accounting import HostAccounting
            if name not in {'context.metrics','context.efficiency','context.read_heat'}:
                result=HostAccounting(tools.store,tools.scope,tools.session_id).call_tool(tools,name,arguments,
                    observation_id='mcp-'+generation+'-'+str(request_id),invoke=invoke,**accounting_options)
            else:result=invoke()
            return canonical(result), False
        except RailError as exc:
            if cancellation is not None:
                raise cancellation
            error = {"code": exc.code, "message": str(exc)}
        except sqlite3.Error:
            error = {"code": "storage_error", "message": "Local storage is unavailable."}
        return canonical({"error": error}), True

    return definitions_for_client, call_tool


async def run_stdio(tools: ContextTools, *, tool_profile="full"):
    definitions, invoke = _handlers(tools, tool_profile)
    # The session name selects only a wire codec. Every call still goes
    # through the very same Store authorization and accounting above.
    if tools.session_id == 'reader-codex-' + tools.scope.key[:16]:
        if os.environ.get('CONTEXTRAIL_MCP_SDK') != '1':
            from .codex_stdio import serve
            return await serve(definitions, invoke)
    try:
        from mcp import types
        from mcp.server.lowlevel import NotificationOptions, Server
        from mcp.server.models import InitializationOptions
        from mcp.server.stdio import stdio_server
    except ImportError:
        raise InvalidRequest("Install the optional MCP adapter: pip install 'contextrail[mcp]'.") from None
    sdk_v2 = not hasattr(Server, "list_tools")

    async def list_tools():
        result = []
        for item in definitions():
            hints = item.pop('annotations')
            if sdk_v2:
                item['input_schema'] = item.pop('inputSchema')
                hints = dict(read_only_hint=hints['readOnlyHint'], destructive_hint=hints['destructiveHint'],
                             idempotent_hint=hints['idempotentHint'], open_world_hint=hints['openWorldHint'])
            result.append(types.Tool(**item, annotations=types.ToolAnnotations(**hints)))
        return result

    async def call_tool(name, arguments, request_id):
        text, error = await invoke(name, arguments, request_id)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                    **({"is_error": error} if sdk_v2 else {"isError": error}))

    if sdk_v2:
        async def on_list_tools(ctx,params):
            return types.ListToolsResult(tools=await list_tools())
        async def on_call_tool(ctx,params):
            return await call_tool(params.name,params.arguments or {},ctx.request_id)
        server=Server('contextrail',version='0.1.0',on_list_tools=on_list_tools,on_call_tool=on_call_tool)
        initialization=server.create_initialization_options()
    else:
        server=Server('contextrail')
        server.list_tools()(list_tools)
        async def legacy_call(name,arguments):
            return await call_tool(name,arguments,server.request_context.request_id)
        server.call_tool(validate_input=False)(legacy_call)
        initialization=InitializationOptions(server_name='contextrail',server_version='0.1.0',
            capabilities=server.get_capabilities(NotificationOptions(),{}))
    async with stdio_server() as (read, write):
        await server.run(read,write,initialization)
