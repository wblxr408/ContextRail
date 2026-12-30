"""Replay the two historical controls and evaluate the frozen session ranker.

Use the local cleaned LongMemEval-S file. The candidate sees role, content and
the question only. No question, source text or external identifiers are saved.
"""
import argparse
import json
import math
from pathlib import Path
import re
import statistics
import sys
from time import perf_counter_ns
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
from contextrail.session_retrieval import SessionIndex, _FILLER, _tokens

CONTROLS = ("lexical", "role")
ARMS = (*CONTROLS, "topic")
_ADVICE = re.compile(
    r"\b(?:recommend(?:ations?|ed)?|suggest(?:ions?|ed)?|advice|tips?|ideas?|prefer(?:ences?)?"
    r"|should (?:i|we)|do you think|help me (?:choose|pick)|looking for)\b", re.IGNORECASE,
)


def guarded(index, question):
    """Exploratory protection for contextual constraints such as 'after work'."""
    ranking = index.search(question)
    if ranking and _ADVICE.search(question):
        direct, _ = index._score(set(_tokens(question, normalize=True)))
        anchors = sorted(direct, key=lambda doc: (-direct[doc], doc))[:2]
        ranking = list(dict.fromkeys(ranking[:3] + anchors + ranking[3:]))
    return ranking[:5]


def measure(sessions, query, arm, sample):
    strategy = arm if arm != "guarded" else "topic"
    search = SessionIndex.search if arm != "guarded" else guarded
    start = perf_counter_ns()
    index = SessionIndex(sessions, strategy=strategy)
    ready = perf_counter_ns()
    indices = search(index, query)
    done = perf_counter_ns()
    out = dict(indices=indices, build_ms=(ready - start) / 1e6, query_ms=(done - ready) / 1e6)
    if sample:
        del index
        tracemalloc.start()
        try:
            if search(SessionIndex(sessions, strategy=strategy), query) != indices:
                raise AssertionError("Unstable index retrieval")
            out["peak_bytes"] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return out


def evaluate(case, ref, ordinal):
    sessions = [[dict(role=t["role"], content=t["content"]) for t in turns]
                for turns in case["haystack_sessions"]]
    # Alternate measurement order across questions. Never rank using reference data.
    order = ("role", "topic") if ordinal % 2 else ("topic", "role")
    results = {arm: measure(sessions, case["question"], arm, ordinal % 25 == 0) for arm in order}
    ids = case["haystack_session_ids"]
    gold = set() if case["question_id"].endswith("_abs") else set(case["answer_session_ids"])
    if (ordinal != ref["ordinal"] or len(gold) != ref["gold_count"] or
            len(ids) != len(sessions) or len(ids) != ref["sessions"] or
            ref["category"] != case["question_type"] or gold - set(ids) or
            results["role"]["indices"] != ref["role"]["indices"]):
        raise ValueError(f"Reference or corpus mismatch at {ordinal}")
    results["lexical"] = {"indices": ref["lexical"]["indices"]}
    for arm, result in results.items():
        indices = result["indices"]
        if len(indices) > 5 or len(set(indices)) != len(indices) or any(i < 0 or i >= len(ids) for i in indices):
            raise ValueError(f"Invalid top five at {ordinal}")
        recalled = [ids[i] for i in indices]
        for k in (1, 5):
            hits = len(gold.intersection(recalled[:k]))
            if arm in CONTROLS and (hits != ref[arm][f"hits{k}"] or "error" in ref[arm]):
                raise ValueError(f"Control mismatch at {ordinal}")
            result[f"hits{k}"] = hits
    return dict(ordinal=ordinal, category=case["question_type"], gold=len(gold), **results)


def paired(positive):
    out = {}
    for arm in CONTROLS:
        deltas = [(r["topic"]["hits5"] - r[arm]["hits5"]) / r["gold"] for r in positive]
        wins = sum(v > 0 for v in deltas)
        losses = sum(v < 0 for v in deltas)
        n = wins + losses
        p = min(1., 2 * sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n)
        delta = statistics.mean(deltas)
        radius = 1.96 * statistics.stdev(deltas) / math.sqrt(len(deltas))
        out[arm] = dict(wins=wins, losses=losses, ties=len(deltas) - n, delta=delta,
                        approx_ci95=[delta - radius, delta + radius], sign_p=p)
    previous = 0.
    for remaining, result in zip((2, 1), sorted(out.values(), key=lambda item: item["sign_p"]), strict=True):
        previous = result["holm_p"] = min(1., max(previous, remaining * result["sign_p"]))
    return out


def metrics(rows):
    pos = [r for r in rows if r["gold"]]
    neg = [r for r in rows if not r["gold"]]
    out = dict(answerable=len(pos), unanswerable=len(neg))
    for arm in ARMS:
        out[arm] = dict(
            recall1=statistics.mean(r[arm]["hits1"] / r["gold"] for r in pos),
            recall5=statistics.mean(r[arm]["hits5"] / r["gold"] for r in pos),
            any5=sum(r[arm]["hits5"] > 0 for r in pos),
            all5=sum(r[arm]["hits5"] == r["gold"] for r in pos),
            negative_nonempty=sum(bool(r[arm]["indices"]) for r in neg))
    return out


def summary(rows):
    return dict(**metrics(rows), paired=paired([r for r in rows if r["gold"]]),
                categories={cat: metrics([r for r in rows if r["category"] == cat])
                            for cat in sorted({r["category"] for r in rows})})


def costs(rows):
    def quantiles(values):
        return dict(p50=statistics.median(values), p95=sorted(values)[math.ceil(.95 * len(values)) - 1])

    out = {}
    for arm in ("role", "topic"):
        samples = [r[arm] for r in rows]
        peak = [s["peak_bytes"] for s in samples if "peak_bytes" in s]
        out[arm] = dict(build_ms=quantiles([s["build_ms"] for s in samples]),
                        query_ms=quantiles([s["query_ms"] for s in samples]),
                        cold_ms=quantiles([s["build_ms"] + s["query_ms"] for s in samples]),
                        peak_samples=len(peak), peak_bytes=quantiles(peak))
    return out


def preference_residual(index, sessions, question, ref, gold, ids):
    """Post-hoc rank and overlap only. Never feed a label to the index."""
    position, = (i for i, sid in enumerate(ids) if sid in gold)

    def rank(ranking):
        return ranking.index(position) + 1 if position in ranking else None

    def before_feedback(terms):
        scores, _ = index._score(terms)
        return rank(sorted(scores, key=lambda doc: (-scores[doc], doc)))

    terms = set(_tokens(question, normalize=True))
    subject = terms - _FILLER or terms
    words = {w for t in sessions[position] for w in _tokens(t["content"], normalize=True)}
    return dict(lexical_top5=rank(ref["lexical"]["indices"]), role_top5=rank(ref["role"]["indices"]),
                topic_rank=rank(index.search(question, limit=len(sessions))),
                before_feedback=before_feedback(subject), including_framing=before_feedback(terms),
                query_terms=len(terms), subject_terms=len(subject),
                overlap=len(terms & words), subject_overlap=len(subject & words))


def sensitivity(dataset, output):
    """One descriptive, post-hoc comparison. Do not replace the frozen controls."""
    import ijson

    reference = json.loads((ROOT / "research/session-upgrade-20261230/results.json").read_bytes())["rows"]
    rows = []
    residuals = []
    with dataset.open("rb") as stream:
        for i, (case, ref) in enumerate(zip(ijson.items(stream, "item"), reference, strict=True)):
            sessions = [[dict(role=t["role"], content=t["content"]) for t in turns]
                        for turns in case["haystack_sessions"]]
            measured = measure(sessions, case["question"], "guarded", i % 25 == 0)
            ranking = measured["indices"]
            if (i != ref["ordinal"] or ref["category"] != case["question_type"] or
                    len(ranking) > 5 or len(set(ranking)) != len(ranking) or
                    ranking[:min(3, len(ref["topic"]["indices"]))] != ref["topic"]["indices"][:3]):
                raise ValueError(f"Rank or data mismatch at {i}")
            ids = case["haystack_session_ids"]
            gold = set() if case["question_id"].endswith("_abs") else set(case["answer_session_ids"])
            index = SessionIndex(sessions, strategy="topic")
            if index.search(case["question"]) != ref["topic"]["indices"]:
                raise ValueError(f"Reference no longer matches the frozen ranking at {i}")
            if ref["category"] == "single-session-preference" and gold and not ref["topic"]["hits5"]:
                residuals.append(preference_residual(index, sessions, case["question"], ref, gold, ids))
            del index
            for k in (1, 5):
                measured[f"hits{k}"] = len(gold.intersection(ids[j] for j in ranking[:k]))
            rows.append({**ref, "topic": measured})

    def describe(sample):
        pref = [r for r in sample if r["category"] == "single-session-preference"]
        changes = {}
        for arm in ARMS:
            diff = [r["topic"]["hits5"] - reference[r["ordinal"]][arm]["hits5"] for r in pref]
            changes[arm] = dict(wins=diff.count(1), losses=diff.count(-1))
        return dict(overall=metrics(sample)["topic"], preference=metrics(pref)["topic"],
                    preference_changes=changes)

    report = dict(development=describe(rows[::4]), held=describe([r for r in rows if r["ordinal"] % 4]),
                  full=describe(rows), costs=costs(rows)["topic"], default_equal=len(rows),
                  missed_preferences=residuals)
    print(json.dumps(report, indent=2))
    report["rows"] = [dict(ordinal=r["ordinal"], **r["topic"]) for r in rows]
    output.write_text(json.dumps(report, separators=(",", ":")), encoding="utf-8")


def main():
    import ijson

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sensitivity", action="store_true")
    args = parser.parse_args()
    if args.sensitivity:
        return sensitivity(args.dataset, args.output)
    ref = json.loads((ROOT / "research/native-comparison-20261229/lme-retrieval.json").read_bytes())["rows"]
    with args.dataset.open("rb") as stream:
        rows = [evaluate(case, row, i)
                for i, (case, row) in enumerate(zip(ijson.items(stream, "item"), ref, strict=True))]
    development = summary(rows[::4])
    held = summary([r for r in rows if r["ordinal"] % 4])
    full = summary(rows)
    out = dict(development=development, held=held, full=full, costs=costs(rows), rows=rows)
    args.output.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(json.dumps({key: out[key] for key in ("held", "full", "costs")}, indent=2))


if __name__ == "__main__":
    main()
