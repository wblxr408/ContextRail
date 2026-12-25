"""Consumer-boundary tests for anti-contamination manifests and interrupt-resume coding harness."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from contextrail.evaluation.interrupt_resume import (
    DeterministicCodingFixtureModel,
    InterruptResumeRunner,
    InterruptResumeTask,
    run_interrupt_resume_suite,
)
from contextrail.evaluation.models import ModelReply, ModelUsage, ToolCall
from contextrail.evaluation.swebench import (
    BENCHMARK_MANIFEST_SCHEMA,
    OPENAI_VERIFIED_AUDIT_NOTE,
    SWE_BENCH_VERIFIED_SUBSET,
    BenchmarkManifest,
    BenchmarkTask,
    SWEbenchTaskInput,
    build_verified_manifest,
    load_benchmark_manifest,
    load_custom_task_manifest,
    load_swebench_pro_public_manifest,
    load_verified_mini_manifest,
    write_benchmark_manifest,
    write_official_task_inputs,
    write_subset_manifest,
)


def _init_git_repo(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    for cmd in (
        ("git", "init"),
        ("git", "config", "user.email", "eval@example.com"),
        ("git", "config", "user.name", "Eval"),
        ("git", "add", "."),
        ("git", "commit", "-m", "base"),
    ):
        subprocess.run(cmd, cwd=root, check=True, capture_output=True)


class AntiContaminationManifestTests(unittest.TestCase):
    def test_verified_subset_and_inputs_include_openai_audit_caveat_and_contamination_risk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subset_path = root / "subset.json"
            write_subset_manifest(subset_path)
            rows = json.loads(subset_path.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 8)
            for row in rows:
                self.assertEqual(row["contamination_risk"], "high")
                self.assertIn("59.4%", row["audit_note"])
                self.assertIn("OpenAI", row["audit_note"])

            inputs = tuple(
                SWEbenchTaskInput(
                    item.instance_id,
                    item.repo,
                    item.base_commit,
                    item.version,
                    f"Issue for {item.instance_id}",
                    sha256(f"Issue for {item.instance_id}".encode("utf-8")).hexdigest(),
                )
                for item in SWE_BENCH_VERIFIED_SUBSET
            )
            inputs_path = root / "inputs.json"
            write_official_task_inputs(inputs_path, inputs)
            saved = json.loads(inputs_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["contamination_risk"], "high")
            self.assertEqual(saved["audit_note"], OPENAI_VERIFIED_AUDIT_NOTE)
            self.assertEqual(saved["provenance"]["contamination_risk"], "high")

            verified_manifest = build_verified_manifest(inputs)
            self.assertEqual(verified_manifest.benchmark_kind, "swebench_verified")
            self.assertEqual(verified_manifest.contamination_risk, "high")
            self.assertEqual(len(verified_manifest.tasks), 8)

    def test_swebench_pro_public_verified_mini_and_custom_manifest_loaders_validate_and_block_gold_leaks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pro_task = BenchmarkTask(
                instance_id="pro__org__repo-101",
                repo="org/repo",
                base_commit="1111111111111111111111111111111111111111",
                problem_statement="Fix boundary condition in streaming parser.",
                language="python",
                difficulty="hard",
                selection_reason="multi-file bug fix",
            )
            pro_manifest = BenchmarkManifest(
                schema=BENCHMARK_MANIFEST_SCHEMA,
                benchmark_id="swebench-pro-public-slice",
                benchmark_kind="swebench_pro_public",
                dataset="ScaleAI/SWE-bench_Pro",
                split="public",
                contamination_risk="low_to_moderate",
                audit_note="Public anti-contamination multi-language split; exclude gold patches.",
                cutoff_date="2025-09-01",
                gold_fields_excluded=("patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"),
                tasks=(pro_task,),
            )
            pro_path = root / "swebench_pro_public.json"
            write_benchmark_manifest(pro_path, pro_manifest)
            loaded_pro = load_swebench_pro_public_manifest(pro_path)
            self.assertEqual(loaded_pro.benchmark_kind, "swebench_pro_public")
            self.assertEqual(loaded_pro.tasks[0].instance_id, "pro__org__repo-101")
            self.assertEqual(loaded_pro.tasks[0].problem_sha256, pro_task.problem_sha256)

            mini_manifest = BenchmarkManifest(
                schema=BENCHMARK_MANIFEST_SCHEMA,
                benchmark_id="verified-mini-50",
                benchmark_kind="verified_mini",
                dataset="SWE-bench/SWE-bench_Verified_Mini",
                split="test",
                contamination_risk="high",
                audit_note=OPENAI_VERIFIED_AUDIT_NOTE,
                cutoff_date=None,
                gold_fields_excluded=("patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"),
                tasks=(pro_task,),
            )
            mini_path = root / "verified_mini.json"
            write_benchmark_manifest(mini_path, mini_manifest)
            self.assertEqual(load_verified_mini_manifest(mini_path).benchmark_kind, "verified_mini")

            custom_manifest = BenchmarkManifest(
                schema=BENCHMARK_MANIFEST_SCHEMA,
                benchmark_id="private-post-cutoff-2026",
                benchmark_kind="custom",
                dataset="local/private-eval",
                split="internal",
                contamination_risk="low",
                audit_note="Author-created post-cutoff private tasks; zero public release prior to eval.",
                cutoff_date="2026-11-01",
                gold_fields_excluded=("patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"),
                tasks=(pro_task,),
            )
            custom_path = root / "custom.json"
            write_benchmark_manifest(custom_path, custom_manifest)
            self.assertEqual(load_custom_task_manifest(custom_path).contamination_risk, "low")

            # Reject leaked gold fields in manifest tasks!
            leaked = json.loads(pro_path.read_text(encoding="utf-8"))
            leaked["tasks"][0]["patch"] = "diff --git a/x b/x"
            leaked_path = root / "leaked.json"
            leaked_path.write_text(json.dumps(leaked), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "gold"):
                load_benchmark_manifest(leaked_path)

            # Reject tampered problem_sha256!
            tampered = json.loads(pro_path.read_text(encoding="utf-8"))
            tampered["tasks"][0]["problem_statement"] = "Altered prompt"
            tampered_path = root / "tampered.json"
            tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "sha256"):
                load_benchmark_manifest(tampered_path)


class InterruptResumeHarnessTests(unittest.TestCase):
    def _sample_task(self) -> InterruptResumeTask:
        return InterruptResumeTask(
            task_id="ir-calc-01",
            objective=(
                "Fix compute_total in app.py so it applies TAX_RATE=0.08 and preserves "
                "ROUNDING_MODE=half-up. Do not break existing negative-input validation. "
                + ("Background architecture note for billing module; " * 30)
            ),
            target_file="app.py",
            expected_content="TAX_RATE = 0.08\nROUNDING_MODE = 'half-up'\n\ndef compute_total(amount):\n    return round(amount * (1 + TAX_RATE), 2)\n",
            initial_files={
                "app.py": "TAX_RATE = 0.05\nROUNDING_MODE = 'floor'\n\ndef compute_total(amount):\n    return round(amount * (1 + TAX_RATE), 2)\n",
                "test_app.py": (
                    "from app import TAX_RATE, ROUNDING_MODE, compute_total\n"
                    "assert TAX_RATE == 0.08\n"
                    "assert ROUNDING_MODE == 'half-up'\n"
                    "assert compute_total(100) == 108.0\n"
                    "print('VERIFY_OK')\n"
                ),
            },
            verify_command="python test_app.py",
            resume_note="Session interrupted mid-task; resume cleanly and finish updating app.py.",
        )

    def test_interrupt_resume_runs_a_b_c_d_with_cross_model_handoff_offline(self):
        task = self._sample_task()
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "ir-run"
            results = run_interrupt_resume_suite(
                tasks=(task,),
                phase1_model_factory=lambda: DeterministicCodingFixtureModel(model_name="fixture-alpha"),
                resume_model_factory=lambda: DeterministicCodingFixtureModel(model_name="fixture-beta"),
                strategies=("A", "B", "C", "D"),
                output=out,
                interrupt_after_turns=1,
                evidence_kind="fixture",
            )
            by_strategy = {r.strategy: r for r in results}
            self.assertEqual(set(by_strategy), {"A", "B", "C", "D"})
            for strategy, res in by_strategy.items():
                self.assertTrue(res.cross_model_handoff)
                self.assertEqual(res.phase1_model, "fixture-alpha")
                self.assertEqual(res.phase2_model, "fixture-beta")
                self.assertEqual(res.phase1_turns, 1)
                self.assertGreaterEqual(res.phase2_turns, 1)
                self.assertEqual(res.evidence_kind, "fixture")

            # A, C, and D preserve the early spec across interruption and pass verification.
            for strong in ("A", "C", "D"):
                self.assertTrue(by_strategy[strong].success, f"Strategy {strong} failed")
                self.assertTrue(by_strategy[strong].verification_passed)
                self.assertIn("+TAX_RATE = 0.08", by_strategy[strong].patch)

            # Strategy B truncates the early spec across interruption and fails.
            self.assertFalse(by_strategy["B"].success)

            # Only C uses ContextRail receipt/epoch handoff protocol.
            self.assertTrue(by_strategy["C"].handoff_receipt_verified)
            self.assertEqual(by_strategy["C"].handoff_epoch, 1)
            self.assertIsNone(by_strategy["A"].handoff_receipt_verified)
            self.assertIsNone(by_strategy["D"].handoff_receipt_verified)

            # Strategy D genuinely uses flatfile tools across the resume boundary.
            d_tool_names = [e.details.get("name") for e in by_strategy["D"].trace if e.event == "tool.result"]
            self.assertTrue(any(name and name.startswith("flatfile.") for name in d_tool_names))

            summary = json.loads((out / "interrupt-resume-summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["decision"], "mechanism_only")
            self.assertTrue((out / "interrupt-resume-report.md").is_file())

    def test_interrupt_resume_preserves_none_usage_from_custom_api_client(self):
        class UnknownUsageCodingModel:
            model = "custom-api"
            provider = "custom-provider"

            def __init__(self, phase: int):
                self.phase = phase
                self.calls = 0

            def complete(self, _messages, _tools):
                self.calls += 1
                if self.phase == 1:
                    return ModelReply(
                        "",
                        (ToolCall("r1", "workspace.read_file", {"path": "app.py"}),),
                        ModelUsage(None, None, None, None),
                        "p1-1",
                        5,
                    )
                if self.calls == 1:
                    return ModelReply(
                        "",
                        (ToolCall("w1", "workspace.write_file", {"path": "app.py", "content": "TAX_RATE = 0.08\nROUNDING_MODE = 'half-up'\ndef compute_total(a):\n    return round(a * 1.08, 2)\n"}),),
                        ModelUsage(50, 20, None, None),
                        "p2-1",
                        5,
                    )
                return ModelReply("completed", (), ModelUsage(30, 5, None, None), "p2-2", 4)

        task = self._sample_task()
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder) / "repo"
            _init_git_repo(repo, task.initial_files)
            runner = InterruptResumeRunner(
                phase1_model=UnknownUsageCodingModel(1),
                resume_model=UnknownUsageCodingModel(2),
                interrupt_after_turns=1,
            )
            result = runner.run(task, repo, strategy="C")
            self.assertTrue(result.success)
            self.assertIsNone(result.input_tokens)
            self.assertIsNone(result.output_tokens)
            self.assertIsNone(result.cached_input_tokens)
            self.assertFalse(result.usage_complete)


if __name__ == "__main__":
    unittest.main()
