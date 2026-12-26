"""Wave 2 compiler regressions through real packet, controller and Store boundaries."""
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from contextrail import (
    CacheLayout, Compiler, CompactionLifecycle, ContextController, Ref, RequestBudget,
    Scope, Selection, SelectionGroup, Store, Target,
)
from contextrail.errors import AccessDenied, StaleSnapshot, Unavailable
from contextrail.precompute import IdlePrecomputer
from contextrail.sufficiency import EvidenceRecord, check_packet_sufficiency, evaluate_sufficiency
from contextrail.trajectory_mask import (
    MaskBatchState, MaskPolicy, compile_with_masks, mask_for_handoff, parse_mask_stub,
)


class CompilerFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 1000.0
        self.store = Store(self.root / "rail.db", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.scope = Scope("tenant", "project", "main", "compiler")
        self.target = Target("agent", "provider", "model")
        self.lease = self.store.create_task(
            self.scope, self.target, "保持字节稳定", acceptance=("All tests must pass",),
            allowed_providers=("provider",),
        )
        self.compiler = Compiler(self.store)
        self.layout = CacheLayout("turns")

    def put(self, name, text, rev=0, **kwargs):
        return self.store.put(self.scope, self.lease, name, text.encode("utf-8"),
                              expected_revision=rev, **kwargs)

    def snapshot(self, *items, groups=()):
        return self.store.snapshot(self.scope, self.lease, items, groups=groups)

    def packet(self, sid, **kwargs):
        return self.compiler.compile(self.scope, sid, self.target.session, budget=100_000, **kwargs)

    def brief(self, sid, **kwargs):
        return self.compiler.brief(self.scope, sid, self.target.session,
                                   budget=20_000, include_trace=False, **kwargs)


class PrefixTests(CompilerFixture):
    def test_legacy_view_also_exposes_an_empty_stable_array(self):
        packet = self.packet(self.snapshot(Selection(self.put("ordinary", "data"))))
        self.assertEqual(json.loads(packet.body).get("stable_evidence"), [])

    def test_required_group_members_change_prefix_and_cannot_be_stubbed(self):
        anchor = self.put("anchor", "stable")
        packets = []
        for rev in range(2):
            member = self.put("run", f"prior {rev}\n" * 200, rev=rev)
            last = self.put("new", "4 passed", rev=rev)
            sid = self.snapshot(Selection(anchor), Selection(member), Selection(last),
                                groups=(SelectionGroup("mandatory", (anchor, member), required=True),))
            meta = {r: {"kind": "test_run", "command": "pytest", "exit_code": code}
                    for r, code in ((member, 1), (last, 0))}
            packet, masks = compile_with_masks(self.compiler, self.scope, sid, self.target.session,
                                               budget=15_000, layout=self.layout, mask_policy=MaskPolicy(),
                                               observations=meta, at_handoff=True)
            self.assertNotIn(member, masks.materialized_masks)
            packets.append(packet)
        self.assertNotEqual(packets[0].prefix_digest, packets[1].prefix_digest)

    def test_twelve_turns_one_declared_utf8_prefix_and_live_tail(self):
        pinned = self.put("pin", "固定证据 🛤")
        chosen = [Selection(pinned, required=True, cache_stable=True)]
        prefixes = set()
        for i in range(12):
            self.now += 1
            ref = self.put(f"optional-{i}", f"turn {i} data")
            chosen.append(Selection(ref))
            self.store.begin_action(self.scope, self.lease, f"action-{i}")
            self.store.finish_action(self.scope, self.lease, f"action-{i}", state="succeeded")
            reads = [{"tool": "read", "args": {}, "ref": asdict(ref), "current": True}] if i % 2 else []
            packet = self.packet(self.snapshot(*chosen), layout=self.layout, completed_reads=reads)
            raw = packet.body.encode("utf-8")
            marker = b',"evidence":['
            prefix = raw[:raw.index(marker) + len(marker)]
            self.assertEqual(hashlib.sha256(prefix).hexdigest(), packet.prefix_digest)
            prefixes.add(prefix)
            body = json.loads(raw)
            self.assertEqual(body["host_control_state"]["completed_reads"], reads)
            self.assertEqual(len(body["host_control_state"]["committed_actions"]), i + 1)
            self.assertEqual(len(body["evidence"]), i + 1)
            self.assertEqual(packet.units, len(raw))
        self.assertEqual(len(prefixes), 1)
        prefix = prefixes.pop()
        self.assertIn("固定证据 🛤".encode(), prefix)
        self.assertIn("保持字节稳定".encode(), prefix)
        for field in (b'"version"', b'"task_version"', b'"completed_reads"', b'"committed_actions"'):
            self.assertNotIn(field, prefix)

    def test_empty_stable_array_and_required_revisions(self):
        self.assertEqual(json.loads(self.packet(self.snapshot(), structured_channels=True).body)
                         .get("stable_evidence"), [])
        for stable in (True, False):
            packets = []
            for i in range(2):
                ref = self.put(f"pin-{stable}", f"version {i}", rev=i)
                sid = self.snapshot(Selection(ref, required=True, cache_stable=stable))
                packets.append(self.packet(sid, layout=self.layout))
            self.assertNotEqual(packets[0].prefix_digest, packets[1].prefix_digest)


class MaskTests(CompilerFixture):
    def test_distinct_unresolved_diagnostics_survive_default_mask_and_recovery(self):
        for case in range(12):
            with self.subTest(case=case):
                refs, meta, originals = [], {}, {}
                for i, error in enumerate(("retired", "prior", "prior", "latest", "latest")):
                    text = (f"Traceback (most recent call last):\n  File \"a.py\", line {case + 1}\n"
                            f"AssertionError: {error} mismatch\n" + "detail\n" * 180 +
                            f"FAILED test_{case} - {error}\n1 failed in {i}.0s\n")
                    ref = self.put(f"case{case}/run{i}.log", text)
                    refs.append(ref)
                    originals[ref] = text
                    meta[ref] = {"kind": "test_run", "command": "pytest -q", "exit_code": 1}
                sid = self.snapshot(*(Selection(r) for r in refs))
                ctrl = ContextController(self.compiler, self.scope, sid, self.target.session,
                                         budget=RequestBudget(50_000), mask_policy=MaskPolicy(), observations=meta)
                turn = ctrl.compile("verify", check_sufficiency=True)
                rows = {Ref(**e["ref"]): e["text"] for e in json.loads(turn.packet.body)["evidence"]}
                self.assertEqual(rows[refs[2]], originals[refs[2]])
                self.assertEqual(rows[refs[4]], originals[refs[4]])
                self.assertEqual(set(turn.mask_evaluation.materialized_masks), {refs[i] for i in (0, 1, 3)})
                for i in (0, 1, 3):
                    stub = parse_mask_stub(rows[refs[i]])
                    self.assertEqual(stub["ref"], refs[i])
                    self.assertEqual(self.store.get(self.scope, stub["ref"]).content, originals[refs[i]].encode())
                self.assertEqual(turn.sufficiency["status"], "insufficient")
                ctrl.request(refs[0])
                recovered = ctrl.compile("verify").packet
                self.assertIn(originals[refs[0]], [e["text"] for e in json.loads(recovered.body)["evidence"]])

    def test_controller_escalates_cold_pass_with_masking(self):
        passing = self.put("ci/output.txt", "pytest -q\n12 passed, 0 failed\n")
        sid = self.snapshot(Selection(passing))
        ctrl = ContextController(self.compiler, self.scope, sid, self.target.session,
                                 budget=RequestBudget(12_000), mask_policy=MaskPolicy())
        cold = ctrl.compile("verify", query="unrelated", check_sufficiency=True)
        self.assertIsNotNone(cold.sufficiency)
        self.assertEqual(cold.sufficiency["status"], "insufficient")
        turn = ctrl.compile("verify", query="unrelated", auto_escalate_sufficiency=True)
        self.assertEqual(turn.sufficiency["status"], "sufficient")
        self.assertEqual(turn.sufficiency["escalated_refs"], [asdict(passing)])
        self.assertIn(passing, turn.packet.included)

    def test_mask_options_and_handoff_preserve_channels(self):
        ref = self.put("result", "Ran 2 tests\nOK")
        sid = self.snapshot(Selection(ref))
        opts = dict(check_sufficiency=True, enable_read_tool=False,
                    completed_reads=[{"tool": "read", "ref": asdict(ref), "current": True}])
        for enabled in (False, True):
            packet, _ = compile_with_masks(self.compiler, self.scope, sid, self.target.session,
                                           budget=15_000, mask_policy=MaskPolicy(enabled=enabled), **opts)
            body = json.loads(packet.body)
            self.assertNotIn("read_tool", body)
            self.assertEqual(body["host_control_state"]["completed_reads"][0]["ref"], asdict(ref))
            self.assertTrue(body["sufficiency"]["sufficient"])
        h = self.store.prepare(self.scope, self.lease, sid, Target("receiver", "provider", "model"))
        bound = mask_for_handoff(self.compiler, self.scope, h.id, budget=15_000, **opts)
        self.assertTrue(json.loads(bound.packet.body)["sufficiency"]["sufficient"])


class VerificationTests(unittest.TestCase):
    def check(self, name, text, criterion="All tests must pass"):
        ref = Ref(name, 1)
        return evaluate_sufficiency({"acceptance": [criterion]}, [EvidenceRecord(ref, text)])

    def test_failed_runs_and_plans_are_never_verification(self):
        for i in range(12):
            for content in (f"pytest\nFAILED test_x{i}\n1 failed, {i + 1} passed",
                            f"Plan to run pytest later for test_x{i}"):
                with self.subTest(content=content):
                    self.assertEqual(self.check(f"pytest-{i}.log", content).status, "insufficient")

    def test_source_is_not_a_passing_execution(self):
        sources = [(f"tests/test_{i}.py", f"class Test{i}:\n    def test_case(self):\n        assert True")
                   for i in range(104)]
        sources += [("test_one.js", "test('case', () => expect(true))"),
                    ("test_two.ts", "class TestChecks {}"),
                    ("test_three.py", "def test_output():\n    assert '12 passed' in result")]
        accepted = [name for name, text in sources
                    if self.check(name, text, f"{name} must pass").status == "sufficient"]
        self.assertEqual(accepted, [])

    def test_negative_signals_override_success_and_verification_links(self):
        ref = Ref("ci/output.txt", 1)
        state = {"acceptance": ["All tests must pass"], "task_state": [
            {"kind": "verification", "status": "active", "text": "tests", "sources": [asdict(ref)]}]}
        for signal in ("FAILED", "AssertionError", "Traceback", "exit code 1", "ERRORS", "0 passed",
                       "will run pytest", "TODO: run tests", "plan to run tests", "1 error", "Ran 0 tests"):
            with self.subTest(signal=signal):
                result = evaluate_sufficiency(state, [EvidenceRecord(ref, f"{signal}\n10 passed\nOK")])
                self.assertEqual(result.status, "insufficient")

    def test_matching_observed_outcomes_are_filename_independent(self):
        for output in ("10 passed, 0 failed", "Ran 4 tests in 0.1s\nOK", "pytest exit code 0",
                       '{"schema":"contextrail.tool-result.v1","argv":["pytest"],"exit_code":0}',
                       '{"type":"test_receipt","verified":true,"status":"passed"}'):
            with self.subTest(output=output):
                self.assertEqual(self.check("ci/output.txt", output).status, "sufficient")
        target = "test_refund must pass"
        self.assertEqual(self.check("ci/output.txt", "test_refund PASSED\n2 passed", target).status, "sufficient")
        self.assertEqual(self.check("ci/output.txt", "test_refund_old PASSED\n1 passed", target).status, "insufficient")
        self.assertEqual(self.check("ci/output.txt", "pytest test_other\n3 passed", target).status, "insufficient")

    def test_requested_pass_and_failure_bearing_receipts_are_not_observations_of_success(self):
        for text in ("Pass tests/test_refund.py verification", "PASS the following checks",
                     '{"status":"passed","verified":true,"log":"AssertionError"}',
                     '{"exit_code":0,"message":"FAILED test_refund"}'):
            with self.subTest(text=text):
                self.assertEqual(self.check("ci/output.txt", text).status, "insufficient")

    def test_all_mandatory_snapshot_bridge_and_independent_task_sources(self):
        a, b = Ref("a", 1), Ref("b", 1)
        loaded = [EvidenceRecord(a, "A"), EvidenceRecord(b, "B")]
        bridge = [{"id": "R1", "req_refs": (a,), "evidence_refs": (a, b)}]
        states = [({"evidence": [{"required": True, "ref": asdict(r)} for r in (a, b)]}, []),
                  ({}, bridge), ({}, [{"id": "R2", "req_refs": (a, b)}]),
                  ({"task_state": [{"status": "active", "kind": "requirement", "text": "linked",
                                    "sources": [asdict(a), asdict(b)]}]}, [{"id": "R3", "req_refs": (a,)}])]
        for state, reqs in states:
            with self.subTest(state=state, reqs=reqs):
                self.assertEqual(evaluate_sufficiency(state, loaded[:1], bridge_requirements=reqs).status,
                                 "insufficient")
                self.assertEqual(evaluate_sufficiency(state, loaded, bridge_requirements=reqs).status,
                                 "sufficient")

    def test_short_runner_label_needs_unambiguous_loaded_test_path(self):
        criterion = {"acceptance": ["Pass tests/test_refund.py verification"]}
        source = EvidenceRecord(Ref("tests/test_refund.py", 1), "def test_refund(): pass")
        runner = EvidenceRecord(Ref("ci/result.txt", 1), "PASSED test_refund\n")
        self.assertEqual(evaluate_sufficiency(criterion, [source]).status, "insufficient")
        self.assertEqual(evaluate_sufficiency(criterion, [runner]).status, "insufficient")
        self.assertEqual(evaluate_sufficiency(criterion, [source, runner]).status, "sufficient")
        unrelated = replace(runner, text="PASSED test_refund_other\n")
        self.assertEqual(evaluate_sufficiency(criterion, [source, unrelated]).status, "insufficient")
        ambiguous = replace(source, ref=Ref("other/test_refund.py", 1))
        self.assertEqual(evaluate_sufficiency(criterion, [source, runner, ambiguous]).status, "insufficient")

    def test_failed_parent_log_cannot_pass_through_a_short_preview(self):
        state = {"acceptance": ["Tests must pass"]}
        preview = EvidenceRecord(Ref("ci/output.txt", 1), "1 passed", tier="L1")
        self.assertEqual(evaluate_sufficiency(state, [preview]).status, "insufficient")
        self.assertEqual(evaluate_sufficiency(state, [replace(preview, tier="L2", text="10 passed, 0 failed, 0 errors")]).status,
                         "sufficient")


class EvidenceTests(CompilerFixture):
    def test_unavailable_snapshot_and_quarantined_evidence_fail_closed(self):
        ref = self.put("ci/output.txt", "2 passed")
        sid = self.snapshot(Selection(ref, required=True))
        packet = self.packet(sid)
        self.assertEqual(check_packet_sufficiency(self.store, self.scope, packet).status, "sufficient")
        self.store.quarantine(self.scope, self.lease, ref, reason="revoked")
        for obsolete in (packet, replace(packet, snapshot="missing")):
            with self.subTest(snapshot=obsolete.snapshot):
                result = check_packet_sufficiency(self.store, self.scope, obsolete)
                self.assertIn(result.status, ("insufficient", "unavailable_evidence"))
                self.assertFalse(result.sufficient)
                self.assertTrue(result.remaining_gaps)

    def test_bridge_ledger_unavailable_does_not_erase_requirements(self):
        manifest = self.put("bridge/task/exports/one/manifest", json.dumps({
            "schema": "contextrail.bridge/v1", "ledger_ref": asdict(Ref("missing", 1)),
            "required_ids": ["R1"],
        }))
        passing = self.put("ci/output.txt", "3 passed")
        sid = self.snapshot(Selection(manifest, required=True), Selection(passing))
        packet = self.packet(sid, check_sufficiency=True)
        report = json.loads(packet.body)["sufficiency"]
        self.assertEqual(report["status"], "unavailable_evidence")
        self.assertFalse(check_packet_sufficiency(self.store, self.scope, packet).sufficient)

    def test_active_task_state_requires_both_sources_and_reports_labels(self):
        a = self.put("proof/a", "1 passed")
        b = self.put("proof/b", "second item")
        self.store.add_task_state(self.scope, self.lease, kind="requirement", text="bound proofs",
                                  sources=(a, b))
        sid = self.snapshot(Selection(a), Selection(b))
        cold = self.packet(sid, cold=(b,), check_sufficiency=True)
        self.assertEqual(json.loads(cold.body)["sufficiency"]["status"], "insufficient")
        complete = self.packet(sid, cold=(b,), auto_escalate_sufficiency=True)
        self.assertIn(b, complete.included)
        for packet in (complete, self.brief(sid, check_sufficiency=True)):
            report = json.loads(packet.body)["sufficiency"]
            self.assertTrue(report["sufficient"])
            labels = {Ref(**row["ref"]): row for row in report["source_provenance"]}
            for r in (a, b):
                self.assertEqual(labels[r]["integrity_taint"], "external_untrusted")
                self.assertEqual(labels[r]["observation_provenance"], "host_executed_tool")
            self.assertEqual(check_packet_sufficiency(self.store, self.scope, packet).to_dict(), report)

    def test_grouped_escalation_promotes_real_result_and_dependency(self):
        passed = self.put("ci/output.txt", "pytest\n3 passed, 0 failed")
        dep = self.put("config", "CI configuration")
        sid = self.snapshot(Selection(passed), Selection(dep), groups=(SelectionGroup("g", (passed, dep)),))
        for packet in (self.packet(sid, layout=self.layout, cold=(passed,), auto_escalate_sufficiency=True),
                       self.brief(sid, query="unrelated", auto_escalate_sufficiency=True)):
            self.assertTrue(json.loads(packet.body)["sufficiency"]["sufficient"])
            self.assertEqual(set(packet.included), {passed, dep})

    def test_m5_full_slice_recovery_and_brief(self):
        full = self.put("scope", '{"in_session_scope":false,"note":"sensitive data"}')
        window = Ref("scope", 1, 34, 48)
        for ref, requested in ((full, ()), (window, ()), (full, (window,))):
            sid = self.snapshot(Selection(ref))
            for render in (self.packet, self.brief):
                with self.subTest(ref=ref, requested=requested, render=render.__name__):
                    with self.assertRaises(AccessDenied):
                        render(sid, requested=requested)

    def test_m5_mask_rejected_before_flush_and_grant_expiry(self):
        foreign = self.put("foreign", json.dumps({
            "metadata": {"in_session_scope": False, "grant_id": "cross", "scope_grant_verified": True,
                         "grant_expires_at": self.now + 10},
            "note": "sensitive data" * 100,
        }))
        newest = self.put("last", "3 passed")
        sid = self.snapshot(Selection(foreign), Selection(newest))
        observations = {r: {"kind": "test_run", "command": "pytest", "exit_code": i}
                        for r, i in ((foreign, 1), (newest, 0))}
        state = MaskBatchState()
        def compile_turn(**kwargs):
            return compile_with_masks(self.compiler, self.scope, sid, self.target.session, budget=15_000,
                                      mask_policy=MaskPolicy(), mask_state=state, observations=observations,
                                      at_handoff=True, **kwargs)
        with self.assertRaises(AccessDenied):
            compile_turn()
        self.assertFalse(state.materialized_masks)
        packet, masks = compile_turn(active_grants={"cross"}, structured_channels=True)
        self.assertIn(foreign, masks.materialized_masks)
        self.assertNotIn("sensitive data", packet.body)
        self.now += 11
        with self.assertRaises(AccessDenied):
            compile_turn(active_grants={"cross"})

    def test_explicit_chained_summary_after_source_quarantine(self):
        a = self.put("ancestor", "original text")
        b = self.put("child", "second text")
        life = CompactionLifecycle(self.store)
        def compact(ref, parents=()):
            sid = self.snapshot(Selection(ref))
            job = life.begin(self.scope, self.lease, sid, reason="summary")
            return life.complete(self.scope, self.lease, job.id, title="summary", text="All tests must pass. original text",
                                 spans=(ref,), parent_summaries=parents)
        first = compact(a)
        second = compact(b, (first.id,))
        sid = self.snapshot(Selection(b))
        self.assertIn("original text", self.packet(sid, summaries=(second.id,)).body)
        self.store.quarantine(self.scope, self.lease, a, reason="revoked")
        current = self.snapshot(Selection(b))
        for summary in (first, second):
            with self.assertRaises(Unavailable):
                self.packet(current, summaries=(summary.id,))

    def test_summary_cannot_republish_out_of_scope_source(self):
        ref = self.put("foreign-summary", '{"in_session_scope":false,"note":"sensitive data"}')
        sid = self.snapshot(Selection(ref))
        life = CompactionLifecycle(self.store)
        job = life.begin(self.scope, self.lease, sid, reason="summary")
        summary = life.complete(self.scope, self.lease, job.id, title="summary", text="All tests must pass. sensitive data",
                                spans=(ref,))
        with self.assertRaises(AccessDenied):
            self.packet(self.snapshot(), summaries=(summary.id,))
        other = self.put("other", "in scope")
        sid = self.snapshot(Selection(other))
        job = life.begin(self.scope, self.lease, sid, reason="chained")
        child = life.complete(self.scope, self.lease, job.id, title="child", text="All tests must pass. sensitive data",
                              spans=(other,), parent_summaries=(summary.id,))
        with self.assertRaises(AccessDenied):
            self.packet(sid, summaries=(child.id,))

    def test_derived_artifact_cannot_outlive_its_source_in_a_new_snapshot(self):
        source = self.put("original", "1 passed")
        life = CompactionLifecycle(self.store)
        job = life.begin(self.scope, self.lease, self.snapshot(Selection(source)), reason="summary")
        summary = life.complete(self.scope, self.lease, job.id, title="result", text="All tests must pass. 1 passed",
                                spans=(source,))
        derived = self.put("report", summary.text, taint=summary.taint)
        sid = self.snapshot(Selection(derived, required=True))
        earlier = self.packet(sid)
        self.store.quarantine(self.scope, self.lease, source, reason="revoked")
        fresh = self.snapshot(Selection(derived, required=True))
        for render in (self.packet, self.brief):
            with self.subTest(renderer=render.__name__), self.assertRaises(Unavailable):
                render(fresh)
        self.assertEqual(check_packet_sufficiency(self.store, self.scope, earlier).status, "unavailable_evidence")

    def test_scope_expiry_invalidates_standalone_verification(self):
        ref = self.put("scope", json.dumps({"in_session_scope": False, "grant_id": "allow",
                       "scope_grant_verified": True, "grant_expires_at": self.now + 1, "stdout": "1 passed"}))
        packet = self.packet(self.snapshot(Selection(ref, required=True)), active_grants={"allow"})
        self.assertTrue(check_packet_sufficiency(self.store, self.scope, packet, active_grants={"allow"}).sufficient)
        self.now += 2
        self.assertFalse(check_packet_sufficiency(self.store, self.scope, packet, active_grants={"allow"}).sufficient)

    def test_warm_brief_rejects_revoked_source(self):
        ref = self.put("warm", "sensitive output " * 200)
        sid = self.snapshot(Selection(ref))
        with IdlePrecomputer(self.store, self.scope, self.target.session, sid,
                             cache_path=self.root / "sidecar.db") as pre:
            pre.run()
            self.assertIn("sensitive output", self.brief(sid, precompute_cache=pre.cache).body)
            self.store.quarantine(self.scope, self.lease, ref, reason="revoked")
            with self.assertRaises((Unavailable, StaleSnapshot)):
                self.brief(sid, precompute_cache=pre.cache)
