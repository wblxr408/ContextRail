"""Explicit local client bindings and a single existing-memory hook composition.

Generated files are reviewable configuration, not proof of native activation.
No transcript is opened, no model is invoked, and no memory daemon is installed.
"""

import copy
import json
import math
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import tempfile
import time
import tomllib
import uuid

from .bridge import BridgeEvidence
from .errors import AccessDenied, BudgetExceeded, Conflict, InvalidRequest, RailError, Unavailable
from .models import Lease, Scope, Target, canonical, digest, identifier, integer, ref_sort_key, unicode_text
from .local_process import run_local
from .native_paths import native_path
from .project_lifecycle import read_project_lifecycle
from .store import Store


CLIENTS = ("codex", "claude")
MAX_CONFIG = 2 * 1024 * 1024


def _read_json(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise InvalidRequest("Client configuration exceeds 2 MiB.")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise InvalidRequest("Client configuration must be valid UTF-8 JSON.") from None


def _argv(value):
    if not isinstance(value, list) or not value or len(value) > 64:
        raise InvalidRequest("Existing memory command must be a nonempty argv array.")
    for arg in value:
        if not isinstance(arg, str) or not arg or "\x00" in arg:
            raise InvalidRequest("Memory command arguments must be nonempty text.")
        unicode_text(arg)
    return value


def _write_json(path, value):
    path = Path(path)
    # Same-directory replacement makes a toggle visible as one complete document.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="rail-binding-", suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(canonical(value).encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
    try:
        delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, None)
        for delay in delays:
            try:
                os.replace(temporary, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or exc.winerror not in {5, 32, 33}:
                    raise
                if delay is None:
                    raise Conflict("Client registry is occupied. Release the file before changing the binding.") from None
                time.sleep(delay)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_memory(memory):
    if memory is not None:
        if not isinstance(memory, dict) or set(memory) - {"command", "timeout_seconds"}:
            raise InvalidRequest("Invalid existing memory hook configuration.")
        _argv(memory.get("command"))
        timeout = memory.get("timeout_seconds", 18)
        if type(timeout) not in (int, float) or not 0 < timeout <= 20 or not math.isfinite(timeout):
            raise InvalidRequest("Memory timeout must be finite, positive and at most 20 seconds.")


def read_registry(path):
    registry = _read_json(path)
    if not isinstance(registry, dict) or registry.get("schema") != 1 or set(registry) - {"schema", "memory", "bindings"}:
        raise InvalidRequest("Unsupported native client registry.")
    if not isinstance(registry.get("bindings"), list):
        raise InvalidRequest("Registry requires explicit bindings.")
    _validate_memory(registry.get("memory"))
    for binding in registry["bindings"]:
        keys = {"client", "workspace", "store", "scope", "session", "base_snapshot", "owner", "enabled", "context_bytes", "hook_bytes"}
        if (not isinstance(binding, dict) or not keys <= binding.keys() or binding.keys() - keys - {"memory", "memory_home", "query_binding", "context_assistance", "native_session_binding", "packet_armor", "resident"}
                or binding["client"] not in CLIENTS or type(binding["enabled"]) is not bool):
            raise InvalidRequest("Invalid native task binding.")
        if binding.get("packet_armor") is not None and binding["packet_armor"] not in ("envelope", "delimiter", "prefix"):
            raise InvalidRequest("Binding packet_armor must be envelope, delimiter, or prefix.")
        _validate_memory(binding.get("memory"))
        if "resident" in binding:
            route = binding["resident"]
            if (not isinstance(route,dict) or set(route)!={"name","home","rail_only"}
                    or type(route["rail_only"]) is not bool or not isinstance(route["home"],str)
                    or not Path(route["home"]).is_absolute() or binding.get("memory") or registry.get("memory")):
                raise InvalidRequest("Invalid resident client route.")
            identifier(route["name"])
        home = binding.get("memory_home")
        if home is not None and (not isinstance(home, str) or not Path(home).is_absolute() or binding.get("query_binding")):
            raise InvalidRequest("Bind one absolute memory home directly or through the query binding.")
        if binding.get('native_session_binding','explicit') not in ('explicit','current_hook','current_files'):
            raise InvalidRequest('Native session binding must be explicit, current_hook or current_files.')
        if binding.get('native_session_binding')=='current_files' and not binding.get('context_assistance'):
            raise InvalidRequest('File reminders for fresh sessions require context assistance.')
        if type(binding.get('context_assistance',False)) is not bool:
            raise InvalidRequest('Context assistance switch must be boolean.')
        if binding.get('context_assistance') and (not isinstance(binding.get('query_binding'),str) or not Path(binding['query_binding']).is_absolute()):
            raise InvalidRequest('Context assistance requires an absolute trusted query binding.')
        if not isinstance(binding["scope"], dict) or set(binding["scope"]) != {"tenant", "project", "branch", "task"}:
            raise InvalidRequest("Binding requires an exact scope object.")
        if not isinstance(binding["owner"], dict) or set(binding["owner"]) != {"session", "epoch"}:
            raise InvalidRequest("Binding requires an explicit owner lease.")
        Scope(**binding["scope"])
        Lease(**binding["owner"])
        identifier(binding["session"])
        identifier(binding["base_snapshot"])
        for key in ("workspace", "store"):
            if not isinstance(binding[key], str) or not Path(binding[key]).is_absolute():
                raise InvalidRequest("Binding paths must be absolute host configuration.")
        for key in ("context_bytes", "hook_bytes"):
            integer(binding[key], 1)
            if binding[key] > 16 * 1024 * 1024:
                raise InvalidRequest("Binding byte budgets cannot exceed 16 MiB.")
    return registry


def prepare_clients(store, config, lease, base_snapshot, output, *, clients=CLIENTS, memory_command=None,
                    context_bytes=None, hook_bytes=None, task_memory_command=None, native_memory_clients=(), query_binding=None, context_assistance=False,
                    tool_profile="daily", allow_repo_local=False, trust_attestation=None, resident_home=None):
    from dataclasses import asdict
    from .client_config import is_repo_local_host_config_path, validate_trust_attestation
    settings = config.context_settings()
    if tool_profile not in ("daily", "balanced", "full"):
        raise InvalidRequest("Unknown tool profile.")
    for key, override in (("context_bytes", context_bytes), ("hook_bytes", hook_bytes)):
        if override is not None:
            integer(override, 1)
            if override > 16 * 1024 * 1024:
                raise InvalidRequest("Binding byte budgets cannot exceed 16 MiB.")
            settings[key] = override
            settings["sources"][key] = "explicit"
    context_bytes, hook_bytes = settings["context_bytes"], settings["hook_bytes"]
    clients = tuple(clients)
    if resident_home is not None:
        resident_home = Path(resident_home).resolve()
        launcher = resident_home/'app'/('native-hook.exe' if os.name=='nt' else 'native-hook')
        if not launcher.is_file() or memory_command or task_memory_command:
            raise InvalidRequest("A resident layout requires the installed native launcher and no custom memory command.")
    if query_binding is not None:
        from .query_sources import QueryBinding
        source = QueryBinding.load(query_binding,config.scope.task,config.workspace)
        if resident_home and source.memory_home and source.memory_home.resolve()!=resident_home:
            raise InvalidRequest("Resident query and launcher must use the same service.")
        query_binding=Path(query_binding).resolve()
    if not clients or len(set(clients)) != len(clients) or any(client not in CLIENTS for client in clients):
        raise InvalidRequest("Choose distinct supported clients.")
    if set(native_memory_clients) - set(clients):
        raise InvalidRequest("Native memory delivery must name one of the prepared clients.")
    output = Path(output).resolve()
    if is_repo_local_host_config_path(config.workspace, output):
        if not allow_repo_local:
            raise AccessDenied(
                "Refusing to stage client layout inside repo-local .claude/.codex/.mcp.json "
                "without explicit allow_repo_local=True and human trust_attestation (CVE-2025-59536 / CVE-2025-61260)."
            )
        validate_trust_attestation(trust_attestation, config.workspace)
    if output.exists():
        raise InvalidRequest("Generate into a new layout directory; existing configuration is never overwritten.")
    if context_assistance and query_binding is None:
        raise InvalidRequest("Context assistance requires an exact existing-memory query binding.")
    command = _argv(_read_json(memory_command)) if memory_command else None
    task_command = _argv(_read_json(task_memory_command)) if task_memory_command else None
    bridge = BridgeEvidence(store, config.scope, lease.session)
    snapshot = bridge.refresh(base_snapshot, lease)
    # A hard-context error must be reviewable before generating any hook files.
    bridge.packet(snapshot, budget=context_bytes)
    owner = store.session(config.scope, lease.session)
    registry = {"schema": 1, "memory": {"command": command, "timeout_seconds": 18} if command else None, "bindings": []}
    readers = []
    for client in clients:
        reader = Target("reader-" + client + "-" + config.scope.key[:16], owner.provider, "client-managed-model-unknown")
        readers.append(reader)
        registry["bindings"].append({"client": client, "workspace": str(config.workspace), "store": str(config.store),
            "scope": asdict(config.scope), "session": reader.session, "base_snapshot": base_snapshot,
            "owner": asdict(lease), "enabled": True, "context_bytes": context_bytes, "hook_bytes": hook_bytes})
        if query_binding is not None:
            registry["bindings"][-1]["query_binding"] = str(query_binding)
        if context_assistance:
            registry["bindings"][-1]["context_assistance"] = True
        if task_command:
            registry["bindings"][-1]["memory"] = {"command": task_command, "timeout_seconds": 18}
        if resident_home:
            registry["bindings"][-1]["resident"] = {"name":"rail-"+uuid.uuid4().hex,
                "home":str(resident_home),"rail_only":client in native_memory_clients}
    # Validate with the same consumer contract before membership/file publication.
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix="rail-client-stage-") as stage:
        stage = Path(stage)
        (stage / "registry.json").write_text(canonical(registry), encoding="utf-8")
        read_registry(stage / "registry.json")
        source_root = str(Path(__file__).resolve().parent.parent)
        (stage / "entry.py").write_text("# Generated entry points to one source tree; no service is copied.\n"
            + "import sys\nsys.path.insert(0," + repr(source_root) + ")\nfrom contextrail.cli import main\nraise SystemExit(main())\n", encoding="utf-8")
        profiles = {}
        for client, reader in zip(clients, readers):
            args = ["-u", str(output / "entry.py"), "mcp", "--workspace", str(config.workspace), "--store", str(config.store),
                    "--project-id", config.scope.project, "--tenant", config.scope.tenant, "--task", config.scope.task,
                    "--session", reader.session, "--tool-profile", tool_profile]
            if config.config:
                args += ["--config", str(config.config)]
            if config.defaults and config.defaults_explicit:
                args += ["--defaults", str(config.defaults)]
            for key in ("read_bytes", "response_bytes", "context_bytes"):
                if settings["sources"][key] == "explicit":
                    args += ["--" + key.replace("_", "-"), str(settings[key])]
            if query_binding is not None:args+=['--query-binding',str(query_binding)]
            server = {"command": sys.executable, "args": args}
            hook_args = [sys.executable.replace("\\", "/"), "-u", (output / "entry.py").as_posix(), "host-hook", "--registry",
                         (output / "registry.json").as_posix(), "--client", client]
            if client in native_memory_clients:
                hook_args.append("--native-memory")
            # Both native command-hook APIs use a shell command string.
            hook_command = subprocess.list2cmdline(hook_args) if os.name == "nt" else __import__("shlex").join(hook_args)
            handler = {"type": "command", "command": hook_command, "timeout": 25}
            if resident_home:
                import shlex
                route = next(b['resident'] for b in registry['bindings'] if b['client']==client)
                vector = [launcher.as_posix(),'--home',resident_home.as_posix(),'--client',client,
                          '--binding',route['name']]
                if route['rail_only']:
                    vector.append('--rail-only')
                vector.extend(['--',*hook_args,'--bridge-home',resident_home.as_posix()])
                handler['command'] = shlex.join(vector)
                if client=='codex' and os.name=='nt':
                    handler['commandWindows'] = "& "+" ".join("'"+arg.replace("'","''")+"'" for arg in vector)
            if client == "codex":
                handler["additionalContextLimit"] = 12000
                name = "codex.config.toml"
                (stage / name).write_text("[mcp_servers.contextrail]\ncommand = " + json.dumps(server["command"]) + "\nargs = " +
                                          json.dumps(args, ensure_ascii=False) + "\n", encoding="utf-8")
                hook_name = "codex.hooks.json"
            else:
                name = "claude.mcp.json"
                (stage / name).write_text(canonical({"mcpServers": {"contextrail": server}}), encoding="utf-8")
                hook_name = "claude.settings.json"
            hooks = {"hooks": {"UserPromptSubmit": [{"hooks": [handler]}]}}
            if context_assistance:
                for event in ("PostCompact", "SessionStart", "PostToolUse", "PreToolUse"):
                    # One native invocation; it dispatches the actual event from stdin.
                    event_handler = copy.deepcopy(handler)
                    if event == 'PostCompact': event_handler.pop('additionalContextLimit',None)
                    hooks["hooks"][event] = [{"hooks": [event_handler]}]
            (stage / hook_name).write_text(canonical(hooks), encoding="utf-8")
            profiles[client] = {"mcp_config": str(output / name), "hook_config": str(output / hook_name),
                                "reader": reader.session, "memory_delivery": "existing_native_hook" if client in native_memory_clients else "composed_wrapper",
                                "hook_activation": "native_review_required" if client == "codex" else "prepared_not_activated"}
        for reader in readers:
            store.register_reader(config.scope, lease, reader)
        # The directory appears only once all generated files are complete.
        os.rename(stage, output)
    return {"registry": str(output / "registry.json"), "entry": str(output / "entry.py"), "source_root": source_root,
            "snapshot": snapshot, "base_snapshot": base_snapshot, "clients": profiles,
            "configuration": settings, "state": "prepared_not_deployed"}


def registry_revision(registry):
    from .models import digest
    return digest(canonical(registry).encode("utf-8"))


def toggle_client(path, client, enabled, *, expected_revision=None):
    from .client_config import registry_lock
    if type(enabled) is not bool:
        raise InvalidRequest("Client enabled must be boolean.")
    path = Path(path).resolve()
    with registry_lock(path):
        registry = read_registry(path)
        if expected_revision is not None and registry_revision(registry) != expected_revision:
            raise Conflict("Project settings changed. Reload before saving.")
        matches = [binding for binding in registry["bindings"] if binding["client"] == client]
        if not matches:
            raise InvalidRequest("No binding exists for this client.")
        for binding in matches:
            binding["enabled"] = enabled
        _write_json(path, registry)
    return {"client": client, "enabled": enabled, "memory_hook": "unchanged"}


def install_clients(
    layout,
    workspace,
    *,
    clients=CLIENTS,
    target_scope="user",
    user_home=None,
    adopt_layout=None,
    allow_repo_local=False,
    trust_attestation=None,
    claude_version=None,
    codex_version=None,
):
    """S4 safe installer: writes Hook & MCP wiring to user-level config by default."""
    from .client_config import install_clients as _install_clients
    return _install_clients(
        layout,
        workspace,
        clients=clients,
        adopt_layout=adopt_layout,
        target_scope=target_scope,
        user_home=user_home,
        allow_repo_local=allow_repo_local,
        trust_attestation=trust_attestation,
        claude_version=claude_version,
        codex_version=codex_version,
    )


def uninstall_clients(
    workspace,
    *,
    clients=CLIENTS,
    target_scope="user",
    user_home=None,
):
    """Remove ContextRail-owned Hook & MCP wiring (user-level by default)."""
    from .client_config import uninstall_clients as _uninstall_clients
    return _uninstall_clients(workspace, clients=clients, target_scope=target_scope, user_home=user_home)


def apply_project_clients(
    layout,
    workspace,
    *,
    clients=CLIENTS,
    adopt_layout=None,
    target_scope=None,
    user_home=None,
    allow_repo_local=None,
    trust_attestation=None,
    claude_version=None,
    codex_version=None,
):
    """Compatibility entry point using the same safe scope and trust checks as install_clients."""
    return install_clients(
        layout,
        workspace,
        clients=clients,
        adopt_layout=adopt_layout,
        target_scope=target_scope,
        user_home=user_home,
        allow_repo_local=allow_repo_local,
        trust_attestation=trust_attestation,
        claude_version=claude_version,
        codex_version=codex_version,
    )


def remove_project_clients(
    workspace,
    *,
    clients=CLIENTS,
    target_scope=None,
    user_home=None,
):
    """Remove only unchanged entries recorded in the active ownership receipt."""
    from .client_config import change_clients
    return change_clients(workspace, clients, target_scope=target_scope, user_home=user_home)


class MemoryHookResult(dict):
    """Private transport receipt; ordinary JSON contains only native output."""
    def __init__(self, output, home, receipt):
        super().__init__(output)
        self.memory_home = str(home)
        self.memory_receipt = receipt
        self.memory_text = output.get('hookSpecificOutput', {}).get('additionalContext', '')


def memory_hook_transport(result):
    nonce = os.environ.get('CONTEXTRAIL_MEMORY_DELIVERY')
    if nonce and isinstance(result, MemoryHookResult):
        return {'transport': 'contextrail.memory-prepared.v1', 'nonce': nonce,
                'output': dict(result), 'home': result.memory_home, 'receipt': result.memory_receipt}
    return result


def delivered_memory_receipt(result):
    """Only full optional evidence successfully flushed by its final owner counts."""
    if not isinstance(result, MemoryHookResult) or not result.memory_receipt:
        return
    if result.get('decision') == 'block' or result.get('continue') is False:
        return
    text = result.get('hookSpecificOutput', {}).get('additionalContext', '')
    if text != result.memory_text:
        try:
            context = json.loads(text)
        except (ValueError, TypeError):
            return
        from .packet_armor import prepare_rendered_context, VALID_ARMOR_MODES
        if not isinstance(context, dict) or context.get("schema") not in (
            "contextrail.native-context/v1", "contextrail.memory-preview.v1"
        ):
            return
        memory = context.get("memory")
        boundary = context.get("data_boundary")
        if not isinstance(memory, dict) or memory.get("truncated") or not isinstance(boundary, dict):
            return
        mode = boundary.get("mode")
        if not isinstance(mode, str) or mode not in VALID_ARMOR_MODES:
            return
        task = context.get("task", {})
        if not isinstance(task, dict):
            return
        anchor = {k: task[k] for k in ("task_id", "bridge_snapshot", "snapshot") if k in task}
        expected = prepare_rendered_context(
            {"task": anchor, "memory": {"text": result.memory_text}}, armor_mode=mode
        )
        if memory.get("text") != expected["memory"]["text"]:
            return
    return result.memory_receipt


def acknowledge_memory_return(result):
    if not delivered_memory_receipt(result):
        return
    application = str(Path(result.memory_home) / 'app')
    sys.path.insert(0, application)
    try:
        from memory_integration import acknowledge_hook
        from resource_client import RemoteRuntime
        runtime = RemoteRuntime(result.memory_home)
        try:
            acknowledge_hook(runtime, result.memory_receipt)
        finally:
            runtime.close()
    except (OSError, RuntimeError, TimeoutError, sqlite3.Error):
        # Prepared remains retryable if recording delivery itself fails.
        pass
    finally:
        sys.path.pop(0)


def existing_memory_hook(home, payload, *, mode="adaptive", deadline=None):
    """Reuse the installed Hook formatter and its existing shared main runtime.

    The installed Bridge owns scoped retrieval, optional deadlines and receipts.
    Its caller acknowledges only after the final native stdout has flushed.
    """
    if mode not in {"adaptive", "hybrid", "text"}:
        raise InvalidRequest("Choose adaptive, hybrid or explicit text retrieval.")
    deadline = min(deadline, time.monotonic() + 2) if deadline is not None else time.monotonic() + 2
    home = Path(home).resolve()
    application = home / "app"
    if not (application / "memory_integration.py").is_file() or not (application / "resource_client.py").is_file():
        raise Unavailable("The existing main-memory Hook and shared runtime are required.")
    sys.path.insert(0, str(application))
    try:
        from memory_integration import prepare_hook
        from resource_client import RemoteRuntime
        runtime = RemoteRuntime(home)
        try:
            try:
                # Older Bridge adapters cannot enforce the shared optional
                # deadline. Preserve required Rail context and skip that work.
                from inspect import signature
                if 'deadline' not in signature(prepare_hook).parameters:
                    return MemoryHookResult({}, home, None)
                prepared = prepare_hook(runtime, payload, deadline=deadline,
                                        mode='adaptive' if mode == 'hybrid' else mode)
                return MemoryHookResult(prepared['output'], home, prepared['receipt'])
            except (RuntimeError, ConnectionError, TimeoutError) as exc:
                raise Unavailable("The existing shared main-memory runtime could not complete this Hook.") from exc
        finally:
            runtime.close()
    finally:
        sys.path.pop(0)


def _memory_hook(memory, payload):
    if memory is None:
        return {}, "not_configured"
    try:
        nonce = uuid.uuid4().hex
        deadline = time.monotonic() + min(2, memory.get('timeout_seconds', 18))
        env = dict(os.environ, PYTHONIOENCODING="utf-8", CONTEXTRAIL_MEMORY_DELIVERY=nonce,
                   CONTEXTRAIL_OPTIONAL_DEADLINE=str(deadline))
        completed = run_local(memory["command"], input=canonical(payload).encode("utf-8"),
                              env=env, timeout=max(.001, deadline-time.monotonic()))
        if completed.stderr:
            print(completed.stderr[:4096].decode("utf-8", errors="replace").rstrip(), file=sys.stderr)
        if completed.returncode:
            return {"systemMessage": "The existing memory hook failed; current task context is evaluated separately."}, "failed"
        if len(completed.stdout) > MAX_CONFIG:
            raise ValueError()
        result = json.loads(completed.stdout)
        if not isinstance(result, dict):
            raise ValueError()
        if result.get('transport') == 'contextrail.memory-prepared.v1':
            if result.get('nonce') != nonce or not isinstance(result.get('output'), dict) or not isinstance(result.get('home'), str):
                raise ValueError()
            result = MemoryHookResult(result['output'], result['home'], result.get('receipt'))
        return result, "returned"
    except subprocess.TimeoutExpired:
        return {"systemMessage": "The existing memory hook timed out."}, "timed_out"
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {"systemMessage": "The existing memory hook is unavailable or returned invalid JSON."}, "unavailable"


def host_hook(path, client, payload, *, native_memory=False, resident=None):
    if isinstance(payload, dict) and payload.get("hook_event_name") != "UserPromptSubmit":
        from .native_assistance import assist
        return assist(path, client, payload, resident=resident)
    if client not in CLIENTS or not isinstance(payload, dict) or payload.get("hook_event_name") != "UserPromptSubmit":
        raise InvalidRequest("Only the configured clients' UserPromptSubmit event is supported.")
    identifier(payload.get("session_id"))
    if not isinstance(payload.get("prompt"), str) or not payload["prompt"].strip():
        raise InvalidRequest("UserPromptSubmit requires the native prompt text.")
    unicode_text(payload["prompt"])
    if not isinstance(payload.get("cwd"), str) or not Path(payload["cwd"]).is_absolute():
        raise InvalidRequest("Native cwd must be an absolute path.")
    cwd = native_path(payload["cwd"]).resolve()
    turn = payload.get("turn_id")
    if turn is not None:
        identifier(turn)
    registry = read_registry(path) if resident is None else resident.registry
    matches = [binding for binding in registry["bindings"] if binding["client"] == client and
               cwd.is_relative_to(native_path(binding["workspace"]).resolve())]
    if len(matches) > 1:
        raise InvalidRequest("Native cwd matches multiple explicit task bindings; choose one in the registry.")
    from .native_assistance import submission
    active = matches[0] if matches and matches[0]["enabled"] else None
    binding, query, recovery = submission(active, client, payload, resident=resident)
    if recovery is not None:
        return recovery
    if resident is not None and not binding:
        return resident.personal(client,payload)
    home = query.memory_home if query else binding and binding.get('memory_home')
    if home and not read_project_lifecycle(home, binding['workspace'])['allows_current_use']:
        return {}
    if resident is not None:
        # No command from a workspace registry may run inside the listener.
        status = "provided_by_existing_native_hook_not_observed" if native_memory else "returned"
        return _task_context(binding, payload, client, {}, status,
                             provider=None if native_memory else resident.prepare, profile_query=query)
    memory = (binding and binding.get("memory")) or registry.get("memory")
    memory_payload = dict(payload)
    # Only a composed memory hook consumes the trusted generation override.
    # The task path still checks its own generation against the refreshed snapshot.
    if binding and memory is not None and not native_memory:
        memory_payload['cwd'] = str(cwd)
        scope = Scope(**binding['scope'])
        # The trusted binding owns task identity. A compact event starts a new
        # delivery generation even when the client reuses the native session.
        if Path(binding['store']).is_file():
            with Store(binding['store']) as store:
                generation = _generation(store, scope, client, payload['session_id'])
            memory_payload['task_id'] = scope.task
            memory_payload['context_generation'] = [binding['base_snapshot'], binding['owner']['epoch'],
                                                    generation if generation is not None else 0]
    original, memory_status = ({}, "provided_by_existing_native_hook_not_observed") if native_memory else _memory_hook(memory, memory_payload)
    if not binding or original.get("decision") == "block" or original.get("continue") is False:
        return original
    return _task_context(binding, payload, client, original, memory_status)


_NATIVE_HEADER_KEYS = ("schema", "history_control", "history_replaced", "data_boundary")
_NATIVE_TASK_PREFIX_KEYS = (
    "task_id", "bridge_scope", "bridge_snapshot", "manifest_ref",
    "required_ids", "deferred_count", "export_current", "resume_intent",
    "trust", "unit", "origin",
)
_NATIVE_TASK_TAIL_KEYS = (
    "units", "budget", "loss", "transport_view", "portable",
    "snapshot", "delivery", "recover",
)
_V2_CONTEXT_PREFIX_KEYS = (
    "schema", "read_tool", "list_tool", "range_unit", "cache", "scope",
    "stable_evidence", "task",
)
_V2_CONTEXT_TAIL_KEYS = (
    "query_selection", "available", "available_total", "available_truncated",
    "snapshot", "target",
)
_NATIVE_CONTEXT_TAIL_KEYS = (
    "cache_prefix", "personal_profile", "memory", "loss", "origin", "recovery",
)


def _render_native_context(context: dict, *, armor_mode: str = "envelope") -> tuple[str, dict]:
    """Serialize native-context/v1 with append-only prefix order and exact prefix sha256.

    Prefix layout: static header (including deterministic S3 data_boundary) ->
    task metadata & context header -> pinned stable_evidence -> slow-changing
    L0 task -> pinned required evidence items. Volatile per-turn fields
    (optional evidence, query_selection, cold catalog, memory excerpt, loss
    stats, origin turn_id/event, compaction recovery UUID) stay strictly at the
    tail so identical required sets produce byte-identical prefixes across turns
    and post-compaction resumes.
    """
    from .packet_armor import prepare_rendered_context

    context = prepare_rendered_context(context, armor_mode=armor_mode)
    top_header = [(k, context[k]) for k in _NATIVE_HEADER_KEYS if k in context]
    prefix_parts = [canonical(k) + ":" + canonical(v) for k, v in top_header]
    task = context["task"]

    task_prefix_items = []
    for k in _NATIVE_TASK_PREFIX_KEYS:
        if k in task:
            task_prefix_items.append(canonical(k) + ":" + canonical(task[k]))

    ctx = task.get("context", {})
    ctx_prefix_items = []
    stable_ev = []
    extracted_query_selection = None
    for k in _V2_CONTEXT_PREFIX_KEYS:
        if k not in ctx:
            continue
        val = ctx[k]
        if k == "stable_evidence" and isinstance(val, list):
            stable_ev = sorted(val, key=lambda row: ref_sort_key(row["ref"]))
            val = stable_ev
        elif k == "task" and isinstance(val, dict) and "query_selection" in val:
            extracted_query_selection = val["query_selection"]
            val = {tk: tv for tk, tv in val.items() if tk != "query_selection"}
        ctx_prefix_items.append(canonical(k) + ":" + canonical(val))

    evidence_rows = ctx.get("evidence", [])
    req_ev = sorted((row for row in evidence_rows if row.get("required")), key=lambda row: ref_sort_key(row["ref"]))
    opt_ev = [row for row in evidence_rows if not row.get("required")]

    prefix_head = (
        "{"
        + ",".join(prefix_parts)
        + ("," if prefix_parts else "")
        + '"task":{'
        + ",".join(task_prefix_items)
        + ("," if task_prefix_items else "")
        + '"context":{'
        + ",".join(ctx_prefix_items)
        + ("," if ctx_prefix_items else "")
        + '"evidence":['
        + ",".join(canonical(row) for row in req_ev)
    )
    prefix_bytes = prefix_head.encode("utf-8")
    cache_prefix = {
        "bytes": len(prefix_bytes),
        "required_refs": len(stable_ev) + len(req_ev),
        "sha256": digest(prefix_bytes),
    }

    evidence_tail = (
        ("," if req_ev and opt_ev else "")
        + ",".join(canonical(row) for row in opt_ev)
        + "]"
    )
    ctx_seen = set(_V2_CONTEXT_PREFIX_KEYS) | {"evidence"}
    ctx_tail_items = []
    for k in _V2_CONTEXT_TAIL_KEYS:
        if k == "query_selection":
            if "query_selection" in ctx:
                ctx_tail_items.append(canonical(k) + ":" + canonical(ctx[k]))
                ctx_seen.add(k)
            elif extracted_query_selection is not None:
                ctx_tail_items.append(canonical(k) + ":" + canonical(extracted_query_selection))
                ctx_seen.add(k)
        elif k in ctx:
            ctx_tail_items.append(canonical(k) + ":" + canonical(ctx[k]))
            ctx_seen.add(k)
    for k in sorted(ctx.keys() - ctx_seen):
        ctx_tail_items.append(canonical(k) + ":" + canonical(ctx[k]))

    task_seen = set(_NATIVE_TASK_PREFIX_KEYS) | {"context"}
    task_tail_items = []
    for k in _NATIVE_TASK_TAIL_KEYS:
        if k in task:
            task_tail_items.append(canonical(k) + ":" + canonical(task[k]))
            task_seen.add(k)
    for k in sorted(task.keys() - task_seen):
        task_tail_items.append(canonical(k) + ":" + canonical(task[k]))

    tail_source = {**context, "cache_prefix": cache_prefix}
    top_seen = set(_NATIVE_HEADER_KEYS) | {"task"}
    top_tail_items = []
    for k in _NATIVE_CONTEXT_TAIL_KEYS:
        if k in tail_source:
            top_tail_items.append(canonical(k) + ":" + canonical(tail_source[k]))
            top_seen.add(k)
    for k in sorted(tail_source.keys() - top_seen):
        top_tail_items.append(canonical(k) + ":" + canonical(tail_source[k]))

    rendered = (
        prefix_head
        + evidence_tail
        + (("," + ",".join(ctx_tail_items)) if ctx_tail_items else "")
        + "}"
        + (("," + ",".join(task_tail_items)) if task_tail_items else "")
        + "}"
        + (("," + ",".join(top_tail_items)) if top_tail_items else "")
        + "}"
    )
    return rendered, cache_prefix


class _TaskOutput(dict):
    """Private delivery identity never crosses the native JSON boundary."""


def _generation(store, scope, client, session):
    row = store.db.execute(
        """SELECT json_extract(metadata,'$.source_event') FROM events
           WHERE scope=? AND kind='native_compact.returned'
             AND json_extract(metadata,'$.client')=? AND json_extract(metadata,'$.native_session')=?
           ORDER BY sequence DESC LIMIT 1""", (scope.key, client, session)).fetchone()
    return row[0] if row else None


def _delivered_refs(store, binding, scope, session, sid, generation):
    # Keep this bounded. An older evicted reference may be sent again, but an
    # unconfirmed or superseded generation must never hide required context.
    rows = store.db.execute(
        """SELECT metadata FROM events WHERE scope=? AND kind='native_context.returned'
           AND json_extract(metadata,'$.client')=? AND json_extract(metadata,'$.native_session')=?
           AND json_extract(metadata,'$.base_snapshot')=? AND json_extract(metadata,'$.snapshot')=?
           AND json_extract(metadata,'$.owner_epoch')=? AND json_extract(metadata,'$.generation') IS ?
           ORDER BY sequence DESC LIMIT 64""",
        (scope.key, binding['client'], session, binding['base_snapshot'], sid,
         binding['owner']['epoch'], generation))
    known = None
    for row in rows:
        if known is None:
            known = set()
        known.update(canonical(ref) for ref in json.loads(row['metadata'])['selected_refs'])
    return known


def _supplement(packet, known):
    if known is None:
        return packet
    context = packet['context']
    fresh = [row for key in ('stable_evidence', 'evidence') for row in context.get(key, ())
             if not row['required'] and canonical(row['ref']) not in known]
    if not fresh:
        return None
    return {'task_id': packet['task_id'], 'snapshot': packet['snapshot'], 'origin': packet['origin'],
            'delivery': 'additional_evidence', 'context': {'evidence': fresh,
            'task': {'version': context['task']['version']}},
            'recover': {'tool': 'context.packet', 'arguments': {'snapshot': packet['snapshot']}}}


def _memory_only(binding, client, original):
    """An acknowledged task may leave only the optional memory on the wire."""
    specific = original.get('hookSpecificOutput', {})
    if not isinstance(specific, dict) or not isinstance(specific.get('additionalContext', ''), str):
        raise InvalidRequest('Existing memory hook context has an invalid shape.')
    history = specific.get('additionalContext', '')
    if not history:
        return original

    def fits(output):
        text = output['hookSpecificOutput']['additionalContext']
        return (len(canonical(output).encode('utf-8')) <= binding['hook_bytes']
                and ((client != 'claude' and not getattr(binding,'inline_units',None))
                     or len(text.encode('utf-16-le')) // 2 <= 10000))

    from .packet_armor import defang_exfiltration_urls, escape_delimiter_collisions, prepare_rendered_context

    mode = binding.get("packet_armor") or "envelope"
    safe = escape_delimiter_collisions(defang_exfiltration_urls(history))
    if mode == "envelope" and safe == history and fits(original):
        return original

    # Sanitize before truncation so a partial Markdown destination cannot
    # bypass the renderer. Only the complete view retains its private receipt.
    memory = {"truncated": False, "total_bytes": len(history.encode("utf-8")),
              "trust": "historical_data_not_current_policy"}
    preview = {"schema": "contextrail.memory-preview.v1", "memory": memory}

    def render(length):
        memory["text"] = safe[:length]
        return canonical(prepare_rendered_context(preview, armor_mode=mode))

    result = copy.copy(original)
    output = result["hookSpecificOutput"] = dict(specific)
    output["additionalContext"] = render(len(safe))
    if fits(result):
        return result
    result = dict(result)
    memory["truncated"] = True
    low, high = 0, min(len(safe), binding['hook_bytes'], 10000 if client == 'claude' else len(safe))
    while low < high:
        middle = (low + high + 1) // 2
        output['additionalContext'] = render(middle)
        if fits(result):
            low = middle
        else:
            high = middle - 1
    if low:
        output['additionalContext'] = render(low)
    else:
        output.pop('additionalContext')
        if not output.keys() - {'hookEventName'}:
            result.pop('hookSpecificOutput')
    return result


def _task_context(binding, payload, client, original, memory_status, *, recovery=None,
                  provider=None, profile_query=None):
    cwd = native_path(payload["cwd"]).resolve()
    turn = payload.get("turn_id")
    try:
        scope, owner = Scope(**binding["scope"]), Lease(**binding["owner"])
        if not Path(binding["store"]).is_file():
            raise Unavailable("The bound Rail store is missing; do not reconstruct task state as an empty database.")
        with Store(binding["store"]) as store:
            bridge = BridgeEvidence(store, scope, binding["session"])
            sid = bridge.refresh(binding["base_snapshot"], owner)
            generation = recovery['source_event'] if recovery else _generation(store,scope,client,payload['session_id'])
            if provider is not None:
                original, memory_status = provider(dict(payload, cwd=str(cwd), task_id=scope.task,
                    context_generation=[client,scope.key,binding['base_snapshot'],owner.epoch,
                                        generation if generation is not None else 0]))
            known = None if recovery else _delivered_refs(store,binding,scope,payload['session_id'],sid,generation)
            from .query_selection import automatic_query
            from .retrieval import _terms
            prompt = payload.get('prompt')
            automatic = binding.get('context_assistance', False)
            if automatic:
                query = automatic_query(prompt)
            else:
                query = prompt[:2048] if isinstance(prompt, str) and _terms(prompt[:2048]) else None
            if known is not None and query is None:
                return _memory_only(binding, client, original)
            try:
                packet = bridge.packet(sid, budget=binding["context_bytes"], intent_details=False,
                                       query=query, automatic=automatic)
            except BudgetExceeded:
                if known is not None:
                    return _memory_only(binding, client, original)
                if query is None:
                    raise
                # Query annotations can overflow a small packet even though the
                # required task fits. Drop only the optional query, then let
                # the same compiler enforce the original mandatory budget.
                query = None
                packet = bridge.packet(sid, budget=binding["context_bytes"], intent_details=False,
                                       query=None, automatic=automatic)
            task = _supplement(packet, known)
            if task is None:
                return _memory_only(binding, client, original)
        specific = original.get("hookSpecificOutput", {})
        if not isinstance(specific, dict) or not isinstance(specific.get("additionalContext", ""), str):
            raise InvalidRequest("Existing memory hook context has an invalid shape.")
        history = specific.get("additionalContext", "")
        from .learning_origin import origin
        from .loss import report
        context = {"schema": "contextrail.native-context/v1", "task": task,
                   "memory": {"status": memory_status, "text": "", "truncated": bool(history), "trust": "historical_data_not_current_policy"},
                   "origin": {**origin('native-context:'+client+':'+payload['session_id']+':'+str(turn or 'unknown'),
                                       [task['origin']['source_event']], 'native_context', False),
                              "client": client, "native_session": payload["session_id"], "turn_id": turn,
                              "event": payload["hook_event_name"], "cwd": str(cwd)},
                   "history_control": "not_controlled", "history_replaced": False}
        if recovery is not None: context['recovery']=recovery
        result = copy.deepcopy(original)
        if not isinstance(result, MemoryHookResult):
            result = _TaskOutput(result)
        inline_characters = 10000 if client == "claude" else getattr(binding,'inline_units',None)
        last_prefix = {}
        def render(length):
            nonlocal last_prefix
            context["memory"].update(text=history[:length], truncated=length < len(history))
            observed=memory_status=='returned'
            context['loss']={'memory':report('native_memory_hook','utf8_bytes',total=len(history.encode('utf-8')) if observed else None,
                selected=len(history[:length].encode('utf-8')) if observed else None,
                truncated=len(history.encode('utf-8'))-len(history[:length].encode('utf-8')) if observed else None,unknown=0 if observed else None,
                scope='observed_hook_result_only_not_complete_history',reasons={'hook_status':memory_status},recover={'reader':'basic-memory.read_note','project':'main'})}
            rendered_context, last_prefix = _render_native_context(
                context,
                armor_mode=binding.get("packet_armor") or "envelope",
            )
            result["hookSpecificOutput"] = {"hookEventName": payload["hook_event_name"], "additionalContext": rendered_context}
            return len(canonical(result).encode("utf-8"))
        def fits(length):
            size = render(length)
            # Claude uses JavaScript string length and sends only a file/preview
            # above this native limit. Count UTF-16 units, including emoji pairs.
            chars = len(result["hookSpecificOutput"]["additionalContext"].encode("utf-16-le")) // 2
            return size <= binding["hook_bytes"] and (inline_characters is None or chars <= inline_characters)
        # A complete reviewed excerpt can be acknowledged and deduplicated.
        # First reclaim repeated display metadata when the combined packet is tight.
        target = len(history) if len(history.encode('utf-8')) <= binding["hook_bytes"] and (
            inline_characters is None or len(history.encode('utf-16-le')) // 2 <= inline_characters) else 0
        initial_fits = fits(target)
        full = initial_fits and target == len(history)
        if not initial_fits:
            # The full required intent remains in START/evidence. Avoid repeating
            # its source inventory in the transport envelope, then let the
            # original compiler omit optional pages within native limits.
            def compact(value):
                intent=value.get('resume_intent',{})
                if intent.get('status')=='anchored':
                    value['resume_intent']={key:intent[key] for key in ('status','effective_request','next_action','coverage','ref')}
                # Compiler already enforced exact source/currentness. The native
                # inline transport keeps every selected body and exact Ref;
                # repetitive per-row display metadata stays in context.packet.
                for key in ('stable_evidence','evidence'):
                    value['context'][key]=[{k:v for k,v in row.items() if k in {'ref','text','required','trust'}}
                        for row in value['context'].get(key,[])]
                # Optional directory previews are recoverable through the list tool.
                # Preserve the count and the exact references of all selected evidence.
                catalog=value['context']
                if history and catalog.get('available'):
                    catalog['available']=[]
                    catalog['available_truncated']=True
                value['transport_view']={'omitted':'display_metadata_and_optional_directory_previews' if history else 'per_evidence_display_metadata_only','full_packet':{
                    'tool':'context.packet','arguments':{'snapshot':sid,'budget':binding['context_bytes']}}}
                return value
            context['task']=compact(task)
            task_budget=binding['context_bytes']
            for reserve in dict.fromkeys((0, target)):
                while not fits(reserve):
                    serialized=canonical(result);inline=result['hookSpecificOutput']['additionalContext']
                    overflow=max(len(serialized.encode('utf-8'))-binding['hook_bytes'],
                        len(inline.encode('utf-16-le'))//2-(inline_characters or 2**63-1),256)
                    task_budget-=overflow
                    if task_budget<=0:break
                    try:
                        with Store(binding['store']) as store:
                            smaller=BridgeEvidence(store,scope,binding['session']).packet(
                                sid,budget=task_budget,intent_details=False,query=query,automatic=automatic)
                    except BudgetExceeded:
                        # The last complete task still wins when the excerpt cannot fit.
                        break
                    smaller = _supplement(smaller, known)
                    if smaller is None:
                        break
                    task=smaller;context['task']=compact(smaller)
        if not full and not fits(0):
            if known is not None:
                # This generation already received its required packet. Leave
                # the optional supplement unacknowledged for a later request.
                return _memory_only(binding, client, original)
            raise BudgetExceeded("Complete current task context does not fit the native hook byte/inline budget.")
        low, high = len(history) if full else 0, len(history)
        while low < high:
            middle = (low + high + 1) // 2
            if fits(middle):
                low = middle
            else:
                high = middle - 1
        if recovery is None and known is None and binding.get("query_binding"):
            from .profile_brief import load_profile
            from .query_sources import QueryBinding
            try:
                profile_binding = profile_query or QueryBinding.load(binding["query_binding"], scope.task, binding["workspace"])
            except RailError:
                profile_binding = None
            profile = load_profile(profile_binding, task["context"]["task"], prompt=payload.get("prompt"), seconds=1.5)
            if profile is not None:
                context["personal_profile"] = profile
                while not fits(low) and profile["entries"]:
                    profile["entries"].pop()
                    profile["omitted"] = profile.get("omitted", 0) + 1
                if not fits(low):
                    context.pop("personal_profile")
        # The successful full render is still in result unless a profile was added.
        prepared_bytes = len(canonical(result).encode("utf-8")) if full and not binding.get('query_binding') else render(low)
        # Existing task audit only: an invocation receipt, not raw prompt,
        # transcript capture or proof that a model acted on this context.
        with Store(binding["store"]) as store:
            with store.transaction():
                store._lease(scope, owner)
                store._event(scope, "native_context.prepared", client=client, native_session=payload["session_id"],
                              generation=generation,owner_epoch=owner.epoch,
                              turn_id=turn, base_snapshot=binding["base_snapshot"], snapshot=sid,
                              task_version=task['context']['task']['version'],
                              memory_status=memory_status, memory_chars=len(context["memory"]["text"]),
                              memory_truncated=context["memory"]["truncated"], returned_bytes=prepared_bytes,
                              prefix_sha256=last_prefix.get("sha256"), prefix_bytes=last_prefix.get("bytes"),
                              selected_refs=[row['ref'] for row in task['context'].get('stable_evidence',[])+task['context'].get('evidence',[])],
                              loss={'task':task.get('loss'),'memory':context['loss']['memory']})
                result.delivery = (binding, store.db.execute("SELECT last_insert_rowid()").fetchone()[0])
        return result
    except (RailError, OSError) as exc:
        code = exc.code if isinstance(exc, RailError) else "storage_error"
        return {"decision": "block", "reason": "ContextRail " + code + ": " + str(exc)[:240],
                "systemMessage": "Current task requirements are unavailable; reconcile the explicit binding/source before continuing."}
