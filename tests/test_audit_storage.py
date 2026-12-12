"""History, withdrawal and recovery contracts across consumers of one task."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from contextrail import Scope, Store, Target
from contextrail import evidence_graph, inquiry_index, error_history
from contextrail.errors import Conflict, IntegrityError, Unavailable
from contextrail.host import ContextTools
from contextrail.maintenance import recover_evidence_index
from contextrail.models import Ref, canonical
from contextrail.tool_results import OutputRecorder
from contextrail.workscene import WorkScene


class HistoryContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.scope = Scope("local", "history", "checkout", "build")
        self.cfg = SimpleNamespace(scope=self.scope, store=self.root / "rail.sqlite")
        self.store = Store(self.cfg.store, clock=lambda: 1000)
        self.addCleanup(self.store.close)
        self.lease = self.store.create_task(self.scope, Target("owner", "host", "local"),
                                            "Compile", allowed_providers=("host",))
        self.host = ContextTools(self.store, self.scope, "owner")
        self.scene = WorkScene(self.store, self.scope, self.lease, self.root)

    def capture(self, call, **changes):
        values = dict(call_id=call, tool="shell", argv=["python", "build.py"],
                      cwd=str(self.root), started_at=10, finished_at=11, exit_code=1,
                      stdout="Job 37", stderr="SyntaxError: build 37")
        OutputRecorder(self.store, self.scope, self.lease, self.root).capture({**values, **changes})

    def assert_stream_views(self, withdrawn, live):
        page = self.host.call("context.timeline", {})
        item = page["entries"][0]
        self.assertEqual(item["preview"], live)
        self.assertFalse(page["coverage"]["complete"])
        error = self.host.call("context.error_history", {})["entries"][0]
        scene = self.host.call("context.workscene", {"category": "error"})["entries"][0]["payload"]
        for result in [item, error, scene]:
            self.assertEqual(result["availability"]["status"], "partial")
            self.assertEqual(result["availability"]["missing_streams"], [withdrawn])
        for result in [error, scene]:
            self.assertEqual(json.loads(result["preview"])["output"],
                             {"stdout" if withdrawn == "stderr" else "stderr": live})

    def test_withdrawn_stderr_disappears_without_losing_stdout(self):
        self.capture("broken")
        self.store.invalidate(self.scope, self.lease, Ref("tool-result/broken/stderr", 1))
        self.assert_stream_views("stderr", "Job 37")
        self.assertEqual(self.store.purge(self.scope), 1)
        self.assert_stream_views("stderr", "Job 37")
        cached = self.store.db.execute("SELECT payload FROM repair_cases WHERE scope=?", (self.scope.key,)).fetchone()
        self.assertEqual(json.loads(json.loads(cached[0])["preview"])["output"], {"stdout":"Job 37"})

    def test_expired_stdout_and_nested_verification(self):
        self.capture("broken")
        case = self.host.call("context.error_history", {})["entries"][0]
        error_history.ErrorHistory(self.store, self.scope, self.lease, self.root).attempt(
            case["id"], "patch", "Try patch", "edit", "check", Ref(**case["ref"]))
        self.capture("check", exit_code=0)
        self.store.db.execute("UPDATE artifacts SET expires=1010 WHERE scope=? AND name IN (?,?)",
                              (self.scope.key, "tool-result/broken/stdout", "tool-result/check/stdout"))
        self.store.clock = lambda: 1011
        self.assert_stream_views("stdout", "SyntaxError: build 37")
        check = self.host.call("context.error_history", {})["entries"][0]["attempts"][0]["verification"]
        scene = self.host.call("context.workscene", {"category":"repair_verification"})["entries"][0]["payload"]
        for result in (check, scene["verification"]):
            self.assertEqual(json.loads(result["preview"])["output"], {"stderr":"SyntaxError: build 37"})

    def test_recover_extensions_and_rebuild_without_dropping_graph_rules(self):
        ref = self.store.put(self.scope, self.lease, "release", b"Blue", expected_revision=0)
        evidence_graph.publish(self.store, self.scope, self.lease, page="choice", title="Release",
                               parts=[dict(role="statement", source=ref)], expected_version=0)
        model = lambda stage, fields: {"summary": "channel"}
        inquiry_index.build(self.host, model, 2)
        output = self.root / "review"
        try:
            recover_evidence_index(self.cfg, output)
        except IntegrityError as exc:
            self.fail(f"An owner-created graph and inquiry index must recover together: {exc}")
        with Store(output / "rail.sqlite3") as copy:
            host = ContextTools(copy, self.scope, "owner")
            self.assertEqual(copy.get(self.scope, ref).content, b"Blue")
            self.assertEqual(inquiry_index.build(host, model, 1)["processed"], 1)
            self.assertEqual(inquiry_index.lookup(host, "channel", None, None, model)[0]["preview"], "Blue")
            copy.put(self.scope, self.lease, "release", b"Green", expected_revision=1)
            with self.assertRaises(Unavailable):
                evidence_graph.read_page(copy, self.scope, "owner", page="choice", version=1)
            impact = evidence_graph.backlinks(copy, self.scope, "owner", target={"source": ref})
            self.assertEqual(impact["entries"][0]["cause"], "source_revised")
        self.store.db.execute("CREATE TRIGGER extra AFTER INSERT ON heads BEGIN SELECT 1; END")
        with self.assertRaises(IntegrityError):
            recover_evidence_index(self.cfg, self.root / "untrusted")

    def native(self, call, output, *, legacy=False):
        frozen = []
        events = (("tool.call", {"tool":"Bash","arguments":{"command":"python build.py"}}),
                  ("tool.result", {"output":output,"error_state":"unknown"}))
        for kind, data in events:
            event = dict(schema="contextrail.native-event.v1", id=call+kind, client="codex",
                         workspace=str(self.root), native_session="s", role="tool",
                         event_type=kind, call_id=call, data=data)
            ref = self.store.put(self.scope, self.lease, "native-events/"+event["id"]+"/body",
                                 canonical(event).encode(), expected_revision=0)
            frozen.append((event, ref))
            if legacy and kind=="tool.result":
                # Old scene readers could not classify a list, although the timeline did.
                with patch("contextrail.timeline_index.native_outcome", return_value=("unknown", [], "", False)):
                    self.scene.native(event, ref)
            else:
                self.scene.native(event, ref)
        return frozen

    def test_reimport_old_unknown_promotes_only_the_same_frozen_failure_once(self):
        blocks = [{"type":"input_text", "text":json.dumps({
            "exit_code":1, "output":"Tests failed", "chunk_id":"case", "wall_time_seconds":1,
        })}]
        frozen = self.native("prior", blocks, legacy=True)
        self.assertEqual(self.host.call("context.error_history", {})["total"], 0)
        try:
            for event, ref in frozen:
                self.scene.native(event, ref)
        except Conflict as exc:
            self.fail(f"Replaying the original evidence should upgrade the old unknown: {exc}")
        self.assertEqual(self.host.call("context.error_history", {})["total"], 1)
        statuses = [r["status"] for r in self.scene.read(category="command")["entries"]]
        self.assertEqual(statuses, ["requested", "failed"])
        version = self.store.task(self.scope)["version"]
        for event, ref in frozen:
            self.scene.native(event, ref)
        self.assertEqual(self.host.call("context.error_history", {})["total"], 1)
        self.assertEqual(self.store.task(self.scope)["version"], version)

    def test_multi_block_failure_partial_and_no_match(self):
        def block(**result):
            return {"type":"input_text","text":json.dumps({"chunk_id":"a","wall_time_seconds":1,**result})}
        ok = block(exit_code=0, output="Done")
        self.native("actual", [ok, block(exit_code=1, output="Tests failed: assertion expected true")])
        self.native("pending", [ok, block(session_id=123, output="waiting")])
        self.capture("empty", argv=["rg","item"], stdout="", stderr="")
        page = self.host.call("context.timeline", {"budget": 30000})
        results = {r["call_id"]:r for r in page["entries"] if r["event_type"]=="tool.result"}
        commands = self.scene.read(category="command", budget=30000)["entries"]
        statuses = {r["payload"]["call_id"]:r["status"] for r in commands if r["status"]!="requested"}
        self.assertEqual(statuses, {"actual":"failed","pending":"unknown","empty":"no_match"})
        self.assertEqual({k:v["status"] for k,v in results.items()}, statuses)
        errors = self.host.call("context.error_history", {})
        self.assertEqual([(v["call_id"],v["error_category"]) for v in errors["entries"]],
                         [("actual","test_failed")])

    def test_native_single_exit_and_partial_are_classified_consistently(self):
        self.native("direct", {"exit_code":1, "stdout":"SyntaxError: missing bracket"})
        self.native("pending", {"exit_code":0, "partial":True, "stdout":"Working"})
        results = self.host.call("context.timeline", {"budget":30000})["entries"]
        commands = self.scene.read(category="command", budget=30000)["entries"]
        expected = {"direct":"failed", "pending":"unknown"}
        self.assertEqual({v["call_id"]:v["status"] for v in results if v["event_type"]=="tool.result"}, expected)
        self.assertEqual({v["payload"]["call_id"]:v["status"] for v in commands if v["status"]!="requested"}, expected)

    def test_unfiltered_page_only_materializes_page(self):
        ref = self.store.put(self.scope, self.lease, "request", b"Build", expected_revision=0)
        for i in range(40):
            self.scene.declare(f"topic{i:02}", "blocked", "build", ref)
        factory = self.store.db.row_factory
        reads = []
        def measured(cursor, row):
            reads.append(1)
            return factory(cursor, row)
        self.store.db.row_factory = measured
        page = self.scene.read(offset=38, limit=5)
        self.store.db.row_factory = factory
        self.assertEqual((page["total"], page["next_offset"]), (80,43))
        self.assertEqual([item["topic"] for item in page["topics"]], ["topic00","topic01","topic02"])
        self.assertLess(len(reads), 20)

    def test_error_history_batched_with_separate_attempt_windows(self):
        ref = self.store.put(self.scope, self.lease, "request", b"Build", expected_revision=0)
        errors = error_history.ErrorHistory(self.store, self.scope, self.lease, self.root)
        with self.store.transaction():
            for i in range(20):
                errors.observe("s",str(i),"Bash",{"command":"build"},{"output":{"exit_code":1}},(ref,))
            cases = error_history.read(self.store,self.scope,budget=500000)["entries"]
            for case in cases:
                for j in range(3):
                    attempt = f"{case['call_id']}-{j}"
                    errors.attempt(case["id"],attempt,"Change","edit"+attempt,"verify"+attempt,ref)
        calls = []
        self.store.db.set_trace_callback(calls.append)
        page = error_history.read(self.store,self.scope,budget=500000)
        self.store.db.set_trace_callback(None)
        self.assertEqual(len(page["entries"]),20)
        self.assertEqual({len(row["attempts"]) for row in page["entries"]},{3})
        self.assertLess(len(calls), 20)
        later = error_history.read(self.store,self.scope,budget=500000,attempt_offset=1,attempt_limit=1)
        for row in later["entries"]:
            self.assertEqual(row["next_attempt_offset"],2)
            self.assertEqual(row["attempts"][0]["id"],row["call_id"]+"-1")
            self.assertEqual(len(row["related_results"]),8)
