"""Consumer-boundary tests for E3 statistical rigor and switching.py unknown-metric preservation."""

from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
import tempfile
import unittest

from contextrail.evaluation.agent import RunResult, summarize_comparison
from contextrail.evaluation.models import ModelReply, ModelRequestError, ModelUsage
from contextrail.evaluation.stats import (
    PairedObservation,
    clustered_paired_bootstrap,
    mcnemar_paired_test,
    noninferiority_test,
    per_task_paired_summary,
    power_analysis,
)
from contextrail.evaluation.switching import ModelProfile, SwitchingApiAgent, run_switch_suite
from contextrail.evaluation.tasks import STRESS_TASKS


class EvaluationStatisticalRigorTests(unittest.TestCase):
    def test_clustered_bootstrap_resamples_clusters_and_captures_se_inflation(self):
        # 10 task clusters, each with 9 identically correlated probes (90 pairs total):
        # 6 clusters where treatment wins (+1) and 4 clusters where baseline wins (-1).
        # Unclustered SE pretends all 90 rows are independent; clustered SE must be
        # ~sqrt(9) = 3x larger because observations within a task share fate.
        observations: list[PairedObservation] = []
        for cluster_idx in range(10):
            treatment_wins = cluster_idx < 6
            for probe_idx in range(9):
                observations.append(
                    PairedObservation(
                        task_id=f"T{cluster_idx:02d}",
                        cluster_id=f"T{cluster_idx:02d}",
                        attempt=probe_idx + 1,
                        baseline_success=not treatment_wins,
                        treatment_success=treatment_wins,
                    )
                )

        result = clustered_paired_bootstrap(observations, samples=2_000, confidence=0.95, seed=0)
        self.assertEqual(result["n_pairs"], 90)
        self.assertEqual(result["n_clusters"], 10)
        self.assertEqual(result["resampling_unit"], "cluster")
        self.assertAlmostEqual(result["point_estimate"], 0.2, places=6)
        # Clustered SE must exceed unclustered SE by ~3x (sqrt(9) with finite-sample factor).
        self.assertGreater(result["clustered_se"], result["unclustered_se"] * 2.7)
        self.assertGreater(result["se_inflation_factor"], 2.7)
        # Bootstrap SE from resampling clusters must track clustered SE, NOT tiny unclustered SE.
        self.assertGreater(result["bootstrap_se"], result["unclustered_se"] * 2.2)
        self.assertLess(result["ci_lower"], 0.0)
        self.assertGreater(result["ci_upper"], 0.4)

    def test_clustered_bootstrap_handles_empty_observations_without_coercing_to_zero(self):
        result = clustered_paired_bootstrap([], samples=500)
        self.assertEqual(result["n_pairs"], 0)
        self.assertEqual(result["n_clusters"], 0)
        self.assertIsNone(result["point_estimate"])
        self.assertIsNone(result["ci"])
        self.assertIsNone(result["ci_lower"])
        self.assertIsNone(result["ci_upper"])
        self.assertIsNone(result["clustered_se"])
        self.assertIsNone(result["unclustered_se"])

    def test_mcnemar_exact_and_continuity_corrected_match_closed_form(self):
        # 20 pairs: 8 both_pass, 1 baseline_only (b=1), 9 treatment_only (c=9), 2 both_fail.
        # Discordant n_d = 10, k = min(1, 9) = 1.
        # Exact two-sided p = 2 * (C(10,0) + C(10,1)) / 2^10 = 22 / 1024 = 0.021484375.
        # Continuity-corrected chi2 = (|1 - 9| - 1)^2 / 10 = 49 / 10 = 4.9.
        # Asymptotic p = erfc(sqrt(4.9 / 2)).
        obs = (
            [PairedObservation(f"bp-{i}", True, True) for i in range(8)]
            + [PairedObservation("bo-0", True, False)]
            + [PairedObservation(f"to-{i}", False, True) for i in range(9)]
            + [PairedObservation(f"bf-{i}", False, False) for i in range(2)]
        )
        mc = mcnemar_paired_test(obs)
        self.assertEqual(mc["n_pairs"], 20)
        self.assertEqual(mc["both_pass"], 8)
        self.assertEqual(mc["baseline_only"], 1)
        self.assertEqual(mc["treatment_only"], 9)
        self.assertEqual(mc["both_fail"], 2)
        self.assertEqual(mc["discordant_pairs"], 10)
        self.assertAlmostEqual(mc["exact_p_value"], 22.0 / 1024.0, places=9)
        self.assertAlmostEqual(mc["continuity_corrected_chi2"], 4.9, places=9)
        self.assertAlmostEqual(mc["continuity_corrected_p_value"], math.erfc(math.sqrt(4.9 / 2.0)), places=9)

        # Zero discordant pairs -> exact_p = 1.0, chi2 = 0.0.
        tied = mcnemar_paired_test([PairedObservation("t1", True, True), PairedObservation("t2", False, False)])
        self.assertEqual(tied["discordant_pairs"], 0)
        self.assertEqual(tied["exact_p_value"], 1.0)
        self.assertEqual(tied["continuity_corrected_chi2"], 0.0)
        self.assertEqual(tied["continuity_corrected_p_value"], 1.0)

        # Empty -> None (not 0 or 1).
        empty = mcnemar_paired_test([])
        self.assertIsNone(empty["exact_p_value"])
        self.assertIsNone(empty["continuity_corrected_chi2"])

    def test_noninferiority_decision_respects_margin_and_preserves_mechanism_only(self):
        # 50 tasks: 49 both pass, 1 baseline-only regression (-0.02 point diff, lower CI < -0.02).
        obs = [PairedObservation(f"t-{i}", True, True) for i in range(49)] + [
            PairedObservation("t-49", True, False)
        ]
        strict = noninferiority_test(obs, margin=0.02, evidence_kind="provider_api", samples=1_000)
        self.assertFalse(strict["bootstrap_noninferior"])
        self.assertEqual(strict["verdict"], "inconclusive_or_inferior")
        self.assertFalse(strict["mechanism_only"])

        # Same data with generous margin 0.10 -> lower CI (~ -0.06) >= -0.10 -> noninferior.
        relaxed = noninferiority_test(obs, margin=0.10, evidence_kind="provider_api", samples=1_000)
        self.assertTrue(relaxed["bootstrap_noninferior"])
        self.assertEqual(relaxed["verdict"], "noninferior")

        # Fixture evidence ALWAYS stays mechanism_only even when bootstrap passes!
        fixture = noninferiority_test(obs, margin=0.10, evidence_kind="fixture", samples=1_000)
        self.assertEqual(fixture["verdict"], "mechanism_only")
        self.assertTrue(fixture["mechanism_only"])

    def test_power_analysis_math_is_monotone_and_flags_underpowered_small_n(self):
        small = power_analysis(n_paired_tasks=12, target_margin=0.02, alpha=0.05, power=0.80)
        medium = power_analysis(n_paired_tasks=100, target_margin=0.02, alpha=0.05, power=0.80)
        large = power_analysis(n_paired_tasks=5_000, target_margin=0.02, alpha=0.05, power=0.80)

        # Verify textbook two-sided alpha=0.05, 80% power, sd=0.5 (discordant_rate=0.25):
        # (1.959964 + 0.841621) * 0.5 / sqrt(12) ~= 0.4044
        self.assertAlmostEqual(small["mde"], 0.40437, places=3)
        self.assertGreater(small["mde"], medium["mde"])
        self.assertGreater(medium["mde"], large["mde"])
        self.assertLess(large["mde"], 0.02)
        self.assertEqual(small["required_n_for_margin"], 4906)
        self.assertFalse(small["adequately_powered"])
        self.assertTrue(large["adequately_powered"])
        self.assertTrue(small["small_n_warning"])
        self.assertIsNone(large["small_n_warning"])

        # Zero tasks returns None for MDE and achieved power, never 0.
        zero = power_analysis(n_paired_tasks=0, target_margin=0.02)
        self.assertIsNone(zero["mde"])
        self.assertIsNone(zero["achieved_power_at_margin"])
        self.assertFalse(zero["adequately_powered"])

    def test_per_task_summary_and_summarize_comparison_expose_full_stats_and_power(self):
        rows: list[RunResult] = []
        for idx in range(12):
            task_id = f"T{idx:02d}"
            for attempt in (1, 2):
                a = RunResult(
                    task_id, "A", True, "ok", True, True, True,
                    1000, 10, 0, 0, True, 0.01, 100, 0, 1000, "", (), attempt=attempt,
                )
                c = replace(a, strategy="C", input_tokens=700, estimated_cost_usd=0.007)
                rows.extend((a, c))

        comparison = summarize_comparison(rows, evidence_kind="fixture", min_paired_runs=12, bootstrap_samples=400)
        self.assertEqual(comparison["decision"], "mechanism_only")
        self.assertEqual(comparison["clustered_bootstrap"]["n_clusters"], 12)
        self.assertEqual(comparison["clustered_bootstrap"]["n_pairs"], 24)
        self.assertEqual(comparison["clustered_bootstrap"]["resampling_unit"], "cluster")
        self.assertIn("exact_p_value", comparison["mcnemar"])
        self.assertIn("continuity_corrected_chi2", comparison["mcnemar"])
        self.assertEqual(comparison["noninferiority"]["verdict"], "mechanism_only")
        # Power analysis must use unique task clusters (12), NOT inflated 24 paired attempts!
        self.assertEqual(comparison["power_analysis"]["n_paired_tasks"], 12)
        self.assertFalse(comparison["power_analysis"]["adequately_powered"])
        self.assertEqual(len(comparison["per_task"]), 12)
        per_task = per_task_paired_summary(
            [PairedObservation(f"T{i:02d}", True, True, attempt=a) for i in range(3) for a in (1, 2)]
        )
        self.assertEqual(len(per_task), 3)
        self.assertEqual(per_task[0]["pairs"], 2)

        # Explicit cluster_id groups multiple distinct probe task_ids into one cluster.
        clustered_rows: list[RunResult] = []
        for cid in range(4):
            for probe in range(3):
                a = RunResult(
                    f"C{cid}-P{probe}", "A", cid >= 2, "ok", True, True, True,
                    500, 10, 0, 0, True, 0.01, 50, 0, 500, "", (), cluster_id=f"cluster-{cid}",
                )
                c = replace(a, strategy="C", success=cid < 2, input_tokens=400)
                clustered_rows.extend((a, c))
        clustered_comp = summarize_comparison(clustered_rows, evidence_kind="provider_api", min_paired_runs=1, bootstrap_samples=400)
        self.assertEqual(clustered_comp["clustered_bootstrap"]["n_pairs"], 12)
        self.assertEqual(clustered_comp["clustered_bootstrap"]["n_clusters"], 4)
        self.assertEqual(clustered_comp["power_analysis"]["n_paired_tasks"], 4)


class SwitchingMissingMetricsAuditTests(unittest.TestCase):
    def test_switching_preserves_none_across_results_json_jsonl_and_markdown(self):
        class MissingMetricsClient:
            provider = None  # Even missing provider attribute value must not crash or coerce usage!

            def __init__(self, usage: ModelUsage, *, latency_ms: int | None = None, ttft_ms: int | None = None):
                self.usage = usage
                self.latency_ms = latency_ms
                self.ttft_ms = ttft_ms

            def complete(self, _messages, _tools):
                return ModelReply(
                    "COMPATIBILITY=legacy-v1",
                    usage=self.usage,
                    latency_ms=self.latency_ms,
                    ttft_ms=self.ttft_ms,
                    retries=None,
                )

        profiles = {
            "A": ModelProfile("A", "m-a", MissingMetricsClient(ModelUsage(None, None, None, None))),
            "B": ModelProfile("B", "m-b", MissingMetricsClient(ModelUsage(20, 5, None, None), latency_ms=12, ttft_ms=None)),
        }
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            results = run_switch_suite(SwitchingApiAgent(profiles), STRESS_TASKS[:1], out, trajectories=("A->B", "A->B-failover"))
            ab = next(r for r in results if r.trajectory == "A->B")
            failover = next(r for r in results if r.trajectory == "A->B-failover")

            # A->B had None on profile A -> totals must remain None, never 0!
            self.assertIsNone(ab.input_tokens)
            self.assertIsNone(ab.output_tokens)
            self.assertIsNone(ab.cached_input_tokens)
            self.assertIsNone(ab.cache_write_tokens)
            self.assertIsNone(ab.cache_read_ratio)
            self.assertFalse(ab.usage_complete)

            # A->B-failover skipped A and only called B (which had None cached/write tokens)
            self.assertEqual(failover.input_tokens, 20)
            self.assertEqual(failover.output_tokens, 5)
            self.assertIsNone(failover.cached_input_tokens)
            self.assertIsNone(failover.cache_write_tokens)
            self.assertIsNone(failover.cache_read_ratio)
            self.assertTrue(failover.usage_complete)

            latency = json.loads((out / "switch-latency.json").read_text(encoding="utf-8"))
            self.assertIsNone(latency["A->B"]["usage"]["input_tokens"])
            self.assertIsNone(latency["A->B"]["usage"]["cached_input_tokens"])
            self.assertIsNone(latency["A->B"]["usage"]["cache_read_ratio"])
            self.assertIsNone(latency["A->B"]["requests_by_cache"]["unknown"]["ttft_ms"]["p50"])
            self.assertEqual(latency["A->B"]["requests_by_cache"]["unknown"]["latency_ms"]["n"], 1)

            report = (out / "switch-report.md").read_text(encoding="utf-8")
            self.assertIn("unknown", report)

            usage_lines = (out / "switches" / "A-B" / STRESS_TASKS[0].id / "usage.jsonl").read_text(encoding="utf-8").splitlines()
            first_record = json.loads(usage_lines[0])
            self.assertIsNone(first_record["input_units"])
            self.assertIsNone(first_record["cached_input_units"])
            self.assertIsNone(first_record["ttft_ms"])
            self.assertIsNone(first_record["latency_ms"])
            self.assertIsNone(first_record["retries"])

    def test_switching_failed_request_preserves_none_usage_and_fails_cleanly(self):
        class FailingClient:
            provider = "test-api"

            def __init__(self, prefix: str):
                self.prefix = prefix
                self.calls = 0

            def complete(self, _messages, _tools):
                self.calls += 1
                raise ModelRequestError("http_503", ModelReply("", request_id=f"{self.prefix}-err-{self.calls}", latency_ms=15, retries=0))

        profiles = {
            "A": ModelProfile("A", "m-a", FailingClient("a")),
            "B": ModelProfile("B", "m-b", FailingClient("b")),
        }
        result = SwitchingApiAgent(profiles).run(STRESS_TASKS[0], "A->B")
        self.assertFalse(result.success)
        self.assertIsNone(result.input_tokens)
        self.assertIsNone(result.output_tokens)
        self.assertIsNone(result.cached_input_tokens)
        self.assertIsNone(result.cache_write_tokens)
        self.assertIsNone(result.cache_read_ratio)
        self.assertFalse(result.usage_complete)


if __name__ == "__main__":
    unittest.main()
