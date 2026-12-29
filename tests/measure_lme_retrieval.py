"""Offline LongMemEval-S source retrieval, without a model or a judge.

Run with the Rail Python environment and ijson (streaming reader), e.g.
python tests/measure_lme_retrieval.py longmemeval_s_cleaned.json --output lme.json
Each row builds an isolated Store from date/role/content only. Expected sources
are used by the scorer only, after all four rankings have been committed.
"""
from collections import Counter
from dataclasses import asdict
import argparse
import base64
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time

import ijson

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contextrail import ContextTools, LexicalEvidenceSelector, Scope, Store, Target
from contextrail.errors import RailError
from contextrail.models import canonical

WORD = re.compile(r"[a-z0-9]+")
ARMS = ("recent", "indexed", "lexical", "role")


def role_rank(question, sessions):
    """Experimental BM25 with role weighting and single-turn coverage.

    Full corpus scan, no fitted parameters or label-dependent features.
    The user channel carries first-hand details. Restrict the coherence bonus
    to one turn so a long, unrelated dialogue cannot collect it by repetition.
    """
    terms = set(WORD.findall(question.casefold()))
    documents = []
    df = Counter()
    for turns in sessions:
        freq, length, spans = Counter(), 0, []
        for turn in turns:
            tokens = WORD.findall(turn["content"].casefold())
            n = len(tokens)
            length += n
            user = turn["role"] == "user"
            common = Counter(x for x in tokens if x in terms)
            if common:
                for term, count in common.items():
                    freq[term] += count * (3 if user else 1)
                spans.append((set(common), user))
        df.update(freq.keys())
        documents.append((freq, length, spans))
    avg = max(1, sum(n for _, n, _ in documents) / len(documents))
    idf = {term: math.log((len(documents) + 1) / (n + .5)) for term, n in df.items()}

    def score(doc):
        freq, length, spans = doc
        penalty = 1.2 * (.25 + .75 * length / avg)
        total = sum(idf[t] * count * 2.2 / (count + penalty) for t, count in freq.items())
        coverage = max((sum(idf[t] for t in sorted(hit)) * (1 if user else .5)
                        for hit, user in spans), default=0)
        return total + coverage

    ranking = sorted(((score(doc), i) for i, doc in enumerate(documents) if doc[0]),
                     key=lambda x: (-x[0], x[1]))
    return [i for _, i in ranking[:5]]


def check_read(tools, ref, originals):
    expected = originals[ref["name"]][ref["start"]:ref["end"]]
    result = tools.call("context.get", ref)
    data = (result["content"].encode() if result["encoding"] == "utf-8"
            else base64.b64decode(result["content"], validate=True))
    if result["ref"] != ref or data != expected or not data:
        raise AssertionError("Evidence readback did not reproduce its original range.")
    return len(data)


def retrieve(question, sessions):
    scope = Scope("evaluation", "longmemeval", "main", "memory")
    started = time.perf_counter()
    originals = {f"session-{i}": "\n".join(canonical(t) for t in turns).encode()
                 for i, turns in enumerate(sessions)}
    with Store(":memory:") as store:
        lease = store.create_task(scope, Target("reader", "host", "external"),
                                  "Historical question", allowed_providers=("host",))
        refs = store.put_many(scope, lease, [
            dict(name=k, content=v, expected_revision=0) for k, v in originals.items()])
        tools = ContextTools(store, scope, "reader", max_read_bytes=max(65536, *map(len, originals.values())))
        row = dict(build_ms=round((time.perf_counter()-started)*1000, 3),
                   sessions=len(refs), input_bytes=sum(map(len, originals.values())))
        indices = {r.name: i for i, r in enumerate(refs)}
        for arm in ARMS:
            started = time.perf_counter()
            try:
                if arm == "recent":
                    found = [asdict(r) for r in reversed(refs[-5:])]
                elif arm == "indexed":
                    response = tools.call("context.search_indexed",
                                          dict(query=question, limit=5, budget=32768))
                    found = [hit["ref"] for hit in response["hits"]]
                elif arm == "lexical":
                    plan = LexicalEvidenceSelector(store).select(scope, question, max_optional=5)
                    found = [asdict(s.ref) for s in plan.selections]
                else:
                    found = [asdict(refs[i]) for i in role_rank(question, sessions)]
                duration = (time.perf_counter() - started)*1000
                read_bytes = sum(check_read(tools, r, originals) for r in found)
                row[arm] = dict(rank_ms=round(duration, 3), reads=len(found), bytes=read_bytes,
                                indices=[indices[r["name"]] for r in found])
            except RailError as exc:
                row[arm] = dict(error=exc.code, indices=[], reads=0, bytes=0)
        return row


def evaluate(case, ordinal):
    # Explicit allowlist. Do not expose answer-labelled session IDs, has_answer,
    # turn IDs, types, titles, answers or the split marker to any ranker.
    sessions = [[dict(date=date, role=t["role"], content=t["content"]) for t in turns]
                for date, turns in zip(case["haystack_dates"], case["haystack_sessions"], strict=True)]
    row = retrieve(case["question"], sessions)
    ids = case["haystack_session_ids"]
    if len(ids) != len(sessions):
        raise ValueError("Unaligned session identifiers")
    gold = set() if case["question_id"].endswith("_abs") else set(case["answer_session_ids"])
    row.update(ordinal=ordinal, category=case["question_type"], gold_count=len(gold),
               missing_gold=len(gold - set(ids)))
    for arm in ARMS:
        data = row[arm]
        recalled = [ids[i] for i in data["indices"]]
        data.update(hits1=len(gold.intersection(recalled[:1])),
                    hits5=len(gold.intersection(recalled)), unique=len(set(recalled)))
    return row


def summary(rows):
    positive = [r for r in rows if r["gold_count"]]
    negative = [r for r in rows if not r["gold_count"]]
    out = dict(n=len(rows), answerable=len(positive), unanswerable=len(negative),
               missing_gold=sum(r["missing_gold"] for r in rows),
               sessions=sum(r["sessions"] for r in rows), input_bytes=sum(r["input_bytes"] for r in rows),
               build_ms=sum(r["build_ms"] for r in rows))
    for arm in ARMS:
        ranks = sorted(r[arm]["rank_ms"] for r in rows if "rank_ms" in r[arm])
        out[arm] = dict(failures=sum("error" in r[arm] for r in rows),
                        recall1=statistics.mean(r[arm]["hits1"]/r["gold_count"] for r in positive) if positive else None,
                        recall5=statistics.mean(r[arm]["hits5"]/r["gold_count"] for r in positive) if positive else None,
                        any5=sum(r[arm]["hits5"] > 0 for r in positive),
                        all5=sum(r[arm]["hits5"] == r["gold_count"] for r in positive),
                        unanswerable_nonempty=sum(bool(r[arm]["indices"]) for r in negative),
                        reads=sum(r[arm]["reads"] for r in rows),
                        read_bytes=sum(r[arm]["bytes"] for r in rows),
                        rank_p50_ms=statistics.median(ranks) if ranks else None,
                        rank_p95_ms=ranks[math.ceil(.95*len(ranks))-1] if ranks else None)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.name == "nt":
        import ctypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        if not api.SetPriorityClass(ctypes.c_void_p(-1), 0x4000):  # BELOW_NORMAL_PRIORITY_CLASS
            raise ctypes.WinError(ctypes.get_last_error())
    rows = []
    start = time.perf_counter()
    with args.dataset.open("rb") as stream:
        for ordinal, case in enumerate(ijson.items(stream, "item")):
            rows.append(evaluate(case, ordinal))
            if len(rows) % 50 == 0:
                print(len(rows), round(time.perf_counter()-start, 2), flush=True)
    report = dict(summary=summary(rows), categories={
        key: summary([r for r in rows if r["category"] == key])
        for key in sorted({r["category"] for r in rows})},
        seconds=round(time.perf_counter()-start, 3), rows=rows)
    args.output.write_text(json.dumps(report, ensure_ascii=False), encoding="utf8")
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    main()
