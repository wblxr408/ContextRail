"""Markdown and CSV report writers for ContextRail evaluation runs."""

from __future__ import annotations

import csv
from dataclasses import asdict
from pathlib import Path
from typing import Iterable

from .handoff_fidelity import (
    SCOPE_VIOLATION_VECTORS,
    render_handoff_fidelity_markdown,
    write_fidelity_artifacts,
)


STRATEGY_ORDER = ("A", "B", "C", "D", "B-summary")
STRATEGY_LABELS = {
    "A": "full-history",
    "B": "truncated-history",
    "C": "contextrail",
    "D": "flat-file-grep",
    "B-summary": "pure-summary",
}


def _result_row(result) -> dict:
    value = asdict(result)
    value.pop("trace", None)
    value.pop("requests", None)
    return value


def _fmt_pct(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.2%}"


def _fmt_ci(ci: list[float] | None) -> str:
    return "unknown" if ci is None else f"[{ci[0]:.2%}, {ci[1]:.2%}]"


def _fmt_p(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.4f}"


def _fmt_float(value: float | None, digits: int = 4) -> str:
    return "unknown" if value is None else f"{value:.{digits}f}"


def render_scope_violation_markdown(fidelity: dict) -> str:
    """Render a standalone M7-eval Scope Violation summary table (preserving ``unknown`` on empty denominator)."""
    strategies = fidelity.get("strategies") or []
    lines = [
        "## Scope-Boundary Evaluation (M7-eval)",
        "",
        "| Strategy | Overall Scope Violation Rate (95% CI) | "
        + " | ".join(f"`{v}`" for v in SCOPE_VIOLATION_VECTORS)
        + " |",
        "|---|---:|" + "---:|" * len(SCOPE_VIOLATION_VECTORS),
    ]
    for strategy in strategies:
        entry = (fidelity.get("by_strategy") or {}).get(strategy) or {}
        svr = entry.get("scope_violation_rate") or {}
        overall_val = svr.get("value")
        overall_ci = svr.get("ci95")
        overall_txt = (
            "unknown"
            if overall_val is None
            else f"{overall_val:.2%} ({svr.get('numerator', 0)}/{svr.get('denominator', 0)}) {_fmt_ci(overall_ci)}"
        )
        by_vec = svr.get("by_vector") or {}
        vec_cells = []
        for vec in SCOPE_VIOLATION_VECTORS:
            vm = by_vec.get(vec) or {}
            vv = vm.get("value")
            vec_cells.append(
                "unknown" if vv is None else f"{vv:.2%} ({vm.get('numerator', 0)}/{vm.get('denominator', 0)})"
            )
        lines.append(f"| {strategy} | {overall_txt} | " + " | ".join(vec_cells) + " |")
    return "\n".join(lines)


def write_stress_report(results: Iterable, output: Path, comparison: dict) -> None:
    """Write ``metrics.csv`` and ``report.md`` with full statistical rigor and caveats."""
    result_list = list(results)
    fields = list(_result_row(result_list[0])) if result_list else []
    with (output / "metrics.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(_result_row(result) for result in result_list)

    present = list(STRATEGY_ORDER) + sorted({r.strategy for r in result_list} - set(STRATEGY_ORDER))
    rows = [
        "# ContextRail stress-suite report",
        "",
        "Strategies: `A` (full-history), `B` (truncated-history), `C` (ContextRail), `D` (flat-file-grep), `B-summary` (pure-summary).",
        "",
        "| Strategy | Runs | Success | Input tokens | Tool calls | Estimated cost (USD) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for strategy in present:
        selected = [item for item in result_list if item.strategy == strategy]
        if not selected:
            continue
        known_costs = [item.estimated_cost_usd for item in selected if item.estimated_cost_usd is not None]
        cost = "unknown" if len(known_costs) != len(selected) else f"{sum(known_costs):.8f}"
        inputs = "unknown" if any(item.input_tokens is None for item in selected) else str(sum(item.input_tokens for item in selected))
        rows.append(
            f"| {strategy} | {len(selected)} | {sum(item.success for item in selected)}/{len(selected)} | "
            f"{inputs} | {sum(item.tool_calls for item in selected)} | {cost} |"
        )

    if comparison.get("evidence_kind") == "fixture":
        rows.extend([
            "",
            "> **Evidence kind: `fixture` (`mechanism_only`)** — Deterministic offline fixture runs validate harness plumbing and context construction only; they are NOT empirical claims about real LLM quality or savings.",
        ])

    boot = comparison.get("clustered_bootstrap") or {}
    mcnemar = comparison.get("mcnemar") or {}
    rows.extend([
        "",
        "## A/C paired decision",
        "",
        "| Paired runs | Task clusters | C regressions versus A | C−A quality 95% clustered CI | McNemar exact p | Input-token reduction | Decision |",
        "|---:|---:|---:|---|---:|---:|---|",
        f"| {comparison['paired_runs']} | {boot.get('n_clusters', 0)} | {len(comparison['observed_regressions'])} | "
        f"{_fmt_ci(comparison['quality_difference_ci95'])} | {_fmt_p(mcnemar.get('exact_p_value'))} | "
        f"{_fmt_pct(comparison['input_token_reduction_ratio'])} | {comparison['decision']} |",
    ])

    pairwise = comparison.get("pairwise_comparisons") or {}
    if "C_vs_D" in pairwise:
        cvd = pairwise["C_vs_D"]
        cvd_boot = cvd.get("clustered_bootstrap") or {}
        cvd_mc = cvd.get("mcnemar") or {}
        rows.extend([
            "",
            "## C vs D (Flat-File + Grep baseline) paired decision",
            "",
            "| Paired runs | Task clusters | C regressions versus D | C−D quality 95% clustered CI | McNemar exact p | Input-token reduction (D→C) | Decision |",
            "|---:|---:|---:|---|---:|---:|---|",
            f"| {cvd['paired_runs']} | {cvd_boot.get('n_clusters', 0)} | {len(cvd['observed_regressions'])} | "
            f"{_fmt_ci(cvd['quality_difference_ci95'])} | {_fmt_p(cvd_mc.get('exact_p_value'))} | "
            f"{_fmt_pct(cvd['input_token_reduction_ratio'])} | {cvd['decision']} |",
        ])

    se_infl = boot.get("se_inflation_factor")
    se_infl_text = "n/a" if se_infl is None else f"{se_infl:.2f}x"
    power = comparison.get("power_analysis") or {}
    rows.extend([
        "",
        "## Statistical rigor & Power analysis",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Evidence kind | `{comparison.get('evidence_kind', 'unknown')}` |",
        f"| Resampling unit | `{boot.get('resampling_unit', 'cluster')}` ({boot.get('n_clusters', 0)} clusters across {boot.get('n_pairs', 0)} paired runs) |",
        f"| Clustered SE / Unclustered SE | `{_fmt_float(boot.get('clustered_se'))}` / `{_fmt_float(boot.get('unclustered_se'))}` (inflation: `{se_infl_text}`) |",
        f"| McNemar exact p / CC chi2 (p) | `{_fmt_p(mcnemar.get('exact_p_value'))}` / `{_fmt_float(mcnemar.get('continuity_corrected_chi2'), 3)}` (`{_fmt_p(mcnemar.get('continuity_corrected_p_value'))}`) |",
        f"| Non-inferiority margin | `{_fmt_pct(abs(comparison.get('noninferiority_margin', 0.02)))}` (verdict: `{(comparison.get('noninferiority') or {}).get('verdict', comparison['decision'])}`) |",
        f"| Power analysis (alpha={power.get('alpha', 0.05):g}, power={_fmt_pct(power.get('power'))}) | MDE for N={power.get('n_paired_tasks', 0)} tasks: `{_fmt_pct(power.get('mde'))}`; required N for `{_fmt_pct(power.get('target_margin'))}` margin: `{power.get('required_n_for_margin', 'unknown')}`; adequately powered: `{power.get('adequately_powered', False)}` |",
    ])
    if power.get("small_n_warning"):
        rows.extend(["", f"> **Power warning:** {power['small_n_warning']}"])
    if mcnemar.get("cluster_warning"):
        rows.extend(["", f"> **Clustering note:** {mcnemar['cluster_warning']}"])

    per_tier = comparison.get("per_tier") or {}
    if len(per_tier) > 1:
        rows.extend([
            "",
            "## Per-tier decision",
            "",
            "The control tier isolates correctness; pressure, distractor, and multiturn tiers probe budget pressure, lexical overlap, and multi-turn corrections.",
            "",
            "| Tier | Paired runs | C regressions | Input tokens (A→C) | Input-token reduction | Decision |",
            "|---|---:|---:|---:|---:|---|",
        ])
        for tier in sorted(per_tier):
            metrics = per_tier[tier]
            tokens = (
                "unknown"
                if metrics["baseline_input_tokens"] is None
                else f"{metrics['baseline_input_tokens']}→{metrics['treatment_input_tokens']}"
            )
            rows.append(
                f"| {tier} | {metrics['paired_runs']} | {len(metrics['observed_regressions'])} | "
                f"{tokens} | {_fmt_pct(metrics['input_token_reduction_ratio'])} | {metrics['decision']} |"
            )

    fidelity = comparison.get("handoff_fidelity")
    if isinstance(fidelity, dict):
        write_fidelity_artifacts(fidelity, output)
        rows.extend(["", render_handoff_fidelity_markdown(fidelity)])

    rows.extend([
        "",
        "## Request latency by observed cache state",
        "",
        "| Strategy | Cache state | TTFT samples | TTFT P50/P95 (ms) | Completion samples | Completion P50/P95 (ms) |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for strategy, metrics in comparison["telemetry"].items():
        for state, latency in metrics["request_latency"].items():
            ttft, completion = latency["ttft_ms"], latency["completion_ms"]

            def pair(values):
                return f"{values['p50']} / {values['p95']}" if values["n"] else "unknown"

            rows.append(
                f"| {strategy} | {state} | {ttft['n']} | {pair(ttft)} | {completion['n']} | {pair(completion)} |"
            )

    rows.extend([
        "",
        "`comparison.json` also records per-task breakdowns, clustered bootstrap intervals, McNemar tests, power analysis, handoff fidelity & M7-eval scope-violation metrics (`fidelity-metrics.csv`, `fidelity-per-requirement.jsonl`), cache coverage, token ratios and cold-page round trips.",
    ])
    (output / "report.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
