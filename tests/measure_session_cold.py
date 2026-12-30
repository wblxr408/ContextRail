"""Compare one-shot ranking with a full-index cold query at equal top five.

Run with the local LongMemEval-S cleaned JSON. No text or labels are stored.
Use --strategy fusion for the frozen historical baseline or personal for the
current strategy. Each uses its own independently recorded top-five reference.
"""
import argparse
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
from time import perf_counter_ns
import tracemalloc
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from contextrail.session_retrieval import SessionIndex

BASE = "cdb9664313dcc74de15c880c5f31e7210997bf59"


def reference():
    # Fixed, locally reviewed parent version only. Never execute dataset fields.
    path = BASE + ":contextrail/session_retrieval.py"
    source = subprocess.check_output(["git", "show", path], cwd=ROOT)
    baseline = ModuleType("contextrail._previous_session")
    baseline.__package__ = "contextrail"
    exec(compile(source, path, "exec"), vars(baseline))
    return lambda docs, query: baseline.SessionIndex(docs).search(query)


def timed(rank, docs, query, expected, sampled):
    start = perf_counter_ns()
    positions = rank(docs, query)
    result = dict(ms=(perf_counter_ns() - start) / 1e6)
    if positions != expected:
        raise ValueError("Source order changed")
    if sampled:
        tracemalloc.start()
        try:
            if rank(docs, query) != expected:
                raise ValueError("Repeated ranking changed")
            result["peak_bytes"] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return result


def summary(rows):
    def quantiles(values):
        return dict(p50=statistics.median(values),
                    p95=sorted(values)[math.ceil(.95 * len(values)) - 1])
    out = {}
    for field in ["ms", "peak_bytes"]:
        measured = [r for r in rows if field in r["full"]]
        before = [r["full"][field] for r in measured]
        after = [r["once"][field] for r in measured]
        delta = [a - b for a, b in zip(before, after)]
        wins = sum(x > 0 for x in delta)
        losses = sum(x < 0 for x in delta)
        n = wins + losses
        sign_p = min(1, 2 * sum(math.comb(n, i) for i in range(min(wins, losses)+1)) / 2 ** n)
        out[field] = dict(full=quantiles(before), once=quantiles(after), wins=wins, losses=losses,
                          ties=len(delta)-n, median_saved=statistics.median(delta), two_sided_sign_p=sign_p)
    return out


def arms_for(strategy):
    if strategy == "fusion":
        full = reference()
    elif strategy == "personal":
        full = lambda docs, query: SessionIndex(docs, strategy=strategy).search(query)
    else:
        raise ValueError("Unknown benchmark strategy")
    return {"full": full, "once": lambda docs, query: SessionIndex.rank_once(docs, query, strategy=strategy)}


def run(dataset, output, strategy="fusion"):
    import ijson
    arms = arms_for(strategy)
    ref = json.loads((ROOT / "research/session-upgrade-20261230" / f"{strategy}.json").read_bytes())["rows"]
    rows = []
    with dataset.open("rb") as stream:
        for i, (case, old) in enumerate(zip(ijson.items(stream, "item"), ref, strict=True)):
            if i != old["ordinal"]:
                raise ValueError("Unaligned reference")
            docs = [[dict(role=t["role"], content=t["content"]) for t in s]
                    for s in case["haystack_sessions"]]
            names = ("full", "once") if i % 2 else ("once", "full")
            rows.append(dict(ordinal=i, **{
                name: timed(arms[name], docs, case["question"], old[strategy]["indices"], i % 25 == 0)
                for name in names}))
            if (i + 1) % 100 == 0:
                print("complete", i + 1, flush=True)
    result = dict(strategy=strategy, reference=BASE if strategy == "fusion" else "personal.json",
                  exact_top5=len(rows), measurements=summary(rows))
    print(json.dumps(result), flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dict(**result, rows=rows), separators=(",", ":")), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--strategy", choices=("fusion", "personal"), default="fusion")
    opts = parser.parse_args()
    run(opts.dataset, opts.output, opts.strategy)
