"""Paired resident improvements against Python and static files, in test rounds.

Treat complete rounds as the sampling unit, assuming independent sign changes
under the null. Within a round give the correlated Claude cases equal weight.
Positive differences mean the resident client saved time or memory.
"""
import argparse
from collections import defaultdict
import json
from math import comb
from pathlib import Path
from statistics import median, fmean


def tail(n, end):
    return sum(comb(n, k) for k in range(end + 1)) / 2**n


def estimate(values):
    ordered = sorted(values)
    n = len(ordered)
    wins = sum(v > 0 for v in values)
    losses = sum(v < 0 for v in values)
    p = min(1.0, 2 * tail(wins + losses, min(wins, losses)))
    # Invert the Binomial(1/2) sign test for a distribution-free median CI.
    k = max((k for k in range(n // 2) if 2 * tail(n, k) <= .05), default=-1)
    ci = None if k < 0 else [ordered[k], ordered[-1 - k]]
    return dict(rounds=n, wins=wins, ties=n - wins - losses, losses=losses,
                median_saved=median(values), mean_saved=fmean(values),
                median_ci=ci, nominal_coverage=1 - 2 * tail(n, k) if ci else None,
                sign_p=p)


def compare(source):
    data = json.loads(source.read_bytes())
    grouped = defaultdict(dict)
    required = {"file", "python", "resident"}
    for row in data["rows"]:
        key = (row["pair"], row["case"])
        if not row["passed"] or row["arm"] in grouped[key]:
            raise ValueError("A client delivery failed or an arm is duplicated")
        grouped[key][row["arm"]] = row
    pairs = range(data["rounds"])
    cases = sorted(data["by_case"])
    if not cases or set(grouped) != {(i, c) for i in pairs for c in cases} or any(
            set(g) != required for g in grouped.values()):
        raise ValueError("Only complete matched rounds are comparable")
    for baseline in ("file", "python"):
        for field in ("request_ms", "wall_ms", "combined_cpu_ms", "peak_commit_mib"):
            values = [fmean(grouped[i, c][baseline][field] - grouped[i, c]["resident"][field]
                            for c in cases) for i in pairs]
            yield dict(client=data["client"], baseline=baseline, metric=field, **estimate(values))


def run(sources):
    results = [row for source in sources for row in compare(source)]
    adjusted = 0
    for idx, row in enumerate(sorted(results, key=lambda r: r["sign_p"])):
        adjusted = max(adjusted, min(1.0, (len(results) - idx) * row["sign_p"]))
        row["holm_p"] = adjusted
    return dict(unit="One matched round, equal weight for each case",
                direction="Baseline minus resident. Positive means saved.",
                interval="Unadjusted two-sided median CI, order statistics with at least 95% nominal coverage",
                inference="Two-sided sign test excluding ties, Holm correction across all listed comparisons",
                comparisons=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    opts.output.write_text(json.dumps(run(opts.sources), indent=2) + "\n", encoding="utf8")
