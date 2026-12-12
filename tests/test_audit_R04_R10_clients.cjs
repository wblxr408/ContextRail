'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const dashboard=require('../contextrail/ui_static/research-data.js');
const source=fs.readFileSync(require.resolve('../contextrail/ui_static/research.js'),'utf8');
const settle=()=>new Promise(setImmediate);

class Element {
  constructor(){
    this.children=[]; this.value=''; this.checked=false; this.dataset={};
    this.parentElement={}; this.classList={add(){},remove(){},toggle(){}};
  }
  append(...children){this.children.push(...children);}
  replaceChildren(...items){this.children=items;}
  focus(){}
  reset(){}
  setAttribute(name,value){this[name]=value;}
}
async function browser(detailA={}){
  const elements={},listeners={},timers=new Set(),requests=[];
  const get=id=>elements[id]??=new Element();
  const filters=['all','continue','completed'].map(key=>{
    const b=new Element(); b.dataset.filter=key; return b;
  });
  const on=(event,fn)=>{listeners[event]=fn;};
  const document={hidden:false,addEventListener:on,getElementById:get,createElement:()=>new Element(),
    querySelectorAll:()=>filters};
  const window={BridgeDashboard:dashboard,addEventListener:on};
  const a={id:'a',status:'running',query:'test',created_at:'2026-11-04',version:1,can_resume:false,resume_reason:'active_worker'};
  const b={...a,id:'b',status:'completed',resume_reason:'terminal'};
  const success={input_tokens:21,output_tokens:4,otari:{cost_usd:'0.010000'}};
  const detail={steps:[{name:'answer',state:'completed',arguments:{role:'answer'},result:{usage:success}}],
    sources:[],billing_attempts:[
      {call_id:1,step:'answer',state:'succeeded',usage:success},
      {call_id:2,step:'review',state:'failed',usage:{otari:{cost_usd:'0.002354'}}},
      {call_id:3,step:'review',state:'failed',usage:{}}]};
  async function fetch(path,options={}){
    const u=new URL(path,'http://localhost');
    const route=u.pathname.slice('/api/research'.length);
    const query=u.searchParams;
    requests.push({route,query,method:options.method||'GET',body:options.body});
    const reply=data=>({ok:true,json:async()=>structuredClone(data)});
    if(route==='/settings')return reply({available:true,credential_ready:true,models:{},official_domains:[]});
    if(route==='/tasks' && options.method==='POST')return reply({id:'a'});
    if(route==='/tasks'){
      if(!query.has('limit'))return reply([a]);
      const done=query.get('status')==='completed';
      const first=!done&&query.get('cursor')!=='older:1';
      return reply({items:first?[a]:[b],next_cursor:first?'older:1':null,total:done?1:2,
        unassigned_billing:{calls:8,known_cost_usd:'0.009151',unpriced:0}});
    }
    if(route==='/tasks/a/progress')return reply(a);
    if(route==='/tasks/a')return reply({...a,...detail,...detailA});
    if(route==='/tasks/b')return reply({...b,...detail});
    if(route==='/tasks/a/rebind'){Object.assign(a,{status:'pending',version:3,can_resume:true,resume_reason:null});}
    return reply({id:'a'});
  }
  vm.runInNewContext(source,{window,document,URL,URLSearchParams,fetch,
    setTimeout(fn,ms){const t={fn,ms};timers.add(t);return t;},
    clearTimeout(t){timers.delete(t);}});
  await settle();
  async function tick(){
    const timer=timers.values().next().value;
    assert.ok(timer);timers.delete(timer);await timer.fn();await settle();return timer.ms;
  }
  return {get,requests,timers,tick,a,document,listeners,filters,select:()=>get('task-list').children[0].onclick()};
}
test('R03 remote-only source errors prevent sending conversation content',async()=>{
  const {get,requests}=await browser();
  get('source-policy').value='remote_only';
  get('question').value='sample';
  get('conversation').value='local';
  await get('research-form').onsubmit({preventDefault(){}});
  get('conversation').value='';
  await get('research-form').onsubmit({preventDefault(){}});
  assert.equal(requests.filter(x=>x.method==='POST').length,0);
  assert.equal(get('message').hidden,false);
});
test('R04 explicit rebind while a blocked replay cannot dispatch',async()=>{
  const {a,get,requests,select}=await browser();
  Object.assign(a,{status:'paused',resume_reason:'reconciliation_required'});
  await select();
  assert.equal(get('resume').disabled,true);
  a.resume_reason='configuration';
  await select();
  assert.equal(get('resume').disabled,false);
  await get('resume').onclick();
  const writes=requests.filter(x=>x.method==='POST');
  assert.deepEqual(writes.map(x=>x.route),['/tasks/a/rebind']);
  assert.deepEqual(JSON.parse(writes[0].body),{});
});
test('R06 older tasks and server-side filters',async()=>{
  const {get,filters,requests}=await browser();
  const history=get('task-list');
  assert.equal(history.children.length,2);
  await history.children[1].onclick();
  assert.equal(requests.at(-1).query.get('cursor'),'older:1');
  assert.deepEqual(history.children.map(el=>el.dataset.status),['running','completed']);
  await filters[2].onclick();
  assert.equal(requests.at(-1).query.get('status'),'completed');
  assert.equal(requests.at(-1).query.get('cursor'),null);
  assert.deepEqual(history.children.map(el=>el.dataset.status),['completed']);
});
test('R07 quiet tasks back off without transferring details and pause stops polling',async()=>{
  const {select,a,requests,tick,timers}=await browser();
  await select();
  const first=await tick(),next=await tick();
  assert.equal(requests.filter(x=>x.route==='/tasks/a').length,1);
  assert.equal(requests.filter(x=>x.route==='/tasks/a/progress').length,2);
  assert.ok(next>first);
  Object.assign(a,{status:'paused',version:2,resume_reason:'configuration'});
  await tick();
  assert.equal(requests.filter(x=>x.route==='/tasks/a').length,2);
  assert.equal(timers.size,0);
});
test('R07 hidden tab, task switch and leaving do not keep polling',async()=>{
  const {get,document,listeners,timers,filters,select}=await browser();
  await select(); assert.equal(timers.size,1);
  document.hidden=true; listeners.visibilitychange?.();
  assert.equal(timers.size,0);
  document.hidden=false; listeners.visibilitychange?.(); await settle();
  assert.equal(timers.size,1);
  await filters[2].onclick(); await select();
  assert.equal(timers.size,0);
  await filters[0].onclick(); await select();
  assert.equal(timers.size,1);
  listeners.pagehide?.();
  assert.equal(timers.size,0);
});
test('R10 task receipts include failed calls once and exclude unassigned costs',async()=>{
  const {get,select}=await browser();
  await select();
  assert.equal(get('ledger').children.length,3);
  assert.deepEqual(get('ledger').children.map(row=>row.dataset.state),['succeeded','failed','failed']);
  assert.equal(Number(get('spend-value').textContent),0.012354);
});
test('answer and review display their own byte limits without charging twice',async()=>{
  const {get,filters,select}=await browser({status:'completed',steps:[
    {name:'answer',state:'completed',arguments:{role:'reflect'},
     request_route:{name:'standard',request_bytes:521000,limit_bytes:524288}},
    {name:'review',state:'completed',arguments:{role:'review'},
     request_route:{name:'oversize',request_bytes:533010,limit_bytes:1048576}},
  ]});
  const capacities=()=>get('timeline').children.flatMap(item=>
    item.children.filter(el=>el.max>0).map(el=>[el.dataset.route,el.value,el.max]));
  await select();
  get('events-tab').onclick();
  assert.equal(get('events-panel').hidden,false);
  assert.deepEqual(capacities(),[['standard',521000,524288],['oversize',533010,1048576]]);
  assert.equal(Number(get('spend-value').textContent),0.012354);
  await filters[2].onclick(); await select();
  assert.deepEqual(capacities(),[]);
  assert.equal(get('timeline').children.length,1);
});
test('a single request beyond the daily limit shows the estimate and allows source reuse',async()=>{
  const {get,filters,select}=await browser({status:'completed',review_required:true,steps:[],
    answer:{status:'insufficient_evidence'},sources:[{title:'Order',permalink:'main/order',excerpt:'Terms'}],
    billing_attempts:[],evidence_budget:{reason:'request_exceeds_daily_budget',
      estimate_tokens:215360,max_tokens_per_day:200000}});
  const limits=()=>get('answer').children.filter(el=>el.value).map(el=>Number(el.value));
  await select();
  assert.deepEqual(limits(),[215360,200000]);
  assert.equal(get('reuse-sources').disabled,false);
  assert.equal(get('resume').hidden,true);
  assert.equal(get('ledger').children.length,0);
  await filters[2].onclick(); await select();
  assert.deepEqual(limits(),[]);
});
test('a protected lane can reduce the daily allowance below the shared total',async()=>{
  const {get,select}=await browser({status:'completed',review_required:true,steps:[],
    answer:{status:'insufficient_evidence'},sources:[{title:'Order',permalink:'main/order',excerpt:'Terms'}],
    billing_attempts:[],evidence_budget:{reason:'request_exceeds_daily_budget',
      estimate_tokens:195000,available_tokens_per_day:190000,max_tokens_per_day:200000}});
  await select();
  assert.deepEqual(get('answer').children.filter(el=>el.value).map(el=>Number(el.value)),
                   [195000,190000,200000]);
});
