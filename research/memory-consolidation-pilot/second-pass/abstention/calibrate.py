"""Calibrate only on development data, then run one holdout comparison with the locked cutoff."""
import argparse, json, os, platform, statistics, sys,time
from importlib.metadata import version
from pathlib import Path
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[3]))
from contextrail.hybrid_ranker import LocalHybridRanker, RERANKER, EMBEDDING
def read(p):
    return json.loads(Path(p).read_text(encoding='utf-8-sig'))
def dump(p,x):
    with Path(p).open('x',encoding='utf-8') as f:json.dump(x,f,ensure_ascii=False,indent=2)
class Capture:
    def __init__(self,actual):
        self.actual=actual;self.last={}
    def rerank(self,q,docs,**kw):
        scores=list(self.actual.rerank(q,docs,**kw));self.last=dict(zip(docs,scores));return iter(scores)
def collect(runner,data):
    out=[]
    for qid,q in data['queries'].items():
        runner.cross.last={};t=time.perf_counter()
        ranking=runner.rank_passages(q,data['docs'],limit=3)
        out.append({'id':qid,'ranking':ranking,'raw_scores':{k:runner.cross.last[v] for k,v in data['docs'].items() if v in runner.cross.last},'ms':round(1000*(time.perf_counter()-t),3)})
    return out
def assess(rows,gold,cutoff=None):
    right=empty=spurious=miss=0
    for r in rows:
        ranking=[k for k in r['ranking'] if cutoff is None or r['raw_scores'][k]>=cutoff];goal=gold[r['id']]
        if goal is None:
            empty+=not ranking;spurious+=bool(ranking)
        else:
            right+=bool(ranking) and ranking[0]==goal;miss+=not ranking
    return dict(correct_top1=right,abstain_on_answerable=miss,correctly_empty=empty,spurious=spurious)
def main():
    p=argparse.ArgumentParser();p.add_argument('stage',choices=['develop','holdout']);p.add_argument('--cache',required=True);p.add_argument('--out',required=True);p.add_argument('--lock');a=p.parse_args()
    if Path(a.out).exists():raise ValueError('Fresh output path required')
    lock=None
    if a.stage=='holdout':
        if not a.lock:raise ValueError('development lock required')
        lock=read(a.lock)
    os.environ.pop('RAIL_MIN_RERANK_SCORE',None)
    runner=LocalHybridRanker(a.cache);t=time.perf_counter();runner._load();load=1000*(time.perf_counter()-t);runner.cross=Capture(runner.cross)
    split='development' if a.stage=='develop' else 'holdout'
    data=read(HERE/(split+'.json'));gold=read(HERE/(split+'-gold.json'))
    metadata={'platform':platform.system(),'cpu':platform.machine(),'fastembed':version('fastembed'),'onnxruntime':version('onnxruntime'),'embedding':EMBEDDING,'reranker':RERANKER,'threads':2,'provider':'CPUExecutionProvider','load_ms':round(load,3)}
    if a.stage=='develop':
        rows=collect(runner,data)
        grid=[dict(cutoff=x,**assess(rows,gold,x)) for x in [None,*range(-12,13)]]
        floor=min(grid[0]['correct_top1'],7)
        usable=[e for e in grid if e['correct_top1']>=floor]
        best=sorted(usable,key=lambda x:(-x['correctly_empty'],-x['correct_top1'],x['cutoff'] if x['cutoff'] is not None else -float('inf')))[0]
        v=best['cutoff']
        witness=next((r['id'] for r in rows if v is not None and gold[r['id']] is None and r['ranking'] and r['raw_scores'][r['ranking'][0]]<v),None)
        positive=next((r['id'] for r in rows if gold[r['id']] and r['ranking'] and r['ranking'][0]==gold[r['id']] and (v is None or r['raw_scores'][r['ranking'][0]]>=v)),None)
        out=dict(runtime=metadata,candidate_grid=grid,selected=best,minimum_dev_top1=floor,negative_witness=witness,positive_witness=positive,raw=rows)
        print(best,witness,positive)
    else:
        v=lock['selected']['cutoff']
        if v is not None:os.environ['RAIL_MIN_RERANK_SCORE']=str(v)
        calibrated=LocalHybridRanker(a.cache);calibrated.encoder=runner.encoder;calibrated.cross=runner.cross
        samples={k:[] for k in ('off','on')}
        for i,(qid,q) in enumerate(data['queries'].items()):
            modes=['off','on'] if i%2==0 else ['on','off']
            for mode in modes:samples[mode]+=collect(runner if mode=='off' else calibrated,{'queries':{qid:q},'docs':data['docs']})
        summary={k:dict(**assess(rs,gold),median_query_ms=statistics.median(r['ms'] for r in rs),min_query_ms=min(r['ms'] for r in rs),max_query_ms=max(r['ms'] for r in rs)) for k,rs in samples.items()}
        out=dict(runtime=metadata,locked_cutoff=v,summary=summary,raw=samples);print(summary)
    dump(a.out,out)
if __name__=='__main__':main()
