"""Consumer-boundary tests for E4 Strategy D (flat-file + grep) and hard stress scenarios."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from contextrail.evaluation import (
    ALL_TASKS,
    DISTRACTOR_TASKS,
    EXTENDED_TASKS,
    HARD_STRESS_TASKS,
    MULTITURN_TASKS,
    PRESSURE_TASKS,
    STRESS_TASKS,
    DeterministicEvidenceModel,
    MinimalApiAgent,
    run_stress_suite,
    summarize_comparison,
)
from contextrail.evaluation.flatfile import FlatFileWorkspace
from contextrail.evaluation.models import ModelReply, ModelUsage, ToolCall
from contextrail.evaluation.tasks import Evidence


class StrategyDFlatFileBaselineTests(unittest.TestCase):
    def test_flatfile_workspace_lists_greps_reads_and_blocks_path_escape(self):
        with tempfile.TemporaryDirectory() as folder:
            ws = FlatFileWorkspace(
                Path(folder),
                (
                    Evidence("policy", "OLD_POLICY=v1\nline two", revision=1),
                    Evidence("policy", "AUTHORITATIVE FACT: NEW_POLICY=v2\nsecond line\nthird line", fact="NEW_POLICY=v2", revision=2),
                    Evidence("notes", "unrelated notes mentioning NEW_POLICY draft", revision=1),
                ),
            )
            listing = ws.call("flatfile.list", {})
            paths = [entry["path"] for entry in listing["files"]]
            self.assertIn("evidence/policy.txt", paths)
            self.assertIn("archive/policy.r1.txt", paths)
            self.assertIn("evidence/notes.txt", paths)

            grep_hit = ws.call("flatfile.grep", {"pattern": "NEW_POLICY"})
            hit_paths = {m["path"] for m in grep_hit["matches"]}
            self.assertEqual(hit_paths, {"evidence/policy.txt", "evidence/notes.txt"})

            regex_hit = ws.call("flatfile.grep", {"pattern": r"NEW_POLICY=v\d+", "regex": True, "context_lines": 1})
            self.assertEqual(len(regex_hit["matches"]), 1)
            self.assertEqual(regex_hit["matches"][0]["path"], "evidence/policy.txt")
            self.assertEqual(regex_hit["matches"][0]["after"], ["second line"])

            read_part1 = ws.call("flatfile.read", {"path": "evidence/policy.txt", "start_line": 1, "end_line": 2})
            self.assertEqual(read_part1["start_line"], 1)
            self.assertEqual(read_part1["end_line"], 2)
            self.assertFalse(ws.is_fully_read("evidence/policy.txt"))
            ws.call("flatfile.read", {"path": "evidence/policy.txt", "start_line": 3, "end_line": 3})
            self.assertTrue(ws.is_fully_read("evidence/policy.txt"))
            self.assertEqual(ws.ref_for_path("evidence/policy.txt").revision, 2)
            self.assertEqual(ws.ref_for_path("archive/policy.r1.txt").revision, 1)

            with self.assertRaises(ValueError):
                ws.call("flatfile.read", {"path": "../escape.txt"})

    def test_strategy_d_executes_flatfile_grep_and_read_on_pressure_tasks_and_saves_tokens_vs_a(self):
        agent = MinimalApiAgent(DeterministicEvidenceModel(PRESSURE_TASKS), context_budget=4_000)
        results = [agent.run(task, strategy) for task in PRESSURE_TASKS for strategy in ("A", "B", "C", "D")]
        by_strategy = {s: [r for r in results if r.strategy == s] for s in ("A", "B", "C", "D")}
        self.assertTrue(all(r.success for r in by_strategy["A"]))
        self.assertTrue(all(not r.success for r in by_strategy["B"]))
        self.assertTrue(all(r.success for r in by_strategy["C"]))
        self.assertTrue(all(r.success for r in by_strategy["D"]))

        # Strategy D must actually execute flatfile.grep and flatfile.read tool calls.
        for run in by_strategy["D"]:
            tools_used = [event.details.get("name") for event in run.trace if event.event == "tool.result"]
            self.assertIn("flatfile.grep", tools_used)
            self.assertIn("flatfile.read", tools_used)
            self.assertGreater(run.tool_calls, 0)

        # Strategy D is a genuinely strong baseline: on haystack tasks it also beats full-history A on input tokens.
        self.assertLess(
            sum(r.input_tokens for r in by_strategy["D"]),
            sum(r.input_tokens for r in by_strategy["A"]),
        )

        # summarize_comparison exposes both C_vs_A and C_vs_D pairwise stats.
        comparison = summarize_comparison(results, evidence_kind="fixture", min_paired_runs=1, bootstrap_samples=200)
        self.assertEqual(comparison["decision"], "mechanism_only")
        self.assertIn("C_vs_A", comparison["pairwise_comparisons"])
        self.assertIn("C_vs_D", comparison["pairwise_comparisons"])
        self.assertEqual(comparison["pairwise_comparisons"]["C_vs_D"]["baseline"], "D")
        self.assertEqual(comparison["pairwise_comparisons"]["C_vs_D"]["treatment"], "C")
        self.assertEqual(comparison["pairwise_comparisons"]["C_vs_D"]["decision"], "mechanism_only")

    def test_strategy_d_rejects_wrong_revision_archive_reads(self):
        task = next(item for item in STRESS_TASKS if item.id == "X03")

        class ReadsArchivedRevision:
            def __init__(self):
                self.calls = 0

            def complete(self, _messages, _tools):
                self.calls += 1
                if self.calls == 1:
                    return ModelReply("", (ToolCall("r1", "flatfile.read", {"path": "archive/evidence-1.r1.txt"}),))
                return ModelReply("API_REVISION=v2")

        result = MinimalApiAgent(ReadsArchivedRevision()).run(task, "D")
        self.assertEqual(result.wrong_revision_reads, 1)
        self.assertFalse(result.success)


class HardStressScenariosTests(unittest.TestCase):
    def test_distractor_and_multiturn_catalog_invariants(self):
        self.assertGreaterEqual(len(DISTRACTOR_TASKS), 4)
        self.assertGreaterEqual(len(MULTITURN_TASKS), 4)
        self.assertEqual(HARD_STRESS_TASKS, DISTRACTOR_TASKS + MULTITURN_TASKS)
        self.assertEqual(EXTENDED_TASKS, ALL_TASKS + HARD_STRESS_TASKS)
        self.assertEqual(len({t.id for t in EXTENDED_TASKS}), len(EXTENDED_TASKS))
        self.assertTrue(all(t.tier == "distractor" for t in DISTRACTOR_TASKS))
        self.assertTrue(all(t.tier == "multiturn" for t in MULTITURN_TASKS))

        # Every distractor task must have high-overlap same-topic distractors containing target key names.
        for task in DISTRACTOR_TASKS:
            distractors = [ev for ev in task.evidence if ev.fact is None and ev.name not in {"charter", "recent-log"}]
            self.assertGreaterEqual(len(distractors), 3, f"{task.id} needs >=3 same-topic distractors")
            target_keys = [fact.split("=", 1)[0].strip() for fact in task.expected_facts]
            distractor_blob = "\n".join(ev.text for ev in distractors)
            for key in target_keys:
                self.assertIn(key, distractor_blob, f"{task.id} distractors must overlap on key {key}")
            for fact in task.expected_facts:
                self.assertNotIn(fact, distractor_blob, f"{task.id} distractors must not leak authoritative {fact}")

        # Every multi-turn task must have >=3 sharded turns AND a superseding revision >= 2 alongside unaffected rev-1 facts.
        for task in MULTITURN_TASKS:
            self.assertGreaterEqual(len(task.turn_shards), 3, f"{task.id} needs >=3 sharded turns")
            self.assertTrue(any(ev.revision >= 2 and ev.fact is not None for ev in task.evidence), f"{task.id} needs latest correction rev>=2")
            self.assertTrue(any(ev.revision == 1 and ev.fact is not None for ev in task.evidence), f"{task.id} needs unaffected rev-1 constraint")

    def test_hard_stress_suite_runs_a_b_c_d_and_enforces_latest_correction_and_distractor_filtering(self):
        agent = MinimalApiAgent(DeterministicEvidenceModel(HARD_STRESS_TASKS), context_budget=4_000)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "hard-run"
            results = run_stress_suite(
                agent,
                HARD_STRESS_TASKS,
                out,
                strategies=("A", "B", "C", "D"),
                evidence_kind="fixture",
            )
            by_strategy = {s: [r for r in results if r.strategy == s] for s in ("A", "B", "C", "D")}
            self.assertTrue(all(r.success for r in by_strategy["A"]))
            self.assertTrue(all(not r.success for r in by_strategy["B"]))
            self.assertTrue(all(r.success for r in by_strategy["C"]))
            self.assertTrue(all(r.success for r in by_strategy["D"]))

            # On same-topic distractors, C must save tokens vs full-history A.
            dist_a = [r for r in by_strategy["A"] if r.tier == "distractor"]
            dist_c = [r for r in by_strategy["C"] if r.tier == "distractor"]
            self.assertLess(sum(r.input_tokens for r in dist_c), sum(r.input_tokens for r in dist_a))

            # On multi-turn tasks, trace records sharded turn delivery.
            mt_c = [r for r in by_strategy["C"] if r.tier == "multiturn"]
            self.assertTrue(all(any(e.event == "multiturn.shards" for e in r.trace) for r in mt_c))

            report_text = (out / "report.md").read_text(encoding="utf-8")
            self.assertIn("| D |", report_text)
            self.assertIn("C vs D", report_text)
            self.assertIn("Power analysis", report_text)
            self.assertIn("mechanism_only", report_text)

    def test_cli_stress_fixture_smoke_outputs_abcd_clustered_ci_power_and_mechanism_only(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "smoke"
            completed = subprocess.run(
                [sys.executable, "-m", "contextrail.evaluation", "stress", "--model", "fixture", "--output", str(out)],
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            comparison = json.loads((out / "comparison.json").read_text(encoding="utf-8"))
            report = (out / "report.md").read_text(encoding="utf-8")
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))

            self.assertEqual(manifest["strategies"], ["A", "B", "C", "D"])
            self.assertEqual(comparison["decision"], "mechanism_only")
            self.assertEqual(comparison["clustered_bootstrap"]["resampling_unit"], "cluster")
            self.assertIn("power_analysis", comparison)
            self.assertIn("mcnemar", comparison)
            self.assertIn("C_vs_D", comparison["pairwise_comparisons"])
            for strategy in ("A", "B", "C", "D"):
                self.assertIn(f"| {strategy} |", report)
            self.assertIn("mechanism_only", report)
            self.assertIn("Power analysis", report)


if __name__ == "__main__":
    unittest.main()
