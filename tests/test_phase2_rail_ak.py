"""Release regressions at the workscene, capture, calibration and activation boundaries."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contextrail import ContextTools, Ref, Scope, Store, Target
from contextrail.accounting import SCHEMA_V10
from contextrail.bridge import BridgeEvidence
from contextrail.directory_sync import SCHEMA_V8
from contextrail.evaluation.self_use import calibrate
from contextrail.sanitization import CaptureError, sanitize_capture
from contextrail.store import (
    APPLICATION_ID, CORE_SCHEMA_VERSION, SCHEMA_V1, SCHEMA_V3, SCHEMA_V4,
    SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V11,
)
from contextrail.timeline import SCHEMA_V9
from contextrail.tool_results import OutputRecorder
from examples import native_client_acceptance
from tests import test_capture_redaction, test_runtime_release, test_workscene_stage


def open_upgraded_store(path):
    """Build the actual pre-taint schema before the first production Store open."""
    with closing(sqlite3.connect(path)) as db:
        for schema in (SCHEMA_V1, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7,
                       SCHEMA_V8, SCHEMA_V9, SCHEMA_V10, SCHEMA_V11):
            db.executescript(schema)
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute("PRAGMA user_version=11")
    return Store(path)


class UpgradedWorksceneTests(test_workscene_stage.WorksceneStage):
    """Replay every existing stage case on v11 -> current, including process recovery."""

    def setUp(self):
        with patch.object(test_workscene_stage, "Store", open_upgraded_store):
            super().setUp()

    def test_pending_reservation_survives_reopen_and_host_completion(self):
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], CORE_SCHEMA_VERSION)
        self.assertTrue(self.reserve(self.scene())["execute_once"])
        self.store.close()
        self.store = Store(self.dbpath)
        self.assertFalse(self.reserve(self.scene())["execute_once"])
        self.assertEqual(self.store.committed_actions(self.scope, include_pending=True),
                         [{"action_id": "job", "state": "pending"}])
        self.store.finish_action(self.scope, self.lease, "job", state="succeeded")
        self.assertEqual(self.reserve(self.scene())["state"], "succeeded")
        self.assertEqual(self.store.committed_actions(self.scope),
                         [{"action_id": "job", "state": "succeeded"}])


class CurrentSchemaReleaseTests(test_runtime_release.RuntimeReleaseTests):
    """Exercise the same consumers against compatible temporary release manifests."""

    def setUp(self):
        super().setUp()
        for name in ("baseline", "candidate"):
            path = self.root / ".context-rail" / "releases" / name / "runtime-release.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["store_schema"] = CORE_SCHEMA_VERSION
            path.write_text(json.dumps(manifest), encoding="utf-8")


class CalibrationTests(unittest.TestCase):
    def test_omitted_and_empty_stable_evidence_preserve_inline_and_cold_scores(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data, expected = native_client_acceptance.fixture(root / "case", existing_memory=False)
            case = root / "case.json"
            case.write_text(json.dumps({
                "schema": 1, "workspace": data["workspace"], "task": data["scope"]["task"],
                "session": "owner", "snapshot": data["snapshot"], "budget": 7000,
                "oracle": {"required_ids": ["R001", "missing"], "next_action": None,
                           "cold_ref": {**data["cold_ref"], "start": data["start"]},
                           "cold_text": expected["cold_tail"]},
            }), encoding="utf-8")
            original = BridgeEvidence.packet

            def packet(bridge, *args, **kwargs):
                value = original(bridge, *args, **kwargs)
                context = value["context"]
                self.assertFalse(context.pop("stable_evidence", []))
                if explicit:
                    context["stable_evidence"] = []
                return value

            for explicit in (False, True):
                with self.subTest(explicit=explicit), patch.object(BridgeEvidence, "packet", packet):
                    report = calibrate(case)
                    measured = report["comparison"]["packet_with_cold_read"]
                    self.assertEqual(measured["missing_required_ids"], ["missing"])
                    self.assertFalse(measured["cold_page_was_inline"])
                    self.assertEqual(report["scenarios"]["cold_read"], {"exact": True, "calls": 1})


class NonFiniteJsonTests(unittest.TestCase):
    def test_malformed_output_is_readable_and_extraction_rejects_nonfinite_numbers(self):
        with tempfile.TemporaryDirectory() as temp, Store(":memory:") as store:
            scope = Scope("local", "capture", "main", "numbers")
            lease = store.create_task(scope, Target("owner", "local", "test"), "read output",
                                      allowed_providers=("local",))
            recorder = OutputRecorder(store, scope, lease, Path(temp))
            tools = ContextTools(store, scope, "owner")
            for index, token in enumerate(("NaN", "Infinity", "-Infinity", "1e999")):
                with self.subTest(token=token):
                    raw = '{"values":[' + token + '],"password":"CANARY_NUMBER_341"}'
                    saved = recorder.capture({
                        "call_id": f"json-{index}", "tool": "shell", "argv": ["report"],
                        "cwd": temp, "started_at": 0, "finished_at": 1, "exit_code": 0,
                        "stdout": raw, "stderr": "",
                    })
                    source = saved["stdout"]["ref"]
                    result = tools.call("context.extract", {"source": source, "kind": "json"})
                    self.assertEqual(result["status"], "parse_failed")
                    self.assertFalse(result["scan"]["complete"])
                    self.assertEqual(store.get(scope, Ref(**result["source"])).content, raw.encode())
                    self.assertNotIn("CANARY_NUMBER_341", sanitize_capture(raw, "tool").value)

    def test_native_nonfinite_values_still_rejected_and_strings_preserved(self):
        for number in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(number=number), self.assertRaises(CaptureError):
                sanitize_capture({"values": [number]}, "tool")
        text = '{"value":"NaN","count":1.5}'
        self.assertEqual(json.loads(sanitize_capture(text, "tool").value), json.loads(text))


class CaptureQueueTests(unittest.TestCase):
    # Reuse the overlay-first subprocess and private SQLite home of the existing suite.
    memory_call = test_capture_redaction.CaptureRedactionTests.memory_call

    def test_short_and_excluded_jobs_scrub_every_column_without_model_calls(self):
        result = self.memory_call("""
from listener import Store, Service
store = Store(home)
service = Service.__new__(Service)
service.store, service.home, service.config = store, home, {}
for jid, state in (("short", "ready_to_save"), ("history", "retry")):
    payload = {"user": "password=" + request[0], "final": "short response", "source": "doc",
               "kind": "document", "summary": request[1], "offset": 0,
               "_native_user_flags": {"is_meta": jid == "history"}}
    result = {"judgment": {"notes": [], "diagnostic": {"password": request[1]}},
              "existing": [{"snippet": request[0], "title": "public"}]}
    with store.db:
        store.db.execute("INSERT INTO jobs(id,source,payload,state,created,available,result,error,files) "
                         "VALUES(?,?,?,?,0,0,?,?,?)",
                         (jid, "doc/" + request[0], json.dumps(payload), state, json.dumps(result),
                          "password=" + request[2], json.dumps([{"title": request[2]}])))
    service.process_one()
store.db.close()
store = Store(home)
print(json.dumps({"jobs": {r["id"]: dict(r) for r in store.db.execute("SELECT * FROM jobs")},
                  "calls": store.db.execute("SELECT count(*) FROM calls").fetchone()[0]}))
store.db.close()
""", ["PAYLOAD_CANARY_732", "RESULT_CANARY_823", "ERROR_CANARY_931"])
        self.assertEqual(result["calls"], 0)
        for jid, state in (("short", "skipped"), ("history", "filtered")):
            job = result["jobs"][jid]
            for column, value in job.items():
                with self.subTest(job=jid, column=column):
                    self.assertNotIn("_CANARY_", str(value))
            self.assertEqual(job["state"], state)
            self.assertIsNone(job["error"])
            self.assertEqual(json.loads(job["payload"])["final"], "short response")
            self.assertEqual(json.loads(job["result"])["existing"][0]["title"], "public")

    def test_rejudgment_archives_only_the_sanitized_prior_result(self):
        result = self.memory_call("""
from listener import Store, Service
store = Store(home)
service = Service.__new__(Service)
service.store, service.home, service.config = store, home, {}
payload = {"kind": "codex", "user": "<system-reminder>old</system-reminder>\\n"
           "Always keep the verified new correction with source references.", "final": "ok"}
envelope = {"judgment": {"notes": [], "diagnostic": {"api_key": request}}, "existing": []}
with store.db:
    store.db.execute("INSERT INTO jobs(id,source,payload,state,created,available,result) "
                     "VALUES('old','doc',?,'ready_to_save',0,0,?)",
                     (json.dumps(payload), json.dumps(envelope)))
service.process_one()
print(json.dumps({"row": dict(store.db.execute("SELECT * FROM jobs").fetchone()),
                  "prior": json.loads(store.db.execute("SELECT prior_result FROM origin_rejudgments").fetchone()[0])}))
store.db.close()
""", "PRIOR_CANARY_491")
        self.assertEqual(result["row"]["state"], "queued")
        self.assertIsNone(result["row"]["result"])
        self.assertEqual(result["prior"]["judgment"]["diagnostic"]["api_key"], "[REDACTED]")

    def judge(self, *, cancel):
        return self.memory_call("""
from listener import Store, Service
class Memory:
    def recall(self, *args, **kwargs):
        return {"results": [{"path": "doc", "excerpt": "password=RECALL_CANARY_157", "status": "accepted",
                             "permalink": "doc", "date": "2026-12-26"}]}
    def observations(self, *args):
        return []
    def invoke(self, operation, selected, existing):
        self.seen = existing
        if request["cancel"]:
            store.cancel_jobs(["new"], "cancel while receiving the response")
        return {"notes": [], "diagnostic": {"password": "REPLY_CANARY_257"}}, {"input_tokens": 40, "output_tokens": 4}

store = Store(home)
service = Service.__new__(Service)
service.store, service.home, service.memory, service.observer = store, home, Memory(), None
service.config = {"vault": str(home), "sources": [], "resource_manager": {"enabled": True},
                  "max_calls_per_day": 5, "max_calls_per_hour": 5, "max_tokens_per_day": 50000}
payload = {"kind": "document", "source": "doc", "offset": 0, "user": "",
           "final": "Verified because this is useful evidence. " * 5}
with store.db:
    store.db.execute("INSERT INTO jobs(id,source,payload,state,created,available) "
                     "VALUES('new','doc',?,'queued',0,0)", (json.dumps(payload),))
service.process_one()
print(json.dumps({"job": dict(store.db.execute("SELECT * FROM jobs").fetchone()), "seen": service.memory.seen,
                  "usage": list(store.db.execute("SELECT count(*),sum(tokens) FROM calls").fetchone())}))
store.db.close()
""", {"cancel": cancel})

    def test_new_judgment_does_not_persist_unredacted_recall_excerpts(self):
        result = self.judge(cancel=False)
        self.assertEqual(result["job"]["state"], "skipped")
        self.assertNotIn("_CANARY_", json.dumps(result))
        self.assertEqual(json.loads(result["job"]["result"])["existing"], result["seen"])

    def test_overlay_cancellation_retains_usage_and_only_a_sanitized_response(self):
        result = self.judge(cancel=True)
        self.assertEqual(result["usage"], [1, 44])
        self.assertEqual(result["job"]["state"], "cancelled")
        self.assertIsNone(result["job"]["files"])
        self.assertNotIn("_CANARY_", json.dumps(result))
        self.assertEqual(json.loads(result["job"]["result"])["judgment"]["notes"], [])

    def test_overlay_final_message_and_completed_turn_use_the_same_channels(self):
        cases = [{"phase": "final"}, {"channel": "final_answer"}, {"phase": "final_answer"},
                 {"phase": "analysis", "channel": "final"}, {"channel": "commentary"}, {}]
        result = self.memory_call("""
from listener import reduce_record
import native_event_stream
results = []
for fields in request:
    context = {}
    payload = dict(fields, type="message", role="assistant", content="reply")
    reduce_record("codex", {"type": "response_item", "payload": payload}, context)
    turn = reduce_record("codex", {"type": "event_msg", "payload": {"type": "task_complete"}}, context)
    results.append([native_event_stream.is_final_message(payload), turn["final"]])
print(json.dumps(results))
""", cases)
        self.assertEqual(result, [[True, "reply"]] * 3 + [[False, ""]] * 3)
