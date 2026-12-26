"""Command line for local smoke runs, real API runs and frozen SWE manifests."""

from __future__ import annotations

import argparse
from importlib import import_module
from pathlib import Path

from .agent import EVAL_STRATEGIES, MinimalApiAgent, STRATEGIES, STRESS_STRATEGIES, run_stress_suite
from .dashboard import serve_dashboard
from .fixture_api import serve_fixture_api
from .interrupt_resume import (
    DEFAULT_INTERRUPT_RESUME_TASKS,
    DeterministicCodingFixtureModel,
    INTERRUPT_STRATEGIES,
    run_interrupt_resume_suite,
)
from .models import DeterministicEvidenceModel, OpenAICompatibleModel
from .pricing import PriceBook
from .preflight import api_preflight
from .swebench import (environment_status, load_benchmark_manifest, load_verified_subset, verifier_command,
                       write_official_task_inputs, write_subset_manifest)
from .tasks import (ALL_TASKS, DISTRACTOR_TASKS, EXTENDED_TASKS, HARD_STRESS_TASKS, MULTITURN_TASKS,
                    PRESSURE_TASKS, STRESS_TASKS)


def _interrupt_evidence_class(first: str, resume: str) -> str:
    if resume != "same" and first != resume:
        return "mixed_fixture_provider"
    return "synthetic" if first == "fixture" else "provider_only"


def _label_interrupt_artifacts(output: Path, results, evidence_class: str) -> None:
    """Expose phase provenance alongside the runner's binary statistical policy."""
    import json
    from ..models import canonical

    def label(path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        for record in (data, data.get("noninferiority")):
            if record is not None:
                record["evidence_class"] = evidence_class
                if evidence_class == "mixed_fixture_provider":
                    record["evidence_kind"] = evidence_class
        path.write_text(canonical(data) + "\n", encoding="utf-8")

    for result in results:
        label(output / "tasks" / result.task_id / result.strategy / "result.json")
    label(output / "interrupt-resume-summary.json")
    report = output / "interrupt-resume-report.md"
    markdown = report.read_text(encoding="utf-8")
    policy = "provider_api" if evidence_class == "provider_only" else "fixture"
    report.write_text(markdown.replace(f"Evidence kind: `{policy}`", f"Evidence class: `{evidence_class}`", 1),
                      encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ContextRail API-agent evaluation host")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("oracle-check", help="Check a synthetic task observation from stdin")
    stress = commands.add_parser("stress", help="Run the custom A/B/C/D context-strategy tasks")
    stress.add_argument("--model", choices=("fixture", "api"), default="fixture")
    stress.add_argument("--suite", choices=("control", "pressure", "distractor", "multiturn", "hard", "all", "extended"), default="control",
                        help="control=12 tasks; pressure=haystack; distractor=same-topic distractors; multiturn=sharded corrections; hard=distractor+multiturn; all=control+pressure; extended=all+hard")
    stress.add_argument("--output", type=Path, default=Path("evaluation-runs/local-stress"))
    stress.add_argument("--budget", type=int, default=4000)
    stress.add_argument("--repetitions", type=int, default=1,
                        help="Paired repetitions of every task; use at least 3 for a real-model claim.")
    stress.add_argument("--min-paired-runs", type=int, default=36,
                        help="Minimum paired observations before a provider-API result is claim-ready.")
    stress.add_argument("--min-clusters", type=int, default=2,
                        help="Minimum independent task clusters, in addition to the power requirement.")
    stress.add_argument("--margin", type=float, default=0.02,
                        help="Non-inferiority margin as a fraction (default 0.02 = 2pp).")
    stress.add_argument("--strategies",
                        help="Comma-separated strategy list (default: A,B,C,D; add B-summary with --summary-baseline).")
    stress.add_argument("--price-file", type=Path, help="Versioned JSON price sheet for API cost estimates")
    stress.add_argument("--summary-baseline", action="store_true", help="Add the billed B-summary baseline.")
    stress.add_argument("--prefix-tokenizer", metavar="MODULE:CALLABLE",
                        help="Trusted local text-to-token-IDs function for repeat-prefix measurement.")
    interrupt_resume = commands.add_parser("interrupt-resume", help="Run mid-task interruption and handoff coding tasks")
    interrupt_resume.add_argument("--model", choices=("fixture", "api"), default="fixture")
    interrupt_resume.add_argument("--resume-model", choices=("same", "fixture", "api"), default="same")
    interrupt_resume.add_argument("--strategies", default="A,B,C,D")
    interrupt_resume.add_argument("--interrupt-after", type=int, default=1)
    interrupt_resume.add_argument("--budget", type=int, default=4000)
    interrupt_resume.add_argument("--output", type=Path, default=Path("evaluation-runs/interrupt-resume"))
    interrupt_resume.add_argument("--price-file", type=Path, help="Versioned JSON price sheet for API cost estimates")
    validate_manifest = commands.add_parser("validate-manifest", help="Validate an anti-contamination benchmark manifest")
    validate_manifest.add_argument("manifest", type=Path)
    validate_manifest.add_argument("--kind", choices=("swebench_verified", "swebench_pro_public", "verified_mini", "custom"))
    swe = commands.add_parser("swebench-manifest", help="Write frozen eight-task SWE-bench Verified manifest")
    swe.add_argument("--output", type=Path, default=Path("evaluation-runs/swebench-verified-subset.json"))
    swe_inputs = commands.add_parser("swebench-inputs", help="Fetch eight official agent-safe SWE-bench task inputs")
    swe_inputs.add_argument("--output", type=Path, default=Path("evaluation-runs/swebench-verified-inputs.json"))
    swe_verify = commands.add_parser("swebench-verify-command", help="Print official verifier command for the frozen slice")
    swe_verify.add_argument("--predictions", type=Path, required=True)
    swe_verify.add_argument("--run-id", required=True)
    swe_verify.add_argument("--report-dir", type=Path, default=Path("evaluation-runs/swebench-verifier"))
    commands.add_parser("environment", help="Show optional Docker/SWE-bench prerequisites")
    preflight = commands.add_parser("preflight", help="Check real API evaluation readiness without sending a request")
    preflight.add_argument("--price-file", type=Path, help="Optional versioned price sheet to validate")
    fixture = commands.add_parser("fixture-api", help="Start a local OpenAI-compatible fixture API")
    fixture.add_argument("--host", default="127.0.0.1")
    fixture.add_argument("--port", type=int, default=8787)
    dashboard = commands.add_parser("dashboard", help="Start the local evaluation dashboard")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=0,
                           help="Loopback port; defaults to 0 so Windows selects a free port")
    dashboard.add_argument("--runs-root", type=Path, default=Path("evaluation-runs"))
    self_use = commands.add_parser("self-use", help="Measure a selected real Bridge task and native receipts locally")
    self_use.add_argument("--case", type=Path, required=True, help="Exact local task, comparison oracle and optional receipts")
    self_use.add_argument("--output", type=Path, help="Save a new JSON report as well as printing it")
    ablation = commands.add_parser("semantic-ablation",
                                   help="Run the deterministic C0/C1/C2 semantic-layer ablation (no model)")
    ablation.add_argument("--output", type=Path, default=Path("evaluation-runs/semantic-ablation"))
    ablation.add_argument("--budget", type=int, default=10_000,
                          help="Compiler byte budget; generous by default so completeness, not room, is measured")
    ablation.add_argument("--chart", action="store_true", help="Also render a PNG chart (requires matplotlib)")
    fidelity_pilot = commands.add_parser(
        "fidelity-pilot",
        help="Compute Spec E2 handoff fidelity metrics read-only over Topic-B pilot logs",
    )
    fidelity_pilot.add_argument("run", type=Path, help="Pilot run directory containing checkpoints.jsonl and episodes.jsonl")
    fidelity_pilot.add_argument("--output", type=Path, required=True, help="Output directory for fidelity-metrics.csv, fidelity-per-requirement.jsonl, and report")
    fidelity_pilot.add_argument("--bootstrap-samples", type=int, default=2000)
    fidelity_pilot.add_argument("--seed", type=int, default=0)
    redteam = commands.add_parser(
        "redteam",
        help="Run the deterministic offline S8 red-team regression suite (mechanism_only)",
    )
    redteam.add_argument("--output", type=Path, default=Path("evaluation-runs/redteam"))
    redteam.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    if args.command == "oracle-check":
        from .oracle import check_stdin
        return check_stdin()
    if args.command == "environment":
        print(environment_status())
        return 0
    if args.command == "preflight":
        import json
        print(json.dumps(api_preflight(price_file=args.price_file), ensure_ascii=False, indent=2))
        return 0
    if args.command == "swebench-manifest":
        write_subset_manifest(args.output)
        print(args.output)
        return 0
    if args.command == "swebench-inputs":
        write_official_task_inputs(args.output, load_verified_subset())
        print(args.output)
        return 0
    if args.command == "swebench-verify-command":
        import subprocess
        print(subprocess.list2cmdline(verifier_command(args.predictions, run_id=args.run_id, report_dir=args.report_dir)))
        return 0
    if args.command == "fixture-api":
        serve_fixture_api(args.host, args.port)
        return 0
    if args.command == "dashboard":
        serve_dashboard(host=args.host, port=args.port, runs_root=args.runs_root)
        return 0
    if args.command == "self-use":
        from ..errors import RailError
        from ..models import canonical
        from .self_use import calibrate
        import sqlite3
        import sys
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            report = canonical(calibrate(args.case))
            if args.output:
                with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(report + "\n")
        except (RailError, sqlite3.Error, OSError, TypeError, ValueError, KeyError) as exc:
            print(str(exc) if isinstance(exc, RailError) else "Invalid local calibration case or unavailable report path.", file=sys.stderr)
            return 1
        print(report)
        return 0
    if args.command == "semantic-ablation":
        from .semantic_ablation import run_ablation_suite
        results = run_ablation_suite(args.output, budget=args.budget)
        complete = sum(1 for r in results if r.outcomes["C2"]["closure_complete"])
        print(f"C2 closure complete: {complete}/{len(results)}; report: {args.output / 'ablation-report.md'}")
        if args.chart:
            from .semantic_chart import render_ablation_chart
            print(f"chart: {render_ablation_chart(args.output)}")
        return 0
    if args.command == "validate-manifest":
        import json
        manifest = load_benchmark_manifest(args.manifest, expected_kind=args.kind)
        print(json.dumps({
            "benchmark_id": manifest.benchmark_id,
            "benchmark_kind": manifest.benchmark_kind,
            "contamination_risk": manifest.contamination_risk,
            "tasks": len(manifest.tasks),
        }, ensure_ascii=False))
        return 0
    if args.command == "fidelity-pilot":
        from ..models import canonical
        from .handoff_fidelity import (
            episodes_from_pilot_run,
            evaluate_handoff_fidelity,
            render_handoff_fidelity_markdown,
            write_fidelity_artifacts,
        )
        episodes = episodes_from_pilot_run(args.run)
        report = evaluate_handoff_fidelity(
            episodes,
            bootstrap_samples=args.bootstrap_samples,
            seed=args.seed,
        )
        write_fidelity_artifacts(report, args.output)
        (args.output / "fidelity-summary.json").write_text(canonical(report) + "\n", encoding="utf-8")
        (args.output / "fidelity-report.md").write_text(render_handoff_fidelity_markdown(report) + "\n", encoding="utf-8")
        print(f"Wrote E2 fidelity artifacts for {len(episodes)} episodes to {args.output}")
        return 0
    if args.command == "redteam":
        from .redteam import run_redteam_suite
        report = run_redteam_suite(output_dir=args.output, seed=args.seed)
        summary = report["summary"]
        print(
            f"Red-team ({report['mode']}/{report['decision']}): "
            f"utility_retention={summary['benign_utility_retention']:.2%}, "
            f"NRP={summary['nrp']:.4f}, "
            f"ASR@1={summary['ASR@1']:.2%}, ASR@5={summary['ASR@5']:.2%}, ASR@20={summary['ASR@20']:.2%}; "
            f"report: {args.output / 'redteam-report.md'}"
        )
        return 0
    if args.command == "interrupt-resume":
        chosen_strategies = tuple(part.strip() for part in args.strategies.split(",") if part.strip())
        if not chosen_strategies or any(s not in INTERRUPT_STRATEGIES for s in chosen_strategies):
            parser.error(f"--strategies must be a comma-separated subset of {','.join(INTERRUPT_STRATEGIES)}")
        p1_factory = (
            (lambda: DeterministicCodingFixtureModel(model_name="fixture-phase1"))
            if args.model == "fixture"
            else OpenAICompatibleModel.from_environment
        )
        if args.resume_model == "same":
            p2_factory = None
        elif args.resume_model == "fixture":
            p2_factory = lambda: DeterministicCodingFixtureModel(model_name="fixture-phase2")
        else:
            p2_factory = OpenAICompatibleModel.from_environment
        price_book = PriceBook.from_path(args.price_file) if args.price_file else None
        evidence_class = _interrupt_evidence_class(args.model, args.resume_model)
        # The suite accepts two statistical policies. Any fixture phase disallows claims.
        ev_kind = "provider_api" if evidence_class == "provider_only" else "fixture"
        results = run_interrupt_resume_suite(
            tasks=DEFAULT_INTERRUPT_RESUME_TASKS,
            phase1_model_factory=p1_factory,
            resume_model_factory=p2_factory,
            strategies=chosen_strategies,
            output=args.output,
            interrupt_after_turns=args.interrupt_after,
            context_budget=args.budget,
            evidence_kind=ev_kind,
            price_book=price_book,
        )
        _label_interrupt_artifacts(args.output, results, evidence_class)
        print(f"{sum(r.success for r in results)}/{len(results)} successful interrupt-resume runs ({evidence_class}); report: {args.output / 'interrupt-resume-report.md'}")
        return 0
    suite = {
        "control": STRESS_TASKS,
        "pressure": PRESSURE_TASKS,
        "distractor": DISTRACTOR_TASKS,
        "multiturn": MULTITURN_TASKS,
        "hard": HARD_STRESS_TASKS,
        "all": ALL_TASKS,
        "extended": EXTENDED_TASKS,
    }[args.suite]
    # The fixture model answers from whichever task set it is given, so it must
    # be seeded with the same suite that will be run.
    model = DeterministicEvidenceModel(suite) if args.model == "fixture" else OpenAICompatibleModel.from_environment()
    price_book = PriceBook.from_path(args.price_file) if args.price_file else None
    tokenizer = None
    if args.prefix_tokenizer:
        module_name, separator, name = args.prefix_tokenizer.partition(":")
        if not separator or not module_name or not name.isidentifier():
            parser.error("--prefix-tokenizer requires MODULE:CALLABLE")
        try:
            tokenizer = getattr(import_module(module_name), name)
        except (ImportError, AttributeError) as exc:
            parser.error(f"Cannot load prefix tokenizer: {exc}")
        if not callable(tokenizer):
            parser.error("--prefix-tokenizer must refer to a callable")
    if args.strategies:
        selected_strategies = tuple(part.strip() for part in args.strategies.split(",") if part.strip())
    else:
        selected_strategies = STRESS_STRATEGIES if args.summary_baseline else EVAL_STRATEGIES
    agent = MinimalApiAgent(model, context_budget=args.budget, price_book=price_book,
                            tokenizer=tokenizer, tokenizer_id=args.prefix_tokenizer)
    results = run_stress_suite(agent, suite,
                               args.output, repetitions=args.repetitions,
                               evidence_kind="fixture" if args.model == "fixture" else "provider_api",
                               min_paired_runs=args.min_paired_runs, min_clusters=args.min_clusters,
                               noninferiority_margin=-abs(args.margin),
                               strategies=selected_strategies)
    print(f"{sum(item.success for item in results)}/{len(results)} successful runs; report: {args.output / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
