"""Post-hoc replay. Compare against the locked primary trial at identical depth."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from measure_session_upgrade import ROOT, ARMS, measure, metrics, costs, paired


def run(dataset, output):
    import ijson
    ref = json.loads((ROOT/'research/session-upgrade-20261230/results.json').read_bytes())['rows']
    rows = []
    with dataset.open('rb') as stream:
        for i,(case,old) in enumerate(zip(ijson.items(stream,'item'),ref,strict=True)):
            sessions = [[dict(role=t['role'],content=t['content']) for t in turns]
                        for turns in case['haystack_sessions']]
            arms = ('role', 'fusion') if i%2 else ('fusion', 'role')
            replay = {arm:measure(sessions,case['question'],arm,i%25==0) for arm in arms}
            result = replay['fusion']
            if replay['role']['indices'] != old['role']['indices']:
                raise ValueError(f'Role baseline changed at {i}')
            indices = result['indices']
            assert i==old['ordinal'] and case['question_type']==old['category']
            assert indices[:1]==old['topic']['indices'][:1] and len(set(indices))==len(indices)<=5
            ids = case['haystack_session_ids']
            gold = set() if case['question_id'].endswith('_abs') else set(case['answer_session_ids'])
            assert len(gold)==old['gold']
            for k in (1,5):
                result[f'hits{k}'] = len(gold.intersection(ids[j] for j in indices[:k]))
            rows.append({**old,'role':{**old['role'],**replay['role']},'topic':result})

    def describe(sample):
        preferences = [r for r in sample if r['category']=='single-session-preference']
        changes = {}
        for arm in ARMS:
            diffs = [r['topic']['hits5']-ref[r['ordinal']][arm]['hits5'] for r in preferences]
            changes[arm] = dict(wins=diffs.count(1),losses=diffs.count(-1))
        positive = [r for r in sample if r['gold']]
        return dict(metrics=metrics(sample)['topic'], preference=metrics(preferences)['topic'],
                    changes=changes,exploratory_paired=paired(positive))

    out = dict(full=describe(rows),development=describe(rows[::4]),
               held=describe([r for r in rows if r['ordinal']%4]),costs=costs(rows))
    print(json.dumps(out,indent=2))
    out['costs']['fusion'] = out['costs'].pop('topic')
    out['rows'] = [dict(ordinal=r['ordinal'],role=r['role'],fusion=r['topic']) for r in rows]
    output.write_text(json.dumps(out,separators=(',',':')),encoding='utf8')


if __name__=='__main__':
    run(Path(sys.argv[1]), Path(sys.argv[2]))
