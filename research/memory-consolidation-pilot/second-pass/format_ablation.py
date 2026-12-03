"""Concurrent paired provider requests over a frozen evidence set, with no gold input."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import json
import os
import sys
import time
import urllib.request
import urllib.error
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[2]))
from contextrail.evidence_memory import compact_packet
from contextrail.evaluation.models import OpenAICompatibleModel
from contextrail.models import canonical

def get(path):return json.loads(path.read_text(encoding='utf-8-sig'))
def call(spec):
    row,body=spec
    client=OpenAICompatibleModel(base_url=os.environ["LLM_API_BASE"],api_key=os.environ["LLM_API_KEY"],model=body["model"])
    req=urllib.request.Request(client.endpoint,data=json.dumps(body).encode('utf-8'),headers={"Content-Type":"application/json","Authorization":"Bearer "+client.api_key},method='POST')
    t=time.perf_counter()
    try:
        with urllib.request.urlopen(req,timeout=100) as response:
            data=json.load(response);row.update(http=response.status,request_id=response.headers.get("x-request-id") or data.get("id"))
        msg=data["choices"][0]
        row.update(served_model=data.get("model"),fingerprint=data.get("system_fingerprint"),text=msg["message"].get("content"),finish_reason=msg.get("finish_reason"),usage=data.get("usage"))
    except urllib.error.HTTPError as ex:
        row.update(http=ex.code,failure=type(ex).__name__)
    except Exception as ex:row.update(failure=type(ex).__name__)
    row["latency_ms"]=round(1000*(time.perf_counter()-t))
    return row

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--out',required=True);out=Path(ap.parse_args().out)
    if out.exists():raise ValueError('Choose a fresh output file')
    suite=get(HERE.parent/'cases.json')
    model=suite['model'];source=get(HERE.parent/'first-run/receipts.json');index={c['id']:c for c in suite['cases']}
    budget=suite['material_budget_utf8_bytes'];jobs=[];pairs={}
    for ix,earlier in enumerate(r for r in source if r['arm']=='B'):
        cid=earlier['case'];task=index[cid];user=earlier['messages'][1]['content']
        prefix='Work records:\n';suffix='\nTask:\n'+task['task']
        if not user.startswith(prefix) or not user.endswith(suffix):raise ValueError('Historical packet boundary changed')
        full=json.loads(user[len(prefix):-len(suffix)])
        compact=compact_packet(full)
        lines=[e['text'] for e in full['entries']]
        if lines!=[e['text'] for e in compact['evidence']]:raise ValueError('Projection changed ordered evidence; do not compare formats.')
        order=[('P',full),('Q',compact)]
        if ix%2:order.reverse()
        pairs[cid]={"ordered_original_texts":lines,"source":"first-run B"}
        for group,packet in order:
            material=canonical(packet)
            if len(material.encode())>budget:raise ValueError('Packet exceeded fixed material budget')
            messages=[{"role":"system","content":suite["system"]},{"role":"user","content":prefix+material+suffix}]
            body={"model":model,"temperature":0,"max_tokens":suite["output_token_cap"],"messages":messages}
            row={"case":cid,"arm":group,"requested_model":model,"material_bytes":len(material.encode()),"input_message_text_bytes":sum(len(m["content"].encode()) for m in messages),
                 "request_json_bytes":len(json.dumps(body).encode()),"messages":messages}
            jobs.append((row,body))
    with ThreadPoolExecutor(max_workers=3) as pool:rows=list(pool.map(call,jobs))
    gold=get(HERE.parent/'gold.json');summary={}
    for r in rows:
        if "failure" in r:continue
        try: prediction=json.loads(r["text"])
        except (ValueError,TypeError):prediction={}
        if not isinstance(prediction,dict):prediction={}
        exp=gold[r["case"]];v=prediction.get('value')
        e=prediction.get('edition')==exp['edition'];a=prediction.get('decision')==exp['decision'];n=type(v) is int and v==exp['value']
        r.update(edition_correct=e,action_correct=a,value_correct=n,adherence=e and a,complete=e and a and n)
    for arm in ('P','Q'):
        subset=[r for r in rows if r['arm']==arm and 'failure' not in r];revised=[r for r in subset if index[r['case']]['old']]
        summary[arm]={"responses":len(subset),"revised_n":len(revised),"revised_adherence":sum(r['adherence'] for r in revised),
                      **{f:sum(r[f] for r in subset) for f in ['edition_correct','action_correct','value_correct','adherence','complete','material_bytes','input_message_text_bytes','request_json_bytes']},
                      "input_tokens":sum(r['usage']['prompt_tokens'] for r in subset),"output_tokens":sum(r['usage']['completion_tokens'] for r in subset)}
    with out.open('x',encoding='utf-8') as f:json.dump({"source":"first-run/receipts.json B material only","pairs":pairs,"summary":summary,"replies":rows},f,ensure_ascii=False,indent=2)
    print(summary,flush=True)
if __name__=='__main__':main()
