"""Replay a real Rail CLI -> Bridge HTTP lifecycle and validate both public formats.

The validation packages are used by this opt-in script only. It generates temporary
credentials and a disposable SQLite registry; no account or running service is used.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from urllib import request

RAIL=Path(__file__).resolve().parents[1]
PROV='https://www.w3.org/submissions/prov-json/schema'
OL='https://openlineage.io/spec/2-0-2/OpenLineage.json'
SCHEMAS={'prov-schema.json':PROV,'OpenLineage.json':OL}


def schemas(folder):
    result={}
    for name,url in SCHEMAS.items():
        if folder:
            result[name]=json.loads((folder/name).read_bytes())
        else:
            with request.urlopen(url,timeout=20) as resp:
                result[name]=json.load(resp)
    return result


def demanded(test,message):
    if not test:
        raise AssertionError(message)


def validate_exports(prov,ol,specs,expected):
    from jsonschema import Draft4Validator,Draft202012Validator
    from referencing import Registry,Resource
    from prov.model import ProvDocument,ProvUsage,ProvDerivation,ProvGeneration,ProvAssociation
    ds=prov['document']
    Draft4Validator(specs['prov-schema.json'],format_checker=Draft4Validator.FORMAT_CHECKER).validate(ds)
    parsed=ProvDocument.deserialize(content=json.dumps(ds),format='json')
    counts={cls.__name__:len(list(parsed.get_records(cls))) for cls in (ProvUsage,ProvDerivation,ProvGeneration,ProvAssociation)}
    demanded(list(counts.values())==[1,1,3,3],'PROV parser lost a used, derived, generated or associated relation')
    rule_entity=next(k for k,v in ds['entity'].items() if v.get('cb:version')==1)
    used=next(iter(ds['used'].values()))
    demanded(used['prov:entity']==rule_entity,'PROV use did not identify the applied rule version')
    demanded(sum(v.get('cb:evidence')=='unknown' for v in ds['entity'].values())==1,'PROV lost the unlinked result')
    ol_schema=specs['OpenLineage.json']
    registry=Registry().with_resource(OL,Resource.from_contents(ol_schema))
    validator=Draft202012Validator({'$ref':OL+'#/$defs/JobEvent'},registry=registry,format_checker=Draft202012Validator.FORMAT_CHECKER)
    for event in ol['events']:
        validator.validate(event)
        demanded(event['schemaURL']==OL+'#/$defs/JobEvent' and 'run' not in event,'Design lineage was mislabeled as a run')
    demanded(sorted(len(e['inputs']) for e in ol['events'])==[0,1,1],'Exported input relationships disagree with the registry')
    demanded('references' in ol,'Encoded OpenLineage dataset names have no readable references mapping')
    refs=ol['references']
    demanded(all(v['team']==expected['team'] and v['scope']==expected['scope'] for v in refs.values()),'Unscoped identifier mapping')
    activities=set(); results={}; links=set()
    for event in ol['events']:
        job=refs[event['job']['name']]
        demanded(job['kind']=='activity','Invalid OL job mapping')
        activities.add((job['task'],job['result']))
        produced,=event['outputs']
        out=refs[produced['name']]
        demanded(out['kind']=='result' and (out['task'],out['result'])==(job['task'],job['result']),'Job result mapping failed')
        results[out['result']]=out
        for incoming in event['inputs']:
            source=refs[incoming['name']]
            links.add((source['kind'],source.get('rule',source.get('result')),source.get('version'),out['result']))
    demanded(activities=={('submit','凭证@1'),('report','月报@1'),('separate','未关联@1')},'Output identities are incomplete')
    demanded(links=={('rule',expected['rule'],1,'凭证@1'),('result','凭证@1',None,'月报@1')},'Rule use and derived result were conflated')
    demanded([refs[k]['result'] for k in ol['unknown_inputs']]==['未关联@1'],'Unknown inputs are not explicitly mapped')
    demanded(results['未关联@1']['input_coverage']=='unknown' and results['月报@1']['input_coverage']=='recorded_links_only','Missing lineage was misrepresented as complete')
    return {'prov_schema':'W3C submission Draft-04','prov_parser_records':counts,
            'jobevent_schema':'OpenLineage 2-0-2 #/$defs/JobEvent','schema_valid_job_events':len(ol['events']),
            'readable_references':len(refs),'explicit_unknown_results':len(ol['unknown_inputs'])}


def replay(bridge,specs):
    sys.path.insert(0,str(bridge.resolve()/'app'))
    from org_web import make_server
    team,scope,rule='office','财务/出差','差旅凭据'
    rail_scope={'tenant':'local','project':'integration','branch':'validation','task':'expense'}
    with tempfile.TemporaryDirectory(prefix='bridge-rail-acceptance-') as temp:
        with make_server(Path(temp)/'registry.sqlite',0) as server:
            db=server.registry
            origin='http://127.0.0.1:'+str(server.server_port)
            worker=Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                tokens={name:db.enroll(team,name,'reviewer' if name=='reviewer' else 'member')['token'] for name in ('owner','reviewer','stranger')}
                db.access_admin('project',team=team,scope=scope)
                def grant(member,level):
                    db.access_admin('grant',team=team,scope=scope,subject_type='member',subject=member,level=level)
                grant('owner','write');grant('reviewer','review')
                tokens['agent']=db.assign_agent(team,'expense-agent','owner',scope)['token']
                def http(actor,action,**payload):
                    req=request.Request(origin+'/api',data=json.dumps({'action':action,'data':payload}).encode(),
                        headers={'Authorization':'Bearer '+tokens[actor],'Origin':origin,'Content-Type':'application/json'})
                    with request.urlopen(req,timeout=8) as response:
                        return json.load(response)
                def rail(actor,version,budget=16384,expect_error=None):
                    env=dict(os.environ,RAIL_ORG_BRIDGE=json.dumps(dict(rail_scope=rail_scope,endpoint=origin,team=team,scope=scope)),
                             BRIDGE_MEMBER_TOKEN=tokens[actor],PYTHONIOENCODING='utf-8')
                    args=[sys.executable,'-m','contextrail.org_knowledge']
                    for k,v in rail_scope.items():args.extend(['--'+k,v])
                    result=subprocess.run(args+['--budget',str(budget),rule,str(version)],cwd=RAIL,env=env,capture_output=True,timeout=15)
                    if expect_error:
                        demanded(result.returncode!=0 and json.loads(result.stderr)['error']==expect_error,
                                 f'Expected a {expect_error} read for {actor}')
                        return None
                    if result.returncode:
                        raise RuntimeError(result.stderr.decode('utf-8','replace')[:350])
                    data=result.stdout.rstrip(b'\r\n')
                    demanded(len(data)<=budget,'Actual Rail UTF-8 output exceeded the acceptance budget')
                    return json.loads(data)
                def propose(base,text):
                    return http('owner','propose-reviewed',rule=rule,scope=scope,base=base,text=text,
                        source='差旅手册 §13' if base==0 else '差旅手册 §13 修订版',source_text=text,quote=text,
                        operation='办理差旅报销',outside_operation='购买办公桌',outcome='review',fact_at='2026-12-01T09:00:00+08:00')
                def uses():
                    return len(http('owner','view')['uses'])
                propose(0,'报销时须提供车票。')
                rail('owner',1,expect_error='not_found')
                http('reviewer','publish',rule=rule,version=1)
                human=rail('owner',1)
                actor=rail('agent',1)
                demanded(human==actor and actor['text']=='报销时须提供车票。','Granted readers disagree on published text')
                actual=len(json.dumps(human,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf8'))
                rail('agent',1,actual);rail('owner',1,actual-1,'budget_exceeded')
                rail('stranger',1,expect_error='access_denied')
                demanded(uses()==0,'A read manufactured a use record')
                http('owner','use',scope=scope,rule=rule,version=1,task='submit',result='凭证@1')
                http('owner','result',scope=scope,task='report',result='月报@1')
                http('owner','derive',scope=scope,parent_task='submit',parent_result='凭证@1',task='report',result='月报@1')
                http('owner','result',scope=scope,task='separate',result='未关联@1')
                propose(1,'报销时须同时提供车票和签批。')
                http('reviewer','publish',rule=rule,version=2)
                retired=rail('agent',1)
                demanded(retired['status']=='superseded' and 'text' not in retired,'Old rule text escaped')
                demanded(rail('agent',2)['text']=='报销时须同时提供车票和签批。','Reader returned stale rule')
                http('reviewer','withdraw',rule=rule,version=2,reason='临时政策到期')
                withdrawn=rail('owner',2)
                demanded(withdrawn['status']=='withdrawn' and 'text' not in withdrawn,'Withdrawn rule text escaped')
                demanded(uses()==1,'A later read changed the explicitly recorded use')
                grant('owner','none')
                rail('owner',1,expect_error='access_denied');rail('agent',1,expect_error='access_denied')
                demanded(rail('reviewer',1)['status']=='superseded','Unrelated authorized reviewer was blocked')
                prov=http('reviewer','lineage-export',scope=scope,format='prov-json')
                ol=http('reviewer','lineage-export',scope=scope,format='openlineage')
                return {'transport':'real local Bridge HTTP; distinct Rail CLI processes','human_and_sponsored_agent':True,
                    'exact_version_bytes':actual,'after_read_uses':0,'after_explicit_use_and_rereads':1,
                    'historical_statuses':[retired['status'],withdrawn['status']],'revoked_owner_and_agent_denied':True,
                    **validate_exports(prov,ol,specs,dict(team=team,scope=scope,rule=rule))}
            finally:
                server.shutdown()
                worker.join(timeout=5)


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--bridge-checkout',required=True,type=Path)
    cli.add_argument('--schema-dir',type=Path,help='Offline original schemas named prov-schema.json and OpenLineage.json')
    args=cli.parse_args()
    print(json.dumps(replay(args.bridge_checkout,schemas(args.schema_dir)),ensure_ascii=False,indent=2))
