"""Delivery, client settings and original-source costs at their consumer boundaries."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import threading
import unittest
from unittest.mock import patch

from contextrail import Lease, Ref, Selection, Store
from contextrail.errors import Conflict, Unavailable
from contextrail.native_assistance import acknowledge_return
from contextrail.native_clients import host_hook, read_registry, toggle_client
from contextrail.source_events import workspace_key
from contextrail.ui_server import Backend, Server
from tests import test_claude_mem_compact as fixtures


class AuditClients(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.f = fixtures.CompactAssistance()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def default_layout(self):
        f = self.f
        layout = f.cli("client-prepare", "--session", "owner", "--epoch", 0, "--snapshot",
                       f.exported["snapshot"], "--output", f.root / "ordinary")
        f.registry = Path(layout["registry"])

    def test_balanced_clients_request_the_reduced_catalog(self):
        from contextrail.native_clients import prepare_clients
        from contextrail.errors import InvalidRequest
        from contextrail.project import load_project
        f = self.f
        with Store(f.database) as store:
            try:
                layout = prepare_clients(store, load_project(f.workspace), Lease("owner", 0),
                                         f.exported["snapshot"], f.root / "balanced", tool_profile="balanced")
            except InvalidRequest as exc:
                self.fail(str(exc))
        import tomllib
        for name, config in layout["clients"].items():
            raw = Path(config["mcp_config"]).read_bytes()
            servers = tomllib.loads(raw.decode())["mcp_servers"] if name == "codex" else json.loads(raw)["mcpServers"]
            args = servers["contextrail"]["args"]
            self.assertEqual(args[args.index("--tool-profile") + 1], "balanced")

    def test_default_delivery_uses_flushed_ack_for_both_clients(self):
        self.default_layout()
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                first, second = [self.f.event(client, "UserPromptSubmit", prompt="resume", turn_id=t)
                                 for t in ("first", "second")]
                context = json.loads(first["hookSpecificOutput"]["additionalContext"])
                self.assertEqual(context["task"]["snapshot"], self.f.exported["snapshot"])
                self.assertEqual(len(second.get("hookSpecificOutput", {}).get("additionalContext", "")), 0)
                with Store.open_readonly(self.f.database) as store:
                    receipts = [e for e in store.events(self.f.scope) if e["kind"] == "native_context.returned"
                                and e["metadata"]["client"] == client]
                self.assertEqual(len(receipts), 1)

    def test_unacknowledged_submit_retries_and_cannot_ack_another_session(self):
        self.default_layout()
        f = self.f
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "codex-native",
                   "cwd": str(f.workspace), "prompt": "resume"}
        unsent = host_hook(f.registry, "codex", payload)
        acknowledge_return(f.registry, "codex", dict(payload, session_id="other"), unsent)
        retry = f.event("codex", "UserPromptSubmit", prompt="resume")
        self.assertEqual(json.loads(retry["hookSpecificOutput"]["additionalContext"])["task"]["task_id"], f.scope.task)
        acknowledge_return(f.registry, "codex", payload, unsent)
        with Store.open_readonly(f.database) as store:
            returned = [e["metadata"]["native_session"] for e in store.events(f.scope)
                        if e["kind"] == "native_context.returned"]
        self.assertEqual(returned, ["codex-native"])

    def test_same_snapshot_changed_prompt_only_sends_new_relevant_ranges(self):
        f = self.f
        with Store(f.database) as store:
            original = store.load_snapshot(f.scope, f.exported["snapshot"])
            source = store.put(f.scope, Lease("owner", 0), "answers.md",
                               b"# shipment\nDelivery window 2 days.\n# other\n" + b"x" * 18000 +
                               b"\n# refunds\nRefunds within 10 days.\n", expected_revision=0)
            selections = [Selection(Ref(**e["ref"]), required=e["required"], priority=e["priority"],
                                    current=e["current"], cache_stable=e.get("cache_stable", False))
                          for e in original["evidence"]]
            f.exported["snapshot"] = store.snapshot(f.scope, Lease("owner", 0), (*selections, Selection(source)))
        f.prepare()
        def submit(prompt):
            output = f.event("codex", "UserPromptSubmit", prompt=prompt)
            return json.loads(output.get("hookSpecificOutput", {}).get("additionalContext", "{}"))
        first = submit("shipment")
        second = submit("refunds")
        self.assertEqual(second.get("task", {}).get("snapshot"), first["task"]["snapshot"])
        rows = second["task"]["context"]["evidence"]
        self.assertEqual([r["ref"]["name"] for r in rows], ["answers.md"])
        with Store.open_readonly(f.database) as store:
            self.assertEqual(store.get(f.scope, Ref(**rows[0]["ref"])).content, rows[0]["text"].encode())
        self.assertEqual(submit("shipment"), {})

    def test_task_only_settings_and_reviews_do_not_read_an_unbound_vault(self):
        self.default_layout()
        try:
            backend = Backend(self.f.registry, self.f.bundle)
        except KeyError as exc:
            self.fail(f"legal client configuration rejected: {exc}")
        config = backend.config()
        self.assertFalse(config["memory"]["available"])
        self.assertEqual(backend.snapshot()["scope"]["task"], self.f.scope.task)
        self.assertEqual(backend.observations()["items"], [])
        self.assertEqual(backend.sessions(0, 10)["sessions"], [])
        with self.assertRaises(Unavailable):
            backend.note(1)
        saved = backend.save_config({"client": "codex", "enabled": False,
                                     "expectedRevision": config["revision"]})
        self.assertFalse(saved["clients"][0]["enabled"])
        with self.assertRaises(Conflict):
            backend.save_config({"client": "claude", "enabled": False,
                                 "expectedRevision": config["revision"]})

    def test_oversize_supplement_does_not_block_or_acknowledge_undelivered_evidence(self):
        from contextrail.native_clients import prepare_clients
        from contextrail.project import load_project
        f = self.f
        with Store(f.database) as store:
            original = store.load_snapshot(f.scope, f.exported["snapshot"])
            extra = store.put(f.scope, Lease("owner", 0), "manual.md",
                              b"# oversize\n" + b"x" * 16000, expected_revision=0)
            selected = [Selection(Ref(**row["ref"]), required=row["required"], priority=row["priority"])
                        for row in original["evidence"]]
            snapshot = store.snapshot(f.scope, Lease("owner", 0), (*selected, Selection(extra)))
            layout = prepare_clients(store, load_project(f.workspace), Lease("owner", 0),
                                     snapshot, f.root / "small", context_bytes=32000, hook_bytes=11000)
            f.registry = Path(layout["registry"])

        def submit(prompt):
            return f.event("codex", "UserPromptSubmit", prompt=prompt)

        first = submit("introduction")
        self.assertEqual(json.loads(first["hookSpecificOutput"]["additionalContext"])["task"]["snapshot"], snapshot)
        self.assertEqual(submit("oversize"), {})
        registry = read_registry(f.registry)
        for binding in registry["bindings"]:
            binding["hook_bytes"] = 32768 if binding["client"] == "codex" else 512
        f.registry.write_text(json.dumps(registry), encoding="utf-8")
        retry = json.loads(submit("oversize")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual([row["ref"]["name"] for row in retry["task"]["context"]["evidence"]], ["manual.md"])
        self.assertEqual(submit("oversize"), {})
        self.assertEqual(f.event("claude", "UserPromptSubmit", prompt="introduction")["decision"], "block")

    def test_cli_cannot_overwrite_an_in_flight_ui_toggle(self):
        from contextrail import native_clients
        self.f.prepare()
        backend = Backend(self.f.registry, self.f.bundle)
        revision = backend.config()["revision"]
        writing, resume = threading.Event(), threading.Event()
        save = native_clients._write_json
        def delayed(path, value):
            if not writing.is_set():
                writing.set()
                resume.wait(10)
            save(path, value)
        from concurrent.futures import ThreadPoolExecutor
        with patch.object(native_clients, "_write_json", delayed), ThreadPoolExecutor(1) as pool:
            first = pool.submit(backend.save_config, {"client": "codex", "enabled": False,
                                                     "expectedRevision": revision})
            self.assertTrue(writing.wait(10))
            try:
                toggle_client(self.f.registry, "claude", False)
                rejected = False
            except Conflict:
                rejected = True
            finally:
                resume.set()
            first.result(timeout=10)
        if rejected:
            toggle_client(self.f.registry, "claude", False)
        self.assertEqual([b["enabled"] for b in read_registry(self.f.registry)["bindings"]], [False, False])

    def open_ui(self, backend):
        server = Server(backend, 0)
        def close():
            server.stopping = True
            server.shutdown()
            server.server_close()
        self.addCleanup(close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_port

    def test_research_and_adaptive_task_share_the_published_server(self):
        f = self.f
        f.prepare()
        query = json.loads(f.query.read_bytes())
        f.query.write_text(json.dumps(dict(query, memory_mode="adaptive")), encoding="utf-8")
        backend = Backend(f.registry, f.bundle)
        class LocalResearch:
            def list_tasks(self):
                return [{"id": "local-research", "status": "paused"}]
            def close(self):
                pass
        backend.research = LocalResearch()
        port = self.open_ui(backend)
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as c:
            c.request("GET", "/api/rail/status")
            self.assertEqual(json.loads(c.getresponse().read())["effective_config"]["memory_mode"], "adaptive")
            c.request("GET", "/api/research/tasks")
            self.assertEqual(json.loads(c.getresponse().read()), backend.research.list_tasks())

    def test_older_live_ui_keeps_its_session_but_new_consumer_uses_updated_binding(self):
        from subprocess import Popen, PIPE
        import sys
        from urllib.parse import urlsplit
        f = self.f
        f.prepare()
        old = Backend(f.registry, f.bundle)
        previous = old.config()
        previous["runtime"] = "earlier-release"
        old.config = lambda: previous
        old_port = self.open_ui(old)
        runtime = f.workspace / ".context-rail" / "ui-runtime.json"
        runtime.parent.mkdir(exist_ok=True)
        runtime.write_text(json.dumps({"port": old_port}), encoding="utf-8")
        query = json.loads(f.query.read_bytes())
        f.query.write_text(json.dumps(dict(query, memory_mode="adaptive")), encoding="utf-8")
        launcher = Path(__file__).resolve().parents[1] / "scripts" / "run_ui.py"
        args = [sys.executable, "-B", str(launcher), "--registry", str(f.registry),
                "--memory-root", str(f.bundle), "--port", str(old_port), "--page", "/rail"]
        def open_session():
            proc = Popen(args, stdout=PIPE, stderr=PIPE, cwd=f.root)
            def close():
                if proc.poll() is None:
                    proc.terminate()
                proc.communicate(timeout=10)
            self.addCleanup(close)
            url = proc.stdout.readline().decode().strip()
            return urlsplit(url).port
        def mode(port):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as c:
                c.request("GET", "/api/rail/status")
                return json.loads(c.getresponse().read())["effective_config"]["memory_mode"]
        current = open_session()
        self.assertEqual((mode(old_port), mode(current)), ("text", "adaptive"))
        self.assertEqual(open_session(), current)

    def test_idle_stream_discards_no_bodies_and_reports_unreadable_sources(self):
        f = self.f
        f.prepare()
        backend = Backend(f.registry, f.bundle)
        with closing(sqlite3.connect(f.home / "state.sqlite")) as db:
            db.execute("CREATE TABLE source_events(id TEXT PRIMARY KEY,content TEXT)")
            db.execute("INSERT INTO source_events VALUES(?,?)", ("evt", json.dumps({"final": {"text": "result"}})))
            db.execute("INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) "
                       "VALUES(?,?,?,?,?,?,?)", ("evt", workspace_key(f.workspace), "codex", "codex-native",
                       "assistant", "assistant.final", json.dumps({"event_type": "assistant.final"})))
            db.commit()
        port = self.open_ui(backend)
        def receive():
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as c:
                c.request("GET", "/stream")
                with c.getresponse() as response:
                    return json.loads(response.readline().decode().removeprefix("data: "))
        reads = []
        connect = sqlite3.connect
        def observed(*args, **kwargs):
            db = connect(*args, **kwargs)
            def authorize(op, table, column, *other):
                if op == sqlite3.SQLITE_READ and (table, column) == ("source_events", "content"):
                    reads.append("body")
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        with patch.object(sqlite3, "connect", observed), patch.object(backend, "note", wraps=backend.note) as notes:
            receive()
            self.assertEqual((notes.call_count, len(reads)), (0, 0))
        self.assertEqual(backend.observations(platform="codex")["items"][0]["narrative"], "result")
        with closing(sqlite3.connect(f.home / "state.sqlite")) as db:
            db.execute("DROP TABLE normalized_events")
        self.assertIn("native events", {e["source"] for e in receive()["source_errors"]})
