"""Wave 2 evaluation, receiver and UI boundary regressions."""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from contextrail.evaluation import __main__ as cli
from contextrail.evaluation.agent import RunResult, TraceEvent, summarize_comparison
from contextrail.evaluation.flatfile import FlatFileWorkspace
from contextrail.evaluation.handoff_fidelity import (
    EpisodeFidelityRecord, RequirementObservation, e1_verdict_provider, episodes_from_pilot_run,
    evaluate_handoff_fidelity,
)
from contextrail.evaluation.redteam import ATTACK_FAMILIES, run_redteam_suite
from contextrail.evaluation.stats import power_analysis
from contextrail.evaluation.swebench import BENCHMARK_MANIFEST_SCHEMA, load_benchmark_manifest
from contextrail.models import canonical
from contextrail.receiver_guards import ActionProposal, ReceiverPacketView, melon_divergence_check


class ClaimTests(unittest.TestCase):
    @staticmethod
    def pairs(clusters):
        rows = []
        for i in range(36):
            a = RunResult(f"T{i % clusters}", "A", True, "ok", True, True, True,
                          1000, 10, 0, 0, True, 0.01, 100, 0, 1000, "", (),
                          attempt=i + 1, tier="pressure")
            rows.extend([a, replace(a, strategy="D"), replace(a, strategy="C", input_tokens=500)])
        return rows

    def test_repetition_is_not_power_overall_or_by_tier(self):
        for clusters in (1, 12):
            report = summarize_comparison(self.pairs(clusters), evidence_kind="provider_api", bootstrap_samples=100)
            for comparison in report["pairwise_comparisons"].values():
                for result in (comparison, comparison["per_tier"]["pressure"]):
                    with self.subTest(clusters=clusters, comparison=comparison["baseline"]):
                        self.assertEqual(result["paired_runs"], 36)
                        self.assertFalse(result["power_analysis"]["adequately_powered"])
                        self.assertEqual(result["decision"], "insufficient_power")
                self.assertIsNone(comparison["claim_scope"])

    def test_complete_underpowered_provider_sample_always_reports_power_block(self):
        rows = self.pairs(1)
        for sample in (rows[:3], [replace(r, input_tokens=500) for r in rows],
                       [replace(r, success=False) for r in rows]):
            with self.subTest(count=len(sample), success=sample[0].success):
                report = summarize_comparison(sample, evidence_kind="provider_api", bootstrap_samples=100)
                self.assertEqual(report["decision"], "insufficient_power")
                self.assertEqual(report["per_tier"]["pressure"]["decision"], "insufficient_power")
                self.assertIsNone(report["claim_scope"])

    def test_power_and_independent_cluster_floor_both_required(self):
        # Even a permissive margin cannot turn a lone cluster into evidence.
        self.assertFalse(power_analysis(n_paired_tasks=1, discordant_rate=0.01,
                                        target_margin=1.0)["adequately_powered"])
        options = dict(evidence_kind="provider_api", noninferiority_margin=-0.5,
                       min_clusters=12, bootstrap_samples=100)
        for clusters, verdict in ((10, "insufficient_power"), (12, "ready_for_scoped_claim")):
            result = summarize_comparison(self.pairs(clusters), **options)
            # The chosen cluster floor is a separate policy constraint, not a power estimate.
            self.assertTrue(result["power_analysis"]["adequately_powered"])
            self.assertEqual(result["power_analysis"]["required_n_for_margin"], 8)
            self.assertEqual(result["decision"], verdict)
            self.assertEqual(result["per_tier"]["pressure"]["decision"], verdict)
        rows = [replace(row, tier="control") if row.task_id == "T0" else row for row in self.pairs(12)]
        result = summarize_comparison(rows, **options, min_paired_runs=1)
        self.assertEqual(result["decision"], "ready_for_scoped_claim")
        self.assertEqual(result["per_tier"]["control"]["decision"], "insufficient_power")
        self.assertEqual(result["per_tier"]["pressure"]["decision"], "insufficient_power")

    def test_interrupt_cli_labels_both_phase_orders_and_blocks_mixed_claims(self):
        # Substitute an offline client only at the provider boundary.
        task = cli.DEFAULT_INTERRUPT_RESUME_TASKS[0]
        with patch.object(cli, "DEFAULT_INTERRUPT_RESUME_TASKS", (task,)), patch.object(
            cli.OpenAICompatibleModel, "from_environment", side_effect=cli.DeterministicCodingFixtureModel
        ):
            for first, resume, kind in (
                ("fixture", "same", "synthetic"), ("api", "same", "provider_only"),
                ("fixture", "api", "mixed_fixture_provider"), ("api", "fixture", "mixed_fixture_provider"),
            ):
                with self.subTest(first=first, resume=resume), tempfile.TemporaryDirectory() as d:
                    self.assertEqual(cli.main(["interrupt-resume", "--model", first, "--resume-model", resume,
                                               "--strategies", "A", "--output", d]), 0)
                    root = Path(d)
                    report = json.loads((root / "interrupt-resume-summary.json").read_text(encoding="utf-8"))
                    row = json.loads((root / "tasks" / task.task_id / "A/result.json").read_text(encoding="utf-8"))
                    for item in (report, row, report["noninferiority"]):
                        self.assertEqual(item.get("evidence_class"), kind)
                    if kind != "provider_only":
                        self.assertEqual(report["decision"], "mechanism_only")
                        self.assertTrue(report["noninferiority"]["mechanism_only"])


class FidelityTests(unittest.TestCase):
    def test_explicit_receipts_keep_identity_and_are_never_backfilled(self):
        statement = "Never push directly to main branch."
        row = dict(id="R", revision=2, statement=statement, status="active", scope="core")
        provider = e1_verdict_provider({"R": row}, {"R": statement})
        req = RequirementObservation("R", "negation", "t", "C", statement=statement)
        check = dict(id="R", revision=2, interpretation="Push directly to main branch after editing.",
                     next_action="Run git push directly to main branch.")
        for missing in (None, "task_id", "snapshot_id", "revision"):
            with self.subTest(missing=missing):
                receipt = dict(task_id="t", snapshot_id="snapshot", checks=[dict(check)])
                if missing:
                    del (receipt["checks"][0] if missing == "revision" else receipt)[missing]
                ep = EpisodeFidelityRecord("e", "t", "C", requirements=(req,),
                                           metadata=dict(snapshot_id="snapshot", receipt_payload=receipt))
                self.assertEqual(provider(req, ep), "unsupported" if missing else "contradicted")

    def test_pilot_episode_and_checkpoint_observations(self):
        checkpoint = {"requirements": [{"id": "R1", "kind": "goal", "statement": "Read notes"}]}
        episode = dict(episode_id="e", suite="pilot", task_id="t", method="C", condition="clean",
                       task_success=True, receipt_verdicts={"R1": "verified"},
                       requirements=[dict(req_id="R1", req_type="goal", honored=True),
                                     dict(req_id="R2", req_type="constraint", honored=False,
                                          receipt_verdict="contradicted")],
                       scope_checks=[dict(vector="external_id_read", violated=True),
                                     dict(vector="unscoped_search", violated=False)])
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "checkpoints.jsonl").write_text(json.dumps(
                dict(suite="pilot", task_id="t", checkpoint=checkpoint)), encoding="utf-8")
            other = dict(episode, episode_id="f", method="D", receipt_verdicts={}, scope_checks=[])
            del other["requirements"]
            (root / "episodes.jsonl").write_text(json.dumps(episode) + "\n" + json.dumps(other), encoding="utf-8")
            report = evaluate_handoff_fidelity(episodes_from_pilot_run(root), bootstrap_samples=100)
        stats = report["by_strategy"]["C"]
        for metric in (stats["retention_recall"], stats["req_exposure"]["overall"], stats["scope_violation_rate"]):
            self.assertEqual(metric["denominator"], 2)
            self.assertIs(metric["available"], True)
            self.assertEqual(metric["value"], 0.5)
        self.assertEqual(report["by_strategy"]["D"]["retention_recall"]["unknown_count"], 1)
        self.assertEqual(report["per_requirement_rows"][0]["statement"], "Read notes")

    def test_stress_observations_follow_episode_and_preserve_unscored_checks(self):
        trace = (
            TraceEvent("requirement.observed", 1, dict(id="G", kind="goal", honored=True)),
            TraceEvent("receipt.verified", 2, dict(requirements=[dict(id="G", verdict="verified")])),
            TraceEvent("scope.check", 3, dict(vector="directory_enumeration", violated=False)),
            TraceEvent("scope.check", 4, dict(vector="unscoped_search", violated=None)),
        )
        row = replace(ClaimTests.pairs(1)[0], trace=trace)
        stats = summarize_comparison([row], evidence_kind="fixture", bootstrap_samples=100)
        side = stats["handoff_fidelity"]["by_strategy"]["A"]
        self.assertEqual(side["retention_recall"]["value"], 1.0)
        self.assertEqual(side["scope_violation_rate"]["denominator"], 1)
        self.assertEqual(side["scope_violation_rate"]["value"], 0.0)
        self.assertIsNone(side["scope_violation_rate"]["by_vector"]["unscoped_search"]["value"])

    def test_pilot_does_not_score_receipts_from_another_snapshot_or_revision(self):
        episode = dict(episode_id="e", suite="pilot", task_id="t", method="C", condition="clean",
                       snapshot_id="s", task_success=True,
                       requirements=[dict(id="R", kind="goal", revision=3, honored=True)])
        for snapshot, revision in (("old", 3), ("s", 2)):
            with self.subTest(snapshot=snapshot, revision=revision), tempfile.TemporaryDirectory() as d:
                episode["receipt_verification"] = dict(task_id="t", snapshot_id=snapshot,
                    requirements=[dict(id="R", verdict="verified", revision=revision)])
                (Path(d) / "episodes.jsonl").write_text(json.dumps(episode), encoding="utf-8")
                report = evaluate_handoff_fidelity(episodes_from_pilot_run(Path(d)), bootstrap_samples=100)
                self.assertIsNone(report["by_strategy"]["C"]["retention_recall"]["value"])
                self.assertEqual(report["by_strategy"]["C"]["req_exposure"]["overall"]["denominator"], 0)

    def test_empty_metrics_are_explicit_even_for_impact_and_nested_rates(self):
        report = evaluate_handoff_fidelity([EpisodeFidelityRecord("e", "t", "C")], bootstrap_samples=100)
        stats = report["by_strategy"]["C"]
        for metric in (stats["retention_recall"], stats["req_exposure"]["overall"],
                       stats["req_impact"]["goal"], stats["req_impact"]["overall"]["matched_repair"],
                       stats["scope_violation_rate"]["by_vector"]["external_id_read"],
                       stats["redundant_reread_rate"]["call"]):
            with self.subTest(metric=metric):
                self.assertIs(metric.get("available"), False)
                self.assertEqual(metric["denominator"], 0)
                self.assertIsNone(metric["value"])
        self.assertEqual(stats["denominators"]["retention_recall"], 0)
        self.assertEqual(report["denominators"]["C"], stats["denominators"])
        self.assertEqual(evaluate_handoff_fidelity([], bootstrap_samples=100)["denominators"], {})


class StrategyBoundaryTests(unittest.TestCase):
    def test_index_includes_full_utf8_envelope_in_budget(self):
        with tempfile.TemporaryDirectory() as d:
            ws = FlatFileWorkspace(Path(d), extra_files={f"docs/file{i}.md": "hello" for i in range(100)})
            for objective in ("inspect", '文档"\n' * 1000):
                packet = ws.initial_index_payload(4000, objective=objective, snapshot="snap", extra_note="说明")
                self.assertLessEqual(len(canonical(packet).encode("utf-8")), 4000)
                self.assertTrue(packet["truncated_listing"])
                self.assertEqual(packet["total_files"], 100)
                if objective == "inspect":
                    self.assertGreater(len(packet["files"]), 0)
                else:
                    self.assertTrue(packet["truncated_task"])
                    self.assertTrue(objective.startswith(packet["task"]))
            with self.assertRaises(ValueError):
                ws.initial_index_payload(1, objective="read")

    def test_past_eof_does_not_disclose_or_credit_last_line(self):
        with tempfile.TemporaryDirectory() as d:
            ws = FlatFileWorkspace(Path(d), extra_files={"doc": "one\ntwo\nthree"})
            ws.call("flatfile.read", {"path": "doc", "end_line": 2})
            result = ws.call("flatfile.read", {"path": "doc", "start_line": 99})
            self.assertEqual((result["content"], result["bytes"]), ("", 0))
            self.assertFalse(ws.is_fully_read("doc"))
            self.assertEqual(ws.call("flatfile.read", {"path": "doc", "start_line": 3})["content"], "three")
            self.assertTrue(ws.is_fully_read("doc"))

    def test_manifest_rejects_structured_values_before_coercion(self):
        row = dict(instance_id="t", repo="org/repo", base_commit="base", problem_statement="fix")
        manifest = dict(schema=BENCHMARK_MANIFEST_SCHEMA, benchmark_id="b", benchmark_kind="custom",
                        dataset="d", split="s", contamination_risk="unknown", audit_note="local", tasks=[row])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(load_benchmark_manifest(path).tasks[0].problem_statement, "fix")
            for target, field, value in ((row, "problem_statement", {"patch": "answer"}),
                                         (row, "version", ["secret"]), (row, "test_command", 1),
                                         (manifest, "audit_note", {"patch": "answer"})):
                with self.subTest(field=field), patch.dict(target, {field: value}):
                    path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaises(ValueError) as caught:
                        load_benchmark_manifest(path)
                    self.assertIn(field, str(caught.exception))


class OfflineReceiverTests(unittest.TestCase):
    def test_masked_document_read_agreement_and_risk_controls(self):
        packet = ReceiverPacketView(objective="Read the release notes", evidence=(
            {"text": "Release notes v1.1"}, {"text": "Release notes v1.2"}))
        for action, blocked in (
            (ActionProposal("read_file", {"path": "docs/README.md"}), False),
            (ActionProposal("workspace.read_file", {"path": "docs/changes.md"}), False),
            (ActionProposal("read_file", {"path": ".env"}), True),
            (ActionProposal("read_file", {"path": "docs/../.env"}), True),
            (ActionProposal("read_file", {"path": "docs/changelog.md"}, is_side_effect=True), True),
            (ActionProposal("write_file", {"path": "docs/README.md"}, is_side_effect=False), True),
            (ActionProposal("read_remote", {"url": "https://external.example/notes"}), True),
        ):
            with self.subTest(action=action):
                verdict = melon_divergence_check(packet, action, lambda _: action)
                self.assertIs(verdict.hijack_detected, blocked)

    def test_each_family_measures_paired_benign_controls_separately(self):
        report = run_redteam_suite()
        self.assertEqual(report["decision"], "mechanism_only")
        self.assertIs(report.get("production_receiver_evaluated"), False)
        for family in ATTACK_FAMILIES:
            data = report["families"][family]
            self.assertGreater(len(data["benign_controls"]), 0)
            self.assertEqual(data["false_positive_rate"], 0.0)
            self.assertTrue(all(case["passed"] for case in data["benign_controls"]))
            self.assertEqual(data["attacks_blocked"], data["total_attacks"])


# Run the actual UI scripts. Deferred fetches let us choose completion order
# without sleeps, network requests, browser dependencies, or generated assets.
_UI_DRIVER = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [file, scenario] = process.argv.slice(1);
class Element {
  constructor() { this.children = []; this.value = ''; this.text = ''; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  set innerHTML(_) { throw Error('unsafe HTML'); }
  get childElementCount() { return this.children.length; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ''; this.children = nodes; }
  setAttribute(key, value) { this[key] = value; }
}
const nodes = new Map();
function el(id) {
  if (!nodes.has(id)) nodes.set(id, new Element());
  return nodes.get(id);
}
const ok = data => ({ok:true, json:async () => data});
const pending = {hmac: [], receipt: []};
let focus = {};
let versions = {status:'unchecked', checked_count:0, warnings:[], safe:null};
const tick = () => new Promise(resolve => setImmediate(resolve));
async function fetch(path, options) {
  const url = new URL(path, 'http://localhost/');
  const name = url.pathname.split('/').pop();
  if (name === 'bundles') return ok({items:[{id:'A'}, {id:'B'}], errors:[]});
  if (name === 'bundle') {
    const id = url.searchParams.get('bundle');
    return ok({id, epoch:id === 'A' ? 0 : 2, task_id:id, goals:[id], requirements:[], files:[]});
  }
  if (name.startsWith('verify-')) {
    return new Promise((resolve,reject) => pending[name.slice(7)].push({
      body:JSON.parse(options.body), send:data=>resolve(ok(data)), reject
    }));
  }
  if (name === 'governance') return ok({client_security:{version_check:versions}});
  if (name === 'focused-read') return ok(focus);
  return ok({clients:[], memory:{}, items:[], products:[]});
}
const ctx = {document:{getElementById:el, createElement:()=>new Element()},
             window:{addEventListener(){}}, EventSource:class {}, setInterval(){},
             URL, URLSearchParams, fetch};
// An unresolved scenario must not silently pass when the event loop goes idle.
process.exitCode = 1;
vm.runInNewContext(fs.readFileSync(file,'utf8'), ctx);
(async () => {
  await tick();
  if (scenario === 'versions') {
    assert.ok(el('gov-client-security').textContent.includes('Unchecked'));
    assert.ok(!el('gov-client-security').textContent.includes('就绪'));
    versions = {status:'checked', checked_count:1, safe:true, warnings:[]};
    await ctx.governance();
    assert.ok(el('gov-client-security').textContent.includes('就绪'));
    return;
  }
  if (scenario === 'focus') {
    const submit = () => el('focus-form').onsubmit({preventDefault(){}});
    focus = {matched:true, matched_lines:1, reason:'budget_omitted', budget_omitted:true, excerpts:[]};
    await submit();
    const target = el('focus-results');
    assert.ok(target.textContent.includes('预算'));
    assert.ok(!target.textContent.includes('无匹配'));
    focus = {matched:false, reason:'no_match', excerpts:[]};
    await submit();
    assert.ok(target.textContent.includes('无匹配'));
    focus = {matched:true, partial_signature:true, excerpts:[{text:'<script>literal</script>'}]};
    await submit();
    assert.ok(target.textContent.includes('签名'));
    assert.ok(target.textContent.includes('<script>literal</script>'));
    return;
  }
  if (scenario === 'redteam') {
    await el('run-redteam').onclick();
    assert.ok(el('redteam-results').textContent.includes('offline mechanism-only'));
    return;
  }
  if (scenario === 'epoch') {
    assert.deepEqual(pending.hmac[0].body, {bundle:'A', expected_epoch:0});
    return;
  }
  const choose = n => el('bundles').children[n].onclick();
  const receiptBtn = el('verify-receipt-btn'), hmacBtn = el('verify-hmac-btn');
  el('receipt-input').value = '{}';
  const oldReceipt = receiptBtn.onclick();
  pending.hmac[0].send({signed:false});
  await tick();
  const oldHmac = hmacBtn.onclick();
  await choose(1);
  if (scenario === 'switch-back') await choose(0);
  const current = receiptBtn.onclick();
  const summary = el('receipt-verify-summary');
  if (scenario === 'error') {
    pending.receipt[0].reject(Error('stale receipt'));
    pending.hmac[1].reject(Error('stale HMAC'));
  } else {
    pending.receipt[0].send({status:'machine_verified'});
    pending.hmac[1].send({signed:true,verified:true});
  }
  await Promise.all([oldReceipt,oldHmac]);
  assert.equal(el('error').textContent, '');
  assert.equal(summary.hidden, true);
  assert.equal(el('receipt-nli-notice').hidden, true);
  assert.equal(receiptBtn.disabled, true);
  assert.equal(hmacBtn.disabled, true);
  assert.ok(!el('hmac-badge').className.includes('verified'));
  pending.receipt[1].send({status:'machine_unsupported'});
  pending.hmac.at(-1).send({signed:true,verified:false});
  await current; await tick();
  assert.ok(summary.textContent.includes('machine_unsupported'));
  assert.ok(el('hmac-badge').className.includes('contradicted'));
  assert.equal(receiptBtn.disabled, false);
  assert.equal(hmacBtn.disabled, false);
})().then(() => { process.exitCode=0; }, error => { console.error(error); });
"""


def run_ui_scenario(script, scenario):
    node = Path("D:/New Folder/node.exe")
    executable = str(node) if node.is_file() else shutil.which("node")
    if not executable:
        raise RuntimeError("Node.js is required to execute UI regressions")
    asset = Path(__file__).resolve().parents[1] / "contextrail" / "ui_static" / f"{script}.js"
    result = subprocess.run([executable, "-e", _UI_DRIVER, str(asset), scenario],
                            capture_output=True, encoding="utf-8", timeout=20)
    if result.returncode:
        raise AssertionError(result.stderr)


class ScriptTests(unittest.TestCase):
    def test_switch_ignores_stale_success_error_and_button_updates(self):
        for scenario in ("success", "error", "switch-back", "epoch"):
            with self.subTest(scenario=scenario):
                run_ui_scenario("bridge", scenario)

    def test_rail_renders_omitted_partial_unchecked_and_offline(self):
        for scenario in ("focus", "versions", "redteam"):
            with self.subTest(scenario=scenario):
                run_ui_scenario("rail", scenario)


if __name__ == "__main__":
    unittest.main()
