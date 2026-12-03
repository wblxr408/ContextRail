"""Frozen paired experiment. Only synthetic cases.json is used for retrieval and inference."""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from contextrail import Store, Target
from contextrail.evaluation.models import OpenAICompatibleModel
from contextrail.evidence_memory import consolidate, preload
from contextrail.models import Scope, canonical

def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def materials(c, suite, model):
    noise = suite["other_records"]
    ordered = [(f"misc-{(i+c['noise_start'])%len(noise)}", noise[(i+c["noise_start"])%len(noise)], None) for i in range(len(noise))]
    post = c["later_notes"]
    split = len(ordered) - post
    rows = ([("old", c["old"], None)] if c["old"] else []) + ordered[:split] + [("issued", c["new"], "old" if c["old"] else None)] + ordered[split:]
    scope = Scope("synthetic", "office", "pilot", c["id"])
    store = Store(":memory:")
    owner = store.create_task(scope, Target("writer","eval",model), "Preserve work records", allowed_providers=("eval",))
    store.register_reader(scope, owner, Target("reader","eval",model))
    states = {}
    incoming = []
    for name, text, replaced in rows:
        ref = store.put(scope,owner,name,text.encode("utf-8"),expected_revision=0)
        states[name] = store.add_task_state(scope,owner,kind="decision",text=text,sources=(ref,),supersedes=(states[replaced].id,) if replaced else ())
        incoming.append({"name":name,"text":text,"replaces":replaced})
    ceiling = suite["material_budget_utf8_bytes"]
    packet_a = {"order":"newest first","entries":[]}
    for row in reversed(incoming):
        alt={**packet_a,"entries":packet_a["entries"]+[row]}
        if len(canonical(alt).encode("utf-8"))<=ceiling:
            packet_a=alt
        else:
            break
    build = consolidate(store,scope,owner)
    packet_b = preload(store,scope,"reader",c["task"],budget=ceiling)
    store.close()
    return packet_a, packet_b,build

def invoke(c,arm,packet,model,suite):
    material=canonical(packet)
    body={"model":model,"temperature":0,"max_tokens":suite["output_token_cap"],
          "messages":[{"role":"system","content":suite["system"]},
                      {"role":"user","content":"Work records:\n"+material+"\nTask:\n"+c["task"]}]}
    started=time.monotonic()
    auth=OpenAICompatibleModel(base_url=os.environ["LLM_API_BASE"],api_key=os.environ["LLM_API_KEY"],model=model)
    req=urllib.request.Request(auth.endpoint,data=json.dumps(body).encode("utf-8"),
        headers={"Authorization":"Bearer "+auth.api_key,"Content-Type":"application/json"},method="POST")
    record={"case":c["id"],"arm":arm,"requested_model":model,"context_bytes":len(material.encode("utf-8")),
            "published_record_in_context":any(e["text"]==c["new"] for e in packet["entries"]),"messages":body["messages"]}
    try:
        with urllib.request.urlopen(req,timeout=90) as resp:
            data=json.load(resp)
            record["http_status"]=resp.status
            record["request_id"]=resp.headers.get("x-request-id") or data.get("id")
        msg=data["choices"][0]
        record.update(served_model=data.get("model"),fingerprint=data.get("system_fingerprint"),usage=data.get("usage"),finish_reason=msg.get("finish_reason"),text=msg["message"].get("content"))
    except urllib.error.HTTPError as exc:
        detail=exc.read(1024).decode("utf-8","replace")
        # Whitelist service error type/code only; never retain credentials or transport headers.
        try: err=json.loads(detail).get("error",{})
        except ValueError: err={}
        record.update(http_status=exc.code,failure={"type":err.get("type"),"code":err.get("code")})
    except Exception as exc:
        record["failure"]={"type":type(exc).__name__}
    record["latency_ms"]=round((time.monotonic()-started)*1000)
    return record

def grade(records, suite):
    gold=read(HERE/"gold.json")
    updated={c["id"] for c in suite["cases"] if c["old"]}
    for item in records:
        if "failure" in item: continue
        try: got=json.loads(item["text"])
        except (TypeError,ValueError): got={}
        if not isinstance(got,dict):got={}
        exp=gold[item["case"]]
        a=got.get("edition")==exp["edition"] and got.get("decision")==exp["decision"]
        value=got.get("value")
        whole=a and type(value) is int and value==exp["value"]
        item.update(latest_and_action=a, task_complete=whole)
    by_arm={}
    for arm in ("A","B"):
        rows=[r for r in records if r["arm"]==arm]
        valid=[r for r in rows if "failure" not in r]
        by_arm[arm]={"attempted":len(rows),"service_responses":len(valid),"revised_cases":len([r for r in valid if r["case"] in updated]),
                     "revised_adherence":sum(r["latest_and_action"] for r in valid if r["case"] in updated),
                     "all_current_adherence":sum(r["latest_and_action"] for r in valid),
                     "task_complete":sum(r["task_complete"] for r in valid),
                     "selected_current_record":sum(r["published_record_in_context"] for r in rows),
                     "input_tokens":sum(r["usage"]["prompt_tokens"] for r in valid),"output_tokens":sum(r["usage"]["completion_tokens"] for r in valid)}
    return by_arm

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--out",required=True)
    p.add_argument("--model")
    args=p.parse_args()
    out=HERE/args.out
    out.mkdir(exist_ok=False)
    suite=read(HERE/"cases.json")
    model=args.model or suite["model"]
    jobs=[]; builds={}
    for ix,c in enumerate(suite["cases"]):
        a,b,build=materials(c,suite,model)
        builds[c["id"]]=build
        order=[("A",a),("B",b)]
        if ix%2: order.reverse()
        jobs.extend((c,arm,packet,model,suite) for arm,packet in order)
    with ThreadPoolExecutor(max_workers=3) as pool:
        records=list(pool.map(lambda x:invoke(*x),jobs))
    results=grade(records,suite)
    write(out/"receipts.json",records);write(out/"builds.json",builds);write(out/"scores.json",results)
    print(json.dumps(results));print(Counter((r.get("http_status"),str(r.get("failure",{}))) for r in records))
if __name__=="__main__":
    main()
