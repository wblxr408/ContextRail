"""Read one published Bridge rule for an explicitly bound Rail task. No local snapshot cache."""
import argparse
from dataclasses import asdict
import json
import os
import sys
from urllib import error, parse, request
from .errors import AccessDenied,BudgetExceeded,InvalidRequest,NotFound,RailError,Unavailable
from .models import Scope,canonical

TOOL={'name':'context.organization_rule','description':'Read an exact organizational rule version from the host-bound Bridge project. A historical reference returns status only.',
      'input_schema':{'type':'object','properties':{'rule':{'type':'string','minLength':1,'maxLength':240},'version':{'type':'integer','minimum':1},'budget':{'type':'integer','minimum':1}},
                      'required':['rule','version'],'additionalProperties':False}}
class FixedOrigin(request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None

def binding(scope):
    value=os.environ.get('RAIL_ORG_BRIDGE')
    if not value:return None
    try:b=json.loads(value)
    except ValueError:raise InvalidRequest('Invalid host Bridge binding.') from None
    if not isinstance(b,dict) or set(b)!={'rail_scope','team','scope','endpoint'}:
        raise InvalidRequest('Incomplete host Bridge binding.')
    if b['rail_scope']!=asdict(scope):return None
    if not all(isinstance(b[k],str) and b[k].strip() for k in ('endpoint','team','scope')):raise InvalidRequest('Invalid Bridge binding.')
    try:
        url=parse.urlsplit(b['endpoint']);_ = url.port
    except ValueError:raise InvalidRequest('Malformed Bridge endpoint.') from None
    if not url.netloc or url.username or url.password or url.query or url.fragment or url.path not in ('','/') or not (url.scheme=='https' or url.scheme=='http' and url.hostname in ('127.0.0.1','localhost','::1')):
        raise InvalidRequest('A fixed HTTPS or loopback authority is required.')
    return b

def read_published(scope,rule,version,*,budget=16384):
    if not isinstance(scope,Scope) or not isinstance(rule,str) or not 1<=len(rule)<=240 or rule!=rule.strip() or type(version) is not int or not 0<version<2**63 or type(budget) is not int or not 0<budget<=65536:
        raise InvalidRequest('Expected a pinned rule, version and valid byte budget.')
    b=binding(scope)
    token=os.environ.get('BRIDGE_MEMBER_TOKEN','')
    if not b or not token or any(ord(c)<33 or ord(c)>126 for c in token):raise AccessDenied('No Bridge authority for this Rail task.')
    origin=b['endpoint'].rstrip('/')
    req=request.Request(origin+'/api',data=canonical({'action':'rule-read','data':{'scope':b['scope'],'rule':rule,'version':version}}).encode(),
                        headers={'Origin':origin,'Authorization':'Bearer '+token,'Content-Type':'application/json','Accept':'application/json'})
    try:
        with request.build_opener(FixedOrigin).open(req,timeout=5) as resp:
            if resp.headers.get_content_type()!='application/json':raise Unavailable('Invalid Bridge response format.')
            raw=resp.read(65537)
        if len(raw)>65536:raise Unavailable('Oversized Bridge response.')
        data=json.loads(raw)
    except error.HTTPError as exc:
        if exc.code in (401,403):raise AccessDenied('Bridge denied this reference.') from None
        if exc.code==404:raise NotFound('Published rule version not found.') from None
        raise Unavailable('Bridge could not serve this version.') from None
    except (OSError,UnicodeError,ValueError,error.URLError):raise Unavailable('Bridge authority unavailable.') from None
    ref=dict(schema='context-bridge.rule.v1',team=b['team'],scope=b['scope'],rule=rule,version=version)
    if not isinstance(data,dict) or type(data.get('version')) is not int or any(data.get(k)!=v for k,v in ref.items()) or data.get('status') not in ('active','withdrawn','superseded'):
        raise AccessDenied('Bridge returned a different authority, version or status.')
    out=dict(ref,status=data['status'])
    if data['status']=='active':
        if not isinstance(data.get('text'),str) or not data['text'].strip() or data.get('evidence') not in ('recorded','unknown') or (data['evidence']=='recorded' and (not isinstance(data.get('source'),str) or not data['source'].strip())):
            raise Unavailable('Incomplete rule response.')
        out.update(text=data['text'],source=data.get('source') if data['evidence']=='recorded' else None,evidence=data['evidence'])
    if len(canonical(out).encode('utf8'))>budget:raise BudgetExceeded('The complete rule does not fit the requested budget.')
    return out

def call(tools,arguments):
    tools.store.session(tools.scope,tools.session_id)
    tools._keys(arguments,required={'rule','version'},optional={'budget'})
    budget=arguments.get('budget',min(16384,tools.max_read_bytes))
    if type(budget) is not int or budget>tools.max_read_bytes:raise InvalidRequest('Budget exceeds host limit.')
    return read_published(tools.scope,arguments['rule'],arguments['version'],budget=budget)

def main():
    p=argparse.ArgumentParser(description='Read a published organization rule at an exact version')
    for k in ('tenant','project','branch','task'):p.add_argument('--'+k,required=True)
    p.add_argument('--budget',type=int,default=16384);p.add_argument('rule');p.add_argument('version',type=int)
    a=p.parse_args()
    try:
        out=read_published(Scope(a.tenant,a.project,a.branch,a.task),a.rule,a.version,budget=a.budget)
    except RailError as exc:
        print(json.dumps({'error':exc.code,'message':str(exc)}),file=sys.stderr);return 1
    sys.stdout.buffer.write(canonical(out).encode('utf8'));return 0
if __name__=='__main__':raise SystemExit(main())
