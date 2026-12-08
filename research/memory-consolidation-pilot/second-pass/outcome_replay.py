"""Evaluate the shipped policies on the existing development/holdout split using local models."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from contextrail import Store, Target
from contextrail.evidence_memory import consolidate, preload
from contextrail.hybrid_ranker import LocalHybridRanker
from contextrail.memory_feedback import record_feedback
from contextrail.models import Scope
from contextrail.outcome_retrieval import set_share


def data(split):
    folder = HERE / 'abstention'
    return (json.loads((folder / f'{split}.json').read_text(encoding='utf-8')),
            json.loads((folder / f'{split}-gold.json').read_text(encoding='utf-8')))


def bank(store, scope, lease, docs):
    notes = []
    for name, line in docs.items():
        source = store.put(scope,lease,name,line.encode(),expected_revision=0)
        notes.append(store.add_task_state(scope,lease,kind='decision',text=line,sources=(source,)).id)
    consolidate(store,scope,lease)
    return notes


def evaluate(store, model):
    scope = Scope('local','evaluation','fixed','library')
    later = replace(scope,task='holdout')
    owner = Target('owner','host','fixed')
    lease = store.create_task(scope,owner,'evaluate evidence selection',allowed_providers=('host',))
    store.create_task(later,Target('reader','host','fixed'),'retrieve shared originals',allowed_providers=('host',))
    set_share(store,scope,lease,later.task,'grant')
    dev, gold = data('development')
    notes = bank(store,scope,lease,dev['docs'])
    observations = 0
    for qid, query in dev['queries'].items():
        for route, ranker in [('lexical', None), ('semantic', model)]:
            packet = preload(store,scope,'owner',query,ranker=ranker,form='compact')
            if not packet['evidence']:
                continue
            selected = packet['evidence'][0]
            correct = selected['text'] == dev['docs'].get(gold[qid])
            delivery = f'{qid}-{route}'
            proof = store.put(scope,lease,delivery,json.dumps(dict(case=qid,selected=selected['ref'],
                              expected=gold[qid],correct=correct)).encode(),expected_revision=0)
            args = dict(delivery=delivery,refs=[selected['ref']])
            record_feedback(store,scope,lease,'delivered',receiver='owner',route=route,retrieval_query=query,**args)
            record_feedback(store,scope,lease,'used',observation=proof,**args)
            record_feedback(store,scope,lease,'outcome',observation=proof,result='success' if correct else 'failure',**args)
            observations += 1
    for note in notes:
        store.archive_task_state(scope,lease,note)
    holdout, gold = data('holdout')
    bank(store,scope,lease,holdout['docs'])
    by_text = {line:key for key,line in holdout['docs'].items()}
    rows = []
    for case,query in holdout['queries'].items():
        row = dict(case=case,expected=gold[case])
        for policy in ('baseline','outcome'):
            packet = preload(store,later,'reader',query,source_task=scope.task,form='compact',
                             ranker=model,policy=policy)
            entries = packet['evidence']
            row[policy] = by_text[entries[0]['text']] if entries else None
        rows.append(row)
    metrics = {policy:dict(correct_first=sum(r[policy]==r['expected'] for r in rows if r['expected']),
                           correctly_empty=sum(r[policy] is None for r in rows if r['expected'] is None))
               for policy in ('baseline','outcome')}
    return dict(evaluation='synthetic development feedback, disjoint holdout documents and queries',
                development_queries=len(dev['queries']),attributed_outcomes=observations,
                answerable=sum(bool(r['expected']) for r in rows),unanswerable=sum(r['expected'] is None for r in rows),
                minimum_rerank_score=model.min_rerank_score,metrics=metrics,rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-cache', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder, Store(Path(folder)/'test.db') as store:
        print(json.dumps(evaluate(store,LocalHybridRanker(args.model_cache,min_rerank_score=-1)),indent=2))
