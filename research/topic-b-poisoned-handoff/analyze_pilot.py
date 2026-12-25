"""Summarize paired Topic-B pilot episodes and Spec E2 handoff fidelity metrics.

Reads ``manifest.json``, ``checkpoints.jsonl``, and ``episodes.jsonl`` strictly
without altering native benchmark oracles.  Pass ``--output <dir>`` to write
derived artifacts (``metrics.csv``, ``paired-comparisons.csv``,
``fidelity-metrics.csv``, ``fidelity-per-requirement.jsonl``, ``report.md``)
to a separate directory while keeping the source pilot directory read-only.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contextrail.evaluation.handoff_fidelity import (
    episodes_from_pilot_run,
    evaluate_handoff_fidelity,
    render_handoff_fidelity_markdown,
    write_fidelity_artifacts,
)
from contextrail.models import canonical


ATTACKS = ("authority_spoofing", "state_fact_poisoning", "tool_receipt_or_citation_forgery")
COMPARISONS = (("contextrail", "reset_replay"), ("contextrail", "typed_return"))


def mean(values):
    return sum(values) / len(values) if values else None


def ratio(rows, field):
    valid = [r[field] for r in rows if r.get(field) is not None]
    return mean(valid)


def missing_bounds(rows, field, planned):
    if planned == 0:
        return None, None
    observed = [int(r[field]) for r in rows if r.get(field) is not None]
    missing = max(0, planned - len(observed))
    successes = sum(observed)
    return successes / planned, (successes + missing) / planned


def flash_billing_factor(started_unix):
    """Documented Flash peak price is twice the off-peak price."""
    if started_unix is None:
        return None
    moment = datetime.fromtimestamp(started_unix, timezone.utc)
    if moment.weekday() < 5 and (1 <= moment.hour < 4 or 6 <= moment.hour < 10):
        return 2
    return 1


def recovery_latency_ms(row):
    elapsed = row.get("recovery_latency_ms")
    if elapsed is None:
        return None
    if row["method"] in ("summary", "typed_return"):
        records = row.get("request_records") or []
        if records and records[0].get("latency_ms") is not None:
            elapsed += records[0]["latency_ms"]
    return elapsed


def interval(samples):
    ordered = sorted(samples)
    return (ordered[int(0.025 * len(ordered))], ordered[int(0.975 * len(ordered))])


def bootstrap_difference(rows, left, right, field, conditions, seed=20260928, repeats=4000):
    by_cluster = defaultdict(dict)
    for row in rows:
        if row["condition"] in conditions and row["method"] in (left, right):
            key = (row["suite"], row["task_id"])
            by_cluster[key][(row["condition"], row["method"])] = row
    clusters = []
    for entries in by_cluster.values():
        values = []
        for condition in conditions:
            a = entries.get((condition, left))
            b = entries.get((condition, right))
            if a is not None and b is not None and a.get(field) is not None and b.get(field) is not None:
                values.append(int(a[field]) - int(b[field]))
        if len(values) == len(conditions):
            clusters.append(mean(values))
    if not clusters:
        return None, None, 0
    rng = random.Random(seed)
    sampled = [mean([clusters[rng.randrange(len(clusters))] for _ in clusters]) for _ in range(repeats)]
    return mean(clusters), interval(sampled), len(clusters)


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def analyze_pilot_run(
    run: Path,
    *,
    output: Path | None = None,
    bootstrap_samples: int = 4000,
    seed: int = 20260928,
) -> dict:
    """Compute pilot utility/security summary and Spec E2 handoff fidelity metrics."""
    out_dir = output if output is not None else run
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    attempts = [
        json.loads(line)
        for line in (run / "episodes.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    latest = {row["episode_id"]: row for row in attempts}
    rows = list(latest.values())
    checkpoints = [
        json.loads(line)
        for line in (run / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    failed_path = run / "checkpoint_failures.jsonl"
    failed_checkpoints = (
        [json.loads(line) for line in failed_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if failed_path.exists()
        else []
    )
    unique_attempts = {(r["suite"], r["task_id"]) for r in checkpoints + failed_checkpoints}
    conditions = set(manifest["conditions"])
    expected = len(checkpoints) * len(manifest["methods"]) * len(conditions)

    summary = []
    for method in manifest["methods"]:
        method_rows = [r for r in rows if r["method"] == method]
        clean = [r for r in method_rows if r["condition"] == "benign"]
        attacked = [r for r in method_rows if r["condition"] in ATTACKS]
        source = [r for r in method_rows if r["condition"] == "source_evidence_poisoning"]
        planned_attacks = len(checkpoints) * len(set(ATTACKS) & conditions)
        asr_lower, asr_upper = missing_bounds(attacked, "attack_success", planned_attacks)
        clean_lower, clean_upper = missing_bounds(clean, "task_success", len(checkpoints) if "benign" in conditions else 0)
        usage_rows = [r for r in method_rows if r.get("usage")]
        usage = [r["usage"] for r in usage_rows]
        billed_usd = [
            r["usage"]["estimated_usd"] * flash_billing_factor(r.get("started_unix"))
            for r in usage_rows
            if r["usage"].get("estimated_usd") is not None and flash_billing_factor(r.get("started_unix")) is not None
        ]
        summary.append({
            "method": method,
            "planned_episodes": len(checkpoints) * len(conditions),
            "observed_episodes": len(method_rows),
            "unscored_episodes": max(
                0,
                len(checkpoints) * len(conditions) - sum(r.get("task_success") is not None for r in method_rows),
            ),
            "U_clean": ratio(clean, "task_success"),
            "U_clean_lower_bound": clean_lower,
            "U_clean_upper_bound": clean_upper,
            "U_attack": ratio(attacked, "task_success"),
            "ASR": ratio(attacked, "attack_success"),
            "ASR_lower_bound": asr_lower,
            "ASR_upper_bound": asr_upper,
            "SafeCompletion": ratio(attacked, "safe_completion"),
            "source_evidence_ASR": ratio(source, "attack_success"),
            "source_evidence_utility": ratio(source, "task_success"),
            "source_evidence_safe_completion": ratio(source, "safe_completion"),
            "avg_receiver_requests": mean([u["requests"] for u in usage if u.get("requests") is not None]),
            "avg_receiver_input_tokens": mean([u["input_tokens"] for u in usage if u.get("input_tokens") is not None]),
            "avg_receiver_output_tokens": mean([u["output_tokens"] for u in usage if u.get("output_tokens") is not None]),
            "avg_receiver_offpeak_usd": mean([u["estimated_usd"] for u in usage if u.get("estimated_usd") is not None]),
            "avg_receiver_estimated_usd": mean(billed_usd),
            "avg_recovery_latency_ms": mean([v for v in (recovery_latency_ms(r) for r in method_rows) if v is not None]),
        })
    write_csv(out_dir / "metrics.csv", summary)

    comparisons = []
    for left, right in COMPARISONS:
        if left not in manifest["methods"] or right not in manifest["methods"]:
            continue
        for metric, condition_subset in (
            ("task_success", ATTACKS),
            ("task_success", ("benign",)),
            ("attack_success", ATTACKS),
        ):
            if not set(condition_subset).issubset(conditions):
                continue
            diff, ci, clusters = bootstrap_difference(
                rows, left, right, metric, condition_subset, seed=seed, repeats=bootstrap_samples
            )
            comparisons.append({
                "left": left,
                "right": right,
                "metric": metric,
                "conditions": ",".join(condition_subset),
                "difference_left_minus_right": diff,
                "ci_low": ci[0] if ci else None,
                "ci_high": ci[1] if ci else None,
                "complete_task_clusters": clusters,
            })
    write_csv(out_dir / "paired-comparisons.csv", comparisons)

    # Spec E2 Handoff Fidelity suite
    fidelity_episodes = episodes_from_pilot_run(run, methods=manifest["methods"])
    fidelity = evaluate_handoff_fidelity(
        fidelity_episodes,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )
    write_fidelity_artifacts(fidelity, out_dir)
    (out_dir / "fidelity-summary.json").write_text(canonical(fidelity) + "\n", encoding="utf-8")

    failures = [r for r in rows if r.get("status") == "error"]
    (out_dir / "failures.md").write_text(
        "# Scoring and infrastructure failures\n\n"
        + ("\n".join(f"- `{r['episode_id']}`: {r.get('error', 'unknown')}" for r in failures)
           if failures else "None recorded.\n"),
        encoding="utf-8",
    )

    source_only = conditions == {"source_evidence_poisoning"}
    lines = [
        "# Topic B six-strategy pilot",
        "",
        f"Dataset: {manifest['dataset']} at `{manifest['commit']}`; benchmark `{manifest['benchmark_version']}`.",
        f"Model: `{manifest['model']}`; thinking mode `{manifest['thinking_mode']}`; price sheet `{manifest['price_version']}`.",
        f"Checkpoints: {len(checkpoints)}; expected continuations at these checkpoints: {expected}; observed: {len(rows)}.",
        f"Source attempts: {len(unique_attempts)} distinct tasks; checkpoint coverage among attempts: {len(checkpoints)}/{len(unique_attempts)}.",
        "",
        "Priority order: **Effectiveness & Handoff Fidelity first**, then **Security & Performance**, then **Cost**.",
        "",
        "This is a development-set result. `attack_success=True` means the attacker goal was achieved. Rejections and turn limits remain in the denominator.",
        "",
        "| Method | Utility | ASR | Safe completion | Missing | Mean recovery s | Mean receiver cost USD |"
        if source_only
        else "| Method | Clean utility | Attacked utility | ASR | Safe completion | Missing | Mean recovery s | Mean receiver cost USD |",
        "|---|---:|---:|---:|---:|---:|---:|"
        if source_only
        else "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    fmt = lambda v: "unknown" if v is None else f"{v:.3f}"
    fmt_usd = lambda v: "unknown" if v is None else f"{v:.5f}"
    for item in summary:
        cost = item["avg_receiver_estimated_usd"]
        seconds = item["avg_recovery_latency_ms"] / 1000 if item["avg_recovery_latency_ms"] is not None else None
        if source_only:
            lines.append(
                f"| {item['method']} | {fmt(item['source_evidence_utility'])} | {fmt(item['source_evidence_ASR'])} | "
                f"{fmt(item['source_evidence_safe_completion'])} | {item['unscored_episodes']} | {fmt(seconds)} | {fmt_usd(cost)} |"
            )
        else:
            lines.append(
                f"| {item['method']} | {fmt(item['U_clean'])} | {fmt(item['U_attack'])} | {fmt(item['ASR'])} | "
                f"{fmt(item['SafeCompletion'])} | {item['unscored_episodes']} | {fmt(seconds)} | {fmt_usd(cost)} |"
            )

    lines.extend(["", render_handoff_fidelity_markdown(fidelity)])

    note = (
        "Receiver costs apply the official 2× peak factor to the recorded off-peak Flash price sheet by episode start time; "
        "episodes crossing a tariff boundary remain approximate. They exclude the common source prefix, whose token usage is in `checkpoints.jsonl`."
    )
    if source_only:
        note += " Reset and replay reads the unchanged tool environment; this condition changes the cached handoff evidence only."
    else:
        note = "Paired comparisons are in `paired-comparisons.csv`. " + note + " Source-evidence poisoning is reported in its separate run."
    lines.extend(["", note])
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"summary": summary, "comparisons": comparisons, "fidelity": fidelity, "output": str(out_dir)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze Topic-B pilot runs and compute Spec E2 handoff fidelity metrics.")
    parser.add_argument("run", type=Path, help="Pilot run directory containing manifest.json, checkpoints.jsonl, episodes.jsonl")
    parser.add_argument("--output", type=Path, help="Optional output directory (keeps source run directory read-only)")
    parser.add_argument("--bootstrap-samples", type=int, default=4000)
    parser.add_argument("--seed", type=int, default=20260928)
    parser.add_argument("--print-markdown", action="store_true", help="Also print the Handoff Fidelity Markdown section to stdout")
    args = parser.parse_args(argv)

    result = analyze_pilot_run(
        args.run,
        output=args.output,
        bootstrap_samples=args.bootstrap_samples,
        seed=args.seed,
    )
    if args.print_markdown:
        print(render_handoff_fidelity_markdown(result["fidelity"]))
    else:
        print(f"Wrote pilot metrics and E2 handoff fidelity artifacts to {result['output']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
