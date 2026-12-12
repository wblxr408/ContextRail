from dataclasses import replace

from contextrail import ContextTools, Selection
from contextrail.evaluation.agent import MinimalApiAgent, RunResult, summarize_comparison
from contextrail.evaluation.models import ModelReply, ModelUsage
from .common import RailTest


class AuditEvaluation(RailTest):
    def pair(self, success=True):
        a = RunResult("task", "A", success, "", success, success, True,
                      1000, 10, 0, 0, True, 0.1, 100, 0, 1000, "", ())
        return [a, replace(a, strategy="C", input_tokens=750, latency_ms=80, estimated_cost_usd=0.08)]

    def compare(self, rows):
        return summarize_comparison(rows, evidence_kind="provider_api", min_paired_runs=1,
                                    bootstrap_samples=100)

    def test_cannot_claim_savings_when_neither_strategy_works(self):
        rows = [replace(r, task_id=f"case-{i}", attempt=k+1) for i in range(12)
                for k in range(3) for r in self.pair(False)]
        result = self.compare(rows)
        for view in (result, result["per_tier"]["control"]):
            self.assertEqual(view["decision"], "insufficient_successes")
            self.assertFalse(view["quality_noninferior"])

    def test_incomplete_and_duplicate_pairs_cannot_hide_failures(self):
        a, c = self.pair()
        for orphan in [replace(a, attempt=2), replace(c, attempt=2), replace(c, success=False)]:
            report = self.compare([orphan,a,c])
            self.assertEqual(report["decision"], "incomplete_pairs")
            self.assertEqual(report["per_tier"]["control"]["decision"], "incomplete_pairs")

    def test_success_denominator_includes_failed_attempt_cost_and_unknowns(self):
        a,c = self.pair()
        failed = [replace(r, attempt=2) for r in self.pair(False)]
        r = self.compare([a,c,*failed])
        self.assertEqual(r['baseline_cost_per_success_usd'],0.2)
        self.assertEqual(r.get('treatment_tokens_per_success'),1520)
        self.assertEqual(r['treatment_latency_ms']['p95'],80)
        r = self.compare([a, replace(c, output_tokens=None, usage_complete=False, estimated_cost_usd=None)])
        self.assertIsNone(r['treatment_tokens_per_success'])
        self.assertFalse(r['cost_comparable'])

    def test_unmatched_or_unpriced_attempts_cannot_create_savings(self):
        a, c = self.pair()
        for rows in ([a,c,replace(a,attempt=2)],
                     [a,replace(c,task_cost={'attempt_coverage_complete':False})]):
            report = self.compare(rows)
            self.assertIsNone(report['estimated_cost_saved_usd'])
            self.assertIsNone(report['treatment_cost_per_success_usd'])
            self.assertIsNone(report['input_tokens_saved'])
            self.assertIsNone(report['per_tier']['control']['input_tokens_saved'])
            self.assertFalse(report['cost_comparable'])
        self.assertIsNone(self.compare(self.pair(False))['estimated_cost_saved_usd'])
        unpriced = self.compare([a,replace(c,estimated_cost_usd=None)])
        self.assertEqual(unpriced['claim_scope'], 'input_tokens')
        self.assertEqual(unpriced['input_tokens_saved'], 250)
        self.assertFalse(unpriced['cost_comparable'])

    def test_recovery_phase_in_record_matches_usage_ledger(self):
        class Offline:
            def complete(self, *_):
                return ModelReply('done', usage=ModelUsage(120,4), retries=0)
        packet = self.compiler.compile(self.scope, self.snapshot(Selection(self.put())),
                                       self.a.session, budget=5000)
        record, _ = MinimalApiAgent(Offline())._request(
            self.store, self.scope, packet, [{'role':'user','content':'details'}], [],
            run_id='example', task_id=self.scope.task, attempt=1, strategy='C',
            phase='task', previous_inputs=[], cold_followup=True)
        report = ContextTools(self.store,self.scope,self.a.session).call(
            'context.metrics',{'view':'task_cost'})
        self.assertIn(record["phase"],report["requests"]["by_phase"])
        self.assertEqual(record["phase"],'recovery')
        self.assertEqual(record["business_phase"],'task')
