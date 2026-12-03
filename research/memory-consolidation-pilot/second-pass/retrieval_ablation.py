"""Fixed-candidate retrieval ablation, CPU/offline. The final strategy calls Rail itself."""
import argparse
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import time
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[2]))
import numpy as np
from contextrail.hybrid_ranker import LocalHybridRanker, EMBEDDING, RERANKER
from contextrail.semantic import _terms

def read(name):return json.loads((HERE/name).read_text(encoding="utf-8-sig"))
def lexical(q,docs):
    keys=sorted(docs);value={}
    for t in sorted(set(_terms(q))):
        hit=[k for k in keys if t in docs[k].casefold()]
        if not hit:continue
        weight=math.log1p((len(keys)-len(hit)+.5)/(len(hit)+.5))
        for k in hit:value[k]=value.get(k,0)+weight
    return sorted(value,key=lambda k:(-value[k],k))
def dense(q,docs,runner):
    keys=sorted(docs)
    v=np.asarray(list(runner.encoder.embed([q]+[docs[k] for k in keys],batch_size=8)));norm=np.linalg.norm(v,axis=1)
    vals=dict(zip(keys, (v[1:]@v[0])/np.maximum(norm[1:]*norm[0],1e-12)))
    return sorted((k for k in keys if vals[k]>=.20),key=lambda k:(-vals[k],k))
def rrf(q,docs,runner):
    value={}
    for order in (lexical(q,docs),dense(q,docs,runner)):
        for n,k in enumerate(order[:8],1):value[k]=value.get(k,0)+1/(60+n)
    return sorted(value,key=lambda k:(-value[k],k))[:8]
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--cache",required=True)
    parser.add_argument("--out",required=True)
    args=parser.parse_args(); dest=Path(args.out)
    if dest.exists():raise RuntimeError("Use a new result path")
    cases=read("retrieval-cases.json");docs=cases['library'];queries=cases['queries']
    runner=LocalHybridRanker(args.cache);start=time.perf_counter();runner._load();load=time.perf_counter()-start
    funcs={"lexical":lambda q:lexical(q,docs),"dense":lambda q:dense(q,docs,runner),
           "rrf":lambda q:rrf(q,docs,runner),"rerank":lambda q:runner.rank_passages(q,docs,limit=3)}
    receipts=[]
    for i,(qid,q) in enumerate(queries.items()):
        # Counterbalance methods to limit systematic temperature/cache/order effects on timing.
        order=list(funcs);order=order[i%4:]+order[:i%4]
        for method in order:
            t=time.perf_counter();ranking=funcs[method](q)[:3]
            receipts.append({"id":qid,"strategy":method,"top3":ranking,"ms":round(1000*(time.perf_counter()-t),3)})
    gold=read("retrieval-gold.json")
    for row in receipts:
        need=gold[row['id']]['gold'];rank=next((i for i,k in enumerate(row['top3'],1) if k in need),None)
        row.update(gold=need,category=gold[row['id']]['type'],gold_rank=rank)
    summary={}
    for method in funcs:
        rows=[r for r in receipts if r['strategy']==method];pos=[r for r in rows if r['gold']];neg=[r for r in rows if not r['gold']]
        summary[method]={"answerable":len(pos),"hit_at_1":sum(r['gold_rank']==1 for r in pos),"hit_at_3":sum(bool(r['gold_rank']) for r in pos),
                         "mrr_at_3":sum(1/r['gold_rank'] if r['gold_rank'] else 0 for r in pos)/len(pos),
                         "unanswerable":len(neg),"correctly_empty":sum(not r['top3'] for r in neg),"ms_median":statistics.median(r['ms'] for r in rows),
                         "ms_min":min(r['ms'] for r in rows),"ms_max":max(r['ms'] for r in rows)}
    out={"models":{"dense":EMBEDDING,"cross":RERANKER,"dense_local_variant":Path(os.environ.get('RAIL_DENSE_PATH') or '').name,"cross_local_variant":Path(os.environ.get('RAIL_CROSS_PATH') or '').name},
         "runtime":{"platform":platform.system(),"arch":platform.machine(),"provider":"CPUExecutionProvider","threads":2,"python":platform.python_version(),"fastembed":version("fastembed"),"onnxruntime":version("onnxruntime"),"model_load_ms":round(load*1000,3)},
         "summary":summary,"queries":receipts}
    with dest.open("x",encoding="utf-8") as f:json.dump(out,f,ensure_ascii=False,indent=2)
    print(json.dumps(summary),flush=True)
if __name__=='__main__':main()
