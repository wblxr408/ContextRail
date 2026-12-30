"""Current native-client adapter contracts; actual CLI acceptance is recorded separately."""

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
import uuid

from contextrail import Lease, Ref, Scope, Store, Target
from contextrail.bridge import BridgeEvidence
from contextrail.errors import AccessDenied


class NativeContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-native-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "中文 client's workspace"
        self.workspace.mkdir()
        (self.workspace / ".contextrail.toml").write_text('[project]\ntask="native-demo"\n', encoding="utf-8")
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.statement = "当前任务：自用 demo；保留要求与精确原文。"
        (self.bundle / "user.md").write_bytes((self.statement + "\r\n").encode())
        self.cold = ("冷页🙂\r\n" * 5000 + "NATIVE-COLD-9264\r\n").encode()
        (self.bundle / "large.log").write_bytes(self.cold)
        self.ledger = {"schema": 1, "task_id": "native-demo", "snapshot_id": "native-demo/rev-1", "requirements": [
            {"id": "R001", "revision": 1, "status": "active", "kind": "goal", "scope": "global", "always_load": True,
             "statement": self.statement, "source": {"path": "user.md", "quote": self.statement, "locator": "latest user"},
             "acceptance": "读回任务包和冷页", "progress": "pending", "evidence": []},
            {"id": "R002", "revision": 1, "status": "active", "kind": "deliverable", "scope": "implementation", "always_load": False,
             "statement": "提供大日志来源", "source": {"path": "user.md", "quote": self.statement, "locator": "user"},
             "acceptance": "保留末尾标记", "progress": "done", "evidence": ["large.log"]}]}
        (self.bundle / "requirements.json").write_text(json.dumps(self.ledger, ensure_ascii=False), encoding="utf-8")
        self.initial = self.cli("project-init", "--session", "owner", "--objective", "client adapter task")
        self.scope = Scope(**self.initial["scope"])
        with Store(self.initial["store"]) as store:
            self.exported = BridgeEvidence(store, self.scope, "owner").import_bundle(self.bundle, "implementation", Lease("owner", 0))
            manifest = json.loads(store.get(self.scope, Ref(**self.exported["manifest_ref"])).content)
            self.cold_ref = manifest["sources"]["large.log"]
        # A real subprocess command implementing the existing hook wire contract.
        # The live main-memory command is exercised in the separate client run.
        self.calls = self.root / "memory-calls.jsonl"
        self.memory_text = "有出处的历史资料🙂\r\n" * 3000
        self.memory_output = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": self.memory_text}}
        self.memory_script = self.root / "existing_hook.py"
        self.memory_script.write_text(
            "import json,sys\nfrom pathlib import Path\npayload=json.load(sys.stdin)\n"
            + "with Path(" + repr(str(self.calls)) + ").open('a',encoding='utf-8') as f: f.write(json.dumps(payload)+'\\n')\n"
            + "sys.stdout.buffer.write(json.dumps(" + repr(self.memory_output) + ",ensure_ascii=False).encode())\n", encoding="utf-8")
        self.memory_command = self.root / "memory-command.json"
        self.memory_command.write_text(json.dumps([sys.executable, str(self.memory_script)]), encoding="utf-8")

    def run_cli(self, command, *args, input=None):
        return subprocess.run([sys.executable, "-m", "contextrail", command, "--workspace", str(self.workspace),
                               *map(str, args)], input=input, capture_output=True, timeout=45)

    def cli(self, command, *args, input=None):
        result = self.run_cli(command, *args, input=input)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return json.loads(result.stdout)

    def prepare(self, *args):
        self.layout = self.cli("client-prepare", "--session", "owner", "--epoch", "0", "--snapshot", self.exported["snapshot"],
                               "--output", self.root / "client layout", "--memory-command", self.memory_command, *args)
        self.registry_path = Path(self.layout["registry"])
        self.registry = json.loads(self.registry_path.read_bytes())
        return self.layout

    def hook(self, client="codex", *, cwd=None, turn="turn-1", session=None):
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": session or client + "-native-session", "cwd": str(cwd or self.workspace),
                   "prompt": "读取任务包并找回日志末尾。", "transcript_path": "never-open-this-transcript"}
        if turn is not None:
            payload["turn_id"] = turn
        return self.cli("host-hook", "--client", client, "--registry", self.registry_path,
                        input=json.dumps(payload, ensure_ascii=False).encode())

    def test_client_profiles_expose_bound_packet_and_cold_page_over_real_stdio(self):
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            self.skipTest("Requires the optional MCP SDK extra.")
        (self.workspace / ".contextrail.toml").write_text(
            '[project]\ntask="native-demo"\n[context]\ncontext_bytes=7500\n', encoding="utf-8")
        layout = self.prepare("--context-bytes", "7400")
        def failed(response):
            # MCP v2 exposes the same wire flag with a snake_case attribute.
            return response.is_error if hasattr(response, "is_error") else response.isError

        async def exercise(client):
            profile = layout["clients"][client]
            if client == "codex":
                server = tomllib.loads(Path(profile["mcp_config"]).read_text(encoding="utf-8"))["mcp_servers"]["contextrail"]
            else:
                server = json.loads(Path(profile["mcp_config"]).read_bytes())["mcpServers"]["contextrail"]
            params = StdioServerParameters(command=server["command"], args=server["args"], cwd=str(self.workspace))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as connection:
                    await connection.initialize()
                    packet = await connection.call_tool("context.packet", {"snapshot": self.exported["snapshot"], "budget": 6000})
                    self.assertFalse(failed(packet))
                    data = json.loads(packet.content[0].text)
                    self.assertEqual(data["context"]["task"]["objective"], self.statement)
                    implicit = await connection.call_tool("context.packet", {"snapshot": self.exported["snapshot"]})
                    self.assertFalse(failed(implicit))
                    self.assertEqual(json.loads(implicit.content[0].text)["budget"], 7400)
                    tail = await connection.call_tool("context.get", {**self.cold_ref, "start": len(self.cold) - len(b"NATIVE-COLD-9264\r\n")})
                    self.assertFalse(failed(tail))
                    self.assertEqual(json.loads(tail.content[0].text)["content"], "NATIVE-COLD-9264\r\n")
                    denied = await connection.call_tool("context.packet", {"snapshot": self.exported["snapshot"], "task": "other"})
                    self.assertTrue(failed(denied))
        for client in ("codex", "claude"):
            asyncio.run(exercise(client))
        with Store(self.initial["store"]) as store:
            self.assertEqual(store.task(self.scope)["owner"], "owner")
            for binding in self.registry["bindings"]:
                with self.assertRaises(AccessDenied):
                    store.put(self.scope, Lease(binding["session"], 0), "not-permitted", b"write", expected_revision=0)

    def test_hook_invokes_memory_once_and_preserves_required_context_under_byte_limit(self):
        self.prepare()
        for binding in self.registry["bindings"]:
            binding["hook_bytes"] = 10000
            binding["context_bytes"] = 6000
        self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
        result = self.hook()
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()), 10000)
        body = json.loads(result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(body["task"]["context"]["task"]["objective"], self.statement)
        self.assertTrue(body["memory"]["truncated"])
        self.assertEqual(body["origin"]["turn_id"], "turn-1")
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_disabled_rail_preserves_the_original_memory_hook_output(self):
        self.prepare()
        self.cli("client-toggle", "--registry", self.registry_path, "--client", "codex", "--disabled")
        result = self.hook()
        self.assertEqual(result, self.memory_output)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_codex_relay_keeps_whole_packet_inline_and_never_confirms_a_cut_note(self):
        from contextrail.resident import dispatch
        self.prepare('--hook-bytes','24576')
        self.registry.pop('memory',None)
        for entry in self.registry['bindings']:
            entry.pop('memory',None)
        self.registry_path.write_text(json.dumps(self.registry),encoding='utf-8')
        route=dict(client='codex',workspace=str(self.workspace),registry=str(self.registry_path),
                   rail_only=False,mcp_inline_units=10000)
        data=dict(hook_event_name='UserPromptSubmit',session_id='relay-test',cwd=str(self.workspace),
                  prompt='读取任务包并找回日志末尾。')
        note='Q'*14500+'🙂'
        def fetch(event):
            return dict(output=dict(hookSpecificOutput=dict(hookEventName='UserPromptSubmit',
                       additionalContext=note)),receipt='whole-note')
        receipts=[]
        for initial in (True,False):
            output,confirm=dispatch(route,self.root,data,fetch)
            text=output['hookSpecificOutput']['additionalContext']
            self.assertLessEqual(len(text.encode('utf-16-le'))//2,10000)
            packet=json.loads(text)
            if initial:
                self.assertEqual(packet['task']['context']['task']['objective'],self.statement)
            else:
                self.assertNotIn('task',packet)
            self.assertTrue(packet['memory']['truncated'])
            if confirm:
                self.assertTrue(confirm(receipts.append))
            self.assertEqual(receipts,[])

    def test_claude_context_stays_inline_instead_of_native_file_preview(self):
        self.prepare()
        result = self.hook("claude")
        text = result["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 10000)
        body = json.loads(text)
        self.assertEqual(body["task"]["context"]["task"]["objective"], self.statement)
        self.assertEqual(body["origin"]["native_session"], "claude-native-session")
        self.assertTrue(body["memory"]["truncated"])

    def test_memory_only_followup_keeps_limits_without_repeating_the_task(self):
        from contextrail.models import canonical
        self.prepare('--hook-bytes', '10000', '--context-bytes', '6000')
        for client in ('codex', 'claude'):
            with self.subTest(client=client):
                initial = json.loads(self.hook(client)['hookSpecificOutput']['additionalContext'])
                self.assertEqual(initial['task']['task_id'], self.scope.task)
                followup = self.hook(client, turn='next')
                self.assertLessEqual(len(canonical(followup).encode('utf-8')), 10000)
                text = followup['hookSpecificOutput']['additionalContext']
                self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 10000)
                packet = json.loads(text)
                self.assertNotIn('task', packet)
                self.assertIs(packet['memory']['truncated'], True)
                preview = packet['memory']['text']
                self.assertTrue(preview)
                self.assertEqual(preview, self.memory_text[:len(preview)])
                self.assertEqual(packet['memory']['total_bytes'], len(self.memory_text.encode('utf-8')))
                with Store.open_readonly(self.initial['store']) as store:
                    returned = [r for r in store.events(self.scope)
                                if r['kind'] == 'native_context.returned' and r['metadata']['client'] == client]
                    self.assertEqual(len(returned), 1)

    def test_claude_fits_cited_original_before_repeating_task_display_metadata(self):
        self.prepare()
        source = "复核时保留原始依据。 " * 22 + "(main/reviewed-source)"
        def memory(text):
            output = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}
            self.memory_script.write_text("print(" + repr(json.dumps(output)) + ")", encoding="utf-8")
        memory("")
        # Measuring a flushed first packet consumes that session's delivery.
        # Keep the calibration identity the same length as the actual session.
        required = self.hook("claude", session="claude-sample-session")
        from contextrail.models import canonical
        wire_budget = len(canonical(required).encode("utf-8")) + 140
        for binding in self.registry["bindings"]:
            binding["hook_bytes"] = wire_budget
        self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
        memory(source)
        result = self.hook("claude")
        packet = json.loads(result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(packet["memory"]["text"], source)
        self.assertFalse(packet["memory"]["truncated"])
        self.assertEqual(packet["task"]["context"]["task"]["objective"], self.statement)
        self.assertLessEqual(len(canonical(result).encode("utf-8")), wire_budget)
        self.assertEqual(self.hook("claude", turn="next")["hookSpecificOutput"]["additionalContext"], source)

    def test_task_specific_memory_override_is_removed_when_rail_is_disabled(self):
        self.prepare()
        special = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "explicit task-only retrieval mode"}}
        self.registry["bindings"][0]["memory"] = {"command": [sys.executable, "-c", "print(" + repr(json.dumps(special)) + ")"], "timeout_seconds": 1}
        self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
        enabled = json.loads(self.hook()["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(enabled["memory"]["text"], "explicit task-only retrieval mode")
        self.cli("client-toggle", "--registry", self.registry_path, "--client", "codex", "--disabled")
        self.assertEqual(self.hook(), self.memory_output)

    def test_runtime_refresh_reuses_same_base_version_and_stale_lease_cannot_write(self):
        self.prepare()
        with Store(self.initial["store"]) as store:
            store.put(self.scope, Lease("owner", 0), "new-tool-output", b"new evidence", expected_revision=0)
            before = store.task(self.scope)
        first = json.loads(self.hook()["hookSpecificOutput"]["additionalContext"])
        second = json.loads(self.hook("claude", turn=None)["hookSpecificOutput"]["additionalContext"])
        self.assertNotEqual(first["task"]["snapshot"], self.exported["snapshot"])
        self.assertEqual(first["task"]["snapshot"], second["task"]["snapshot"])
        self.assertIsNone(second["origin"]["turn_id"])
        with Store(self.initial["store"]) as store:
            self.assertEqual(store.task(self.scope), before)
        self.registry["bindings"][0]["owner"]["epoch"] = 99
        self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
        blocked = self.hook()
        self.assertEqual(blocked["decision"], "block")

    def test_native_delivery_peak_tracks_the_bundle_not_the_64_mib_ceiling(self):
        from contextrail.native_clients import host_hook
        import tracemalloc
        self.prepare()
        tracemalloc.start()
        try:
            result = host_hook(self.registry_path,'codex',dict(hook_event_name='UserPromptSubmit',
                session_id='tiny',cwd=str(self.workspace),prompt='current task'),native_memory=True)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        task = json.loads(result['hookSpecificOutput']['additionalContext'])['task']
        self.assertEqual(task['task_id'],self.scope.task)
        self.assertLess(peak,8*1024**2)

    def test_hook_source_change_blocks_task_instead_of_promoting_history(self):
        self.prepare()
        (self.bundle / "user.md").write_text("source changed", encoding="utf-8")
        result = self.hook()
        self.assertEqual(result["decision"], "block")
        self.assertNotIn("additionalContext", result.get("hookSpecificOutput", {}))

    def test_optional_memory_failure_or_timeout_keeps_the_complete_current_task(self):
        self.prepare()
        for command, timeout, expected in [
            ([sys.executable, "-c", "import sys; sys.exit(9)"], 1, "failed"),
            ([sys.executable, "-c", "import time; time.sleep(2)"], .02, "timed_out"),
        ]:
            self.registry["memory"] = {"command": command, "timeout_seconds": timeout}
            self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
            session = "codex-" + expected
            result = self.hook(session=session)
            body = json.loads(result["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(body["task"]["context"]["task"]["objective"], self.statement)
            self.assertEqual(body["memory"]["status"], expected)
            self.assertTrue(result["systemMessage"])
            self.assertEqual(set(self.hook(session=session, turn="next")), {"systemMessage"})

    def test_pending_handoff_blocks_refresh_and_preserves_ownership(self):
        self.prepare()
        with Store(self.initial["store"]) as store:
            store.prepare(self.scope, Lease("owner", 0), self.exported["snapshot"], Target("next", "host", "unknown"))
            before = store.task(self.scope)
        blocked = self.hook()
        self.assertEqual(blocked["decision"], "block")
        with Store(self.initial["store"]) as store:
            self.assertEqual(store.task(self.scope), before)

    def test_ambiguous_or_invalid_bindings_return_structured_rejections_before_memory(self):
        self.prepare()
        self.calls.write_text("", encoding="utf-8")
        original = json.loads(self.registry_path.read_bytes())
        self.registry["bindings"].append(dict(self.registry["bindings"][0]))
        self.registry_path.write_text(json.dumps(self.registry), encoding="utf-8")
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "native", "cwd": str(self.workspace), "prompt": "read"}).encode()
        result = self.run_cli("host-hook", "--client", "codex", "--registry", self.registry_path, input=payload)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "invalid_request")
        self.assertEqual(self.calls.read_text(encoding="utf-8"), "")
        original["bindings"][0]["scope"] = "invalid scope object"
        self.registry_path.write_text(json.dumps(original), encoding="utf-8")
        result = self.run_cli("host-hook", "--client", "codex", "--registry", self.registry_path, input=payload)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "invalid_request")
        self.assertEqual(self.calls.read_text(encoding="utf-8"), "")

    def test_existing_main_hook_can_use_explicit_text_mode_without_a_private_memory_service(self):
        from tests.test_bridge_hook_composition import BridgeHookComposition
        bridge = BridgeHookComposition()
        self.addCleanup(bridge.doCleanups)
        bridge.setUp()
        payload = {**bridge.payload, "session_id": "rail-main-" + uuid.uuid4().hex}
        result = self.cli("existing-memory-hook", "--home", bridge.home, "--mode", "text",
                          input=json.dumps(payload, ensure_ascii=False).encode())
        self.assertEqual(result["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("exactly one business effect", result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.cli("existing-memory-hook", "--home", bridge.home, "--mode", "text",
                                 input=json.dumps(payload).encode()), {})

    def test_project_install_preserves_existing_servers_hooks_and_repeat_has_no_duplicates(self):
        self.prepare()
        codex = self.workspace / ".codex"
        claude = self.workspace / ".claude"
        codex.mkdir()
        claude.mkdir()
        original_toml = '# user comment\n[mcp_servers.user_owned]\ncommand="some-existing-command"\n'
        (codex / "config.toml").write_text(original_toml, encoding="utf-8")
        existing = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "existing-user-hook"}]}]}}
        (codex / "hooks.json").write_text(json.dumps(existing), encoding="utf-8")
        (self.workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {"user_owned": {"command": "old"}}}), encoding="utf-8")
        (claude / "settings.local.json").write_text(json.dumps({**existing, "env": {"USER_VALUE": "preserve-this"}}), encoding="utf-8")
        install = (
            "client-apply", "--layout", Path(self.layout["entry"]).parent,
            "--target-scope", "repo", "--allow-repo-local",
            "--trust-attestation-actor", "human:test-fixture",
            "--trust-attestation-reason", "Isolated project with test servers and hooks",
            "--codex-version", "0.23.1", "--claude-version", "1.0.111",
        )
        first = self.cli(*install)
        self.assertCountEqual([Path(p) for p in first["applied"]], [
            codex / "config.toml", codex / "hooks.json", self.workspace / ".mcp.json",
            claude / "settings.local.json", self.workspace / ".context-rail/client-install.json"])
        self.assertEqual(set(json.loads(Path(first["receipt"]).read_bytes())["clients"]), {"codex", "claude"})
        second = self.cli(*install)
        self.assertEqual(second["applied"], [])
        self.assertTrue((codex / "config.toml").read_text(encoding="utf-8").startswith(original_toml))
        self.assertEqual(tomllib.loads((codex / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]["user_owned"]["command"], "some-existing-command")
        for path in (codex / "hooks.json", claude / "settings.local.json"):
            values = json.loads(path.read_bytes())
            commands = [hook["command"] for group in values["hooks"]["UserPromptSubmit"] for hook in group["hooks"]]
            self.assertEqual(commands[0], "existing-user-hook")
            self.assertEqual(len(commands), 2)
        self.assertEqual(json.loads((claude / "settings.local.json").read_bytes())["env"]["USER_VALUE"], "preserve-this")


if __name__ == "__main__":
    unittest.main()
