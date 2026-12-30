"""Post-hoc retrieval replay against the frozen fusion ranking on LongMemEval-S.

Both rankers receive only the visible role and content. Check all returned
positions, including correct sources outside the first page. Save no text.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from contextrail.session_retrieval import SessionIndex


def measure(docs, query, strategy):
    start = perf_counter_ns()
    if strategy == "once":
        order = SessionIndex.rank_once(docs, query, limit=len(docs))
        return order, dict(cold_ms=(perf_counter_ns() - start) / 1e6)
    index = SessionIndex(docs, strategy=strategy)
    ready = perf_counter_ns()
    order = index.search(query, limit=len(docs))
    end = perf_counter_ns()
    return order, dict(build_ms=(ready-start)/1e6, query_ms=(end-ready)/1e6, cold_ms=(end-start)/1e6)


def quantiles(values):
    return dict(p50=median(values), p95=sorted(values)[math.ceil(.95*len(values))-1])


def run(dataset, output):
    import ijson
    reference = json.loads((ROOT / "research/session-upgrade-20261230/fusion.json").read_bytes())["rows"]
    totals = {arm: Counter() for arm in ("fusion", "personal")}
    rows, changed, improved, lost, rank_drops = [], [], [], [], []
    with dataset.open("rb") as stream:
        for i, (case, ref) in enumerate(zip(ijson.items(stream, "item"), reference, strict=True)):
            docs = [[dict(role=t["role"], content=t["content"]) for t in turns]
                    for turns in case["haystack_sessions"]]
            arms = ("fusion", "personal", "once")
            orders, costs = {}, {}
            for arm in arms[i % 3:] + arms[:i % 3]:
                orders[arm], costs[arm] = measure(docs, case["question"], arm)
            before, after = orders["fusion"], orders["personal"]
            if i != ref["ordinal"] or before[:5] != ref["fusion"]["indices"]:
                raise ValueError(f"Frozen reference changed at {i}")
            if (before[:4] != after[:4] or orders["once"] != after or len(set(after)) != len(after)
                    or any(j < 0 or j >= len(docs) for j in after) or not set(before) <= set(after)):
                raise ValueError(f"Rank, paging or parity mismatch at {i}")
            ids = case["haystack_session_ids"]
            gold_ids = set() if case["question_id"].endswith("_abs") else set(case["answer_session_ids"])
            gold = {j for j, sid in enumerate(ids) if sid in gold_ids}
            if len(gold_ids) != len(gold) or len(gold.intersection(before[:5])) != ref["fusion"]["hits5"]:
                raise ValueError(f"Gold labels or dataset changed at {i}")
            row = dict(ordinal=i, gold_count=len(gold), once=costs["once"])
            for arm, metrics in totals.items():
                first = orders[arm][:5]
                recovered = len(gold.intersection(first))
                row[arm] = dict(indices=first, hits5=recovered, **costs[arm])
                if gold:
                    metrics["questions"] += 1
                    metrics["recall1"] += len(gold.intersection(first[:1])) / len(gold)
                    metrics["recall5"] += recovered / len(gold)
                    metrics["all5"] += recovered == len(gold)
                    metrics["any5"] += bool(recovered)
                    if case["question_type"] == "single-session-preference":
                        metrics["pref"] += recovered == len(gold)
                        metrics["pref_count"] += 1
                else:
                    metrics["negative_nonempty"] += bool(first)
            if before != after:
                changed.append(i)
                for j in sorted(gold.intersection(before)):
                    old_rank, new_rank = before.index(j)+1, after.index(j)+1
                    if new_rank > old_rank:
                        rank_drops.append(dict(ordinal=i, source=j, old=old_rank, new=new_rank))
                previous, new = gold.intersection(before[:5]), gold.intersection(after[:5])
                if new - previous:
                    improved.append(i)
                if previous - new:
                    lost.append(i)
            rows.append(row)
            if len(rows) % 100 == 0:
                print("complete", len(rows), flush=True)
    for metrics in totals.values():
        for key in ("recall1", "recall5"):
            metrics[key] /= metrics["questions"]
    costs = {arm: {field: quantiles([r[arm][field] for r in rows])
                   for field in rows[0][arm] if field.endswith("_ms")} for arm in arms}
    report = dict(metrics=totals, changed=changed, improved=improved, lost=lost,
                  rank_drops=rank_drops, parity=len(rows), timings=costs)
    print(json.dumps(report, indent=2))
    output.write_text(json.dumps(dict(**report, rows=rows), separators=(",", ":")), encoding="utf8")
    if lost or rank_drops:
        raise ValueError("At least one previously correct source lost rank")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    run(args.dataset, args.output)
