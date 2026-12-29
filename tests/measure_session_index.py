"""Evaluate the optional session index against the measured plain role scan.

The reference file is the per-question output of measure_lme_retrieval.py.
Only the official question and the visible role/content fields enter search.
"""
import argparse
import json
import math
from pathlib import Path
import statistics
import sys
from time import perf_counter_ns
import tracemalloc

import ijson

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contextrail.session_retrieval import SessionIndex


def measure(case, reference, ordinal):
    if reference['ordinal'] != ordinal:
        raise ValueError("Reference rows are out of order")
    sessions = [[dict(role=t['role'], content=t['content']) for t in turns]
                for turns in case['haystack_sessions']]
    question = case['question']
    start = perf_counter_ns()
    index = SessionIndex(sessions)
    built = perf_counter_ns()
    ranking = index.search(question)
    end = perf_counter_ns()
    ids = case['haystack_session_ids']
    gold = set() if case['question_id'].endswith('_abs') else set(case['answer_session_ids'])
    retrieved = [ids[i] for i in ranking]
    row = dict(ordinal=ordinal, build_ms=(built-start)/1e6, query_ms=(end-built)/1e6,
               prefix_equal=ranking == reference['role']['indices'], gold=len(gold),
               hits1=len(gold.intersection(retrieved[:1])), hits5=len(gold.intersection(retrieved)),
               indices=ranking)
    if ordinal % 25 == 0:
        # Keep allocation tracing entirely out of timed samples.
        del index
        tracemalloc.start()
        try:
            if SessionIndex(sessions).search(question) != ranking:
                raise AssertionError("Unstable index retrieval")
            row['peak_bytes'] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return row


def stats(values):
    return [statistics.median(values), sorted(values)[math.ceil(.95*len(values))-1]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', type=Path)
    parser.add_argument('reference', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    reference = json.loads(args.reference.read_bytes())['rows']
    with args.dataset.open('rb') as stream:
        rows = [measure(case, ref, i) for i, (case, ref) in enumerate(
            zip(ijson.items(stream, 'item'), reference, strict=True))]
    positive = [r for r in rows if r['gold']]
    summary = dict(n=len(rows), equal_rankings=sum(r['prefix_equal'] for r in rows),
                   recall1=statistics.mean(r['hits1']/r['gold'] for r in positive),
                   recall5=statistics.mean(r['hits5']/r['gold'] for r in positive),
                   any5=sum(r['hits5'] > 0 for r in positive),
                   all5=sum(r['hits5'] == r['gold'] for r in positive),
                   negative_nonempty=sum(bool(r['indices']) for r in rows if not r['gold']),
                   build_ms=stats([r['build_ms'] for r in rows]),
                   query_ms=stats([r['query_ms'] for r in rows]),
                   cold_ms=stats([r['build_ms'] + r['query_ms'] for r in rows]),
                   peak_bytes=stats([r['peak_bytes'] for r in rows if 'peak_bytes' in r]))
    args.output.write_text(json.dumps(dict(summary=summary, rows=rows)), encoding='utf8')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
