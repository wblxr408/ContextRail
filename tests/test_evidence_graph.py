"""End-to-end behavior for declared cross-document memory and graph retrieval."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path

from contextrail import ContextTools, Store, Target
from contextrail.cli import main
from contextrail.models import Ref, canonical
from contextrail.project import load_project


class GraphMemoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = load_project(temp.name)
        self.config.store.parent.mkdir(parents=True)
        self.store = Store(self.config.store)
        self.addCleanup(self.store.close)
        self.scope = self.config.scope
        self.lease = self.store.create_task(self.scope, Target('editor','host','fixed'), 'Office work', allowed_providers=('host',))
        self.store.register_reader(self.scope,self.lease,Target('reader','host','fixed'))

    def artifact(self, name, text, **kwargs):
        return self.store.put(self.scope,self.lease,name,text.encode(),expected_revision=kwargs.pop('expected_revision',0),**kwargs)

    def call(self, op, payload, *, write=False, ok=True, session=None, budget=8192):
        session = session or ('editor' if write else 'reader')
        path = self.config.workspace / 'input.json'
        path.write_text(canonical(payload),encoding='utf8')
        args=['memory-graph',op,'--workspace',str(self.config.workspace),'--session',session,'--input',str(path),'--response-bytes',str(budget)]
        if write: args.extend(['--epoch','0'])
        out,err=io.StringIO(),io.StringIO()
        with redirect_stdout(out),redirect_stderr(err):
            try: rc=main(args)
            except SystemExit as e: rc=e.code
        if ok:
            self.assertEqual(rc,0,err.getvalue())
            return json.loads(out.getvalue())
        self.assertNotEqual(rc,0)
        return json.loads(err.getvalue())['error']['code']

    def publish(self, name, parts, links=(), version=0, **opts):
        return self.call('publish',{'page':name,'title':name,'expected_version':version,
            'parts':[{'role':role,'source':asdict(ref)} for role,ref in parts],
            'links':[{'relation':kind,'page':page,'version':rev} for kind,page,rev in links]},write=True,**opts)

    def build(self):
        rule=self.artifact('guide','旅行费用按票面金额报销。')
        extra=self.artifact('exceptions','说明\r\n乘车超过四小时：\r\n须附主管确认。\r\n留存')
        raw=self.store.get(self.scope,extra).content
        start=raw.index('乘车'.encode()); end=raw.index('。'.encode())+len('。'.encode())
        condition=Ref(extra.name,1,start,end)
        misc=self.artifact('notes','联络人负责季度审查。')
        self.publish('limits',[('statement',rule),('exception',condition)])
        self.publish('routing',[('statement',self.artifact('route','提交给地区办公室。'))],[('requires','limits',1)])
        self.publish('travel',[('statement',self.artifact('subject','使用 orchid 流程。'))],[('related','routing',1)])
        self.publish('other',[('statement',misc)])
        return extra

    def test_two_hops_find_remote_material_with_atomic_conditions_and_original_bytes(self):
        self.build()
        q=lambda hops,b=8192:self.call('query',{'query':'orchid','hops':hops},budget=b)
        direct=q(0)
        self.assertEqual(set(direct['pages']),{'travel@1'})
        expanded=q(2)
        self.assertEqual(set(expanded['pages']),{'travel@1','routing@1','limits@1'})
        group=next(g for g in expanded['groups'] if g['root']=='routing@1')
        self.assertEqual(set(group['members']),{'routing@1','limits@1'})
        limits=expanded['pages']['limits@1']['parts']
        self.assertEqual([p['role'] for p in limits],['statement','exception'])
        self.assertEqual(limits[1]['text'],'乘车超过四小时：\r\n须附主管确认。')
        self.assertEqual(self.store.get(self.scope,Ref(**limits[1]['source'])).content.decode(),limits[1]['text'])
        # Budget holds a direct page, but cannot fit the linked atomic dependency set.
        tight=q(2,len(canonical(direct).encode())+18)
        self.assertLessEqual(len(canonical(tight).encode()),len(canonical(direct).encode())+18)
        self.assertNotIn('routing@1',tight['pages'])
        self.assertNotIn('limits@1',tight['pages'])

    def test_exact_reverse_links_and_incremental_invalidation_do_not_retire_unrelated_pages(self):
        source=self.build()
        relations=self.call('backlinks',{'target':{'page':'limits','version':1}})
        self.assertIn(('routing','requires'),[(row['page'],row['relation']) for row in relations['entries']])
        impact=self.call('backlinks',{'target':{'source':asdict(source)}})
        self.assertEqual({r['page'] for r in impact['entries']},{'limits','routing'})
        self.artifact('exceptions','新的主管确认要求。',expected_revision=1)
        after=self.call('backlinks',{'target':{'source':asdict(source)}})
        self.assertEqual({r['state'] for r in after['entries']},{'needs_review'})
        result=self.call('query',{'query':'orchid','hops':2})
        self.assertEqual(set(result['pages']),{'travel@1'})
        self.assertEqual(set(self.call('query',{'query':'季度审查','hops':0})['pages']),{'other@1'})
        self.assertEqual(self.call('page',{'page':'limits','version':1},ok=False),'unavailable')
        self.publish('limits',[('statement',Ref('guide',1)),('exception',Ref('exceptions',2))],version=1)
        self.assertEqual(self.call('page',{'page':'routing','version':1},ok=False),'unavailable')
        self.publish('routing',[('statement',Ref('route',1))],[('requires','limits',2)],version=1)
        self.assertEqual(set(self.call('query',{'query':'地区办公室','hops':0})['pages']),{'routing@2','limits@2'})
        self.assertEqual(set(self.call('query',{'query':'orchid','hops':2})['pages']),{'travel@1'})

    def test_two_optional_edges_expand_only_at_the_requested_depth_and_never_cross_scope(self):
        top=self.artifact('top','Polar dossier.')
        mid=self.artifact('mid','Call regional office.')
        last=self.artifact('last','Open the sealed appendix.')
        self.publish('appendix',[('statement',last)])
        self.publish('office',[('statement',mid)],[('related','appendix',1)])
        self.publish('start',[('statement',top)],[('related','office',1)])
        q=lambda h:self.call('query',{'query':'Polar','hops':h})
        self.assertNotIn('appendix@1',q(1)['pages'])
        self.assertIn('appendix@1',q(2)['pages'])
        self.assertEqual(next(g['via'] for g in q(2)['groups'] if g['root']=='appendix@1'),['start@1','office@1','appendix@1'])
        self.assertEqual(self.call('query',{'query':'Polar','hops':3},ok=False),'invalid_request')
        self.assertEqual(self.call('query',{'query':'Polar'},session='outsider',ok=False),'access_denied')
        from contextrail.evidence_graph import query
        foreign=type(self.scope)(self.scope.tenant,self.scope.project,self.scope.branch,'foreign')
        self.store.create_task(foreign,Target('reader','host','fixed'),'Different task',allowed_providers=('host',))
        self.assertEqual(query(self.store,foreign,'reader','Polar',hops=2)['pages'],{})
        tools=ContextTools(self.store,self.scope,'reader',max_read_bytes=4096)
        name=next(t['name'] for t in tools.definitions() if t['name']=='context.memory_graph')
        self.assertIn('appendix@1',tools.call(name,{'query':'Polar','hops':2})['pages'])

    def test_fragment_withdrawal_and_stale_publication_are_rejected_without_partial_results(self):
        raw=self.artifact('record','Never publish this draft.')
        self.assertEqual(self.publish('bad',[('statement',Ref('record',1,6))],ok=False),'invalid_request')
        self.assertEqual(self.publish('dangling',[('statement',raw)],[('requires','missing',1)],ok=False),'unavailable')
        self.publish('original',[('statement',raw)])
        self.assertEqual(self.publish('original',[('statement',raw)],version=0,ok=False),'conflict')
        self.assertEqual(self.publish('unowned',[('statement',raw)],session='reader',ok=False),'access_denied')
        self.call('withdraw',{'page':'original','expected_version':1},write=True)
        self.assertEqual(self.call('page',{'page':'original','version':1},ok=False),'unavailable')
        self.assertEqual(self.call('query',{'query':'publish','hops':2})['pages'],{})

    def test_source_withdrawal_is_transactional_ttl_is_checked_and_shared_support_is_delivered_once(self):
        from contextrail.evidence_graph import backlinks, publish, query
        from contextrail.errors import Conflict
        self.store.clock=lambda:1000
        rules=self.artifact('exceptions','Keep invoice for audit.',expires_at=1010)
        def add(name,text,links=()):
            return publish(self.store,self.scope,self.lease,page=name,title=name,expected_version=0,
                parts=[{'role':'statement','source':asdict(text)}],links=links)
        add('exception',rules)
        link=[{'relation':'requires','page':'exception','version':1}]
        first=self.artifact('fee','Local cost handbook.')
        add('local',first,link)
        add('remote',self.artifact('air','Remote cost handbook.'),link)
        def search(): return query(self.store,self.scope,'reader','cost',hops=0)
        result=search()
        self.assertEqual(set(result['pages']),{'local@1','remote@1','exception@1'})
        self.assertEqual([g['members'].count('exception@1') for g in result['groups']], [1,1])
        with self.assertRaises(Conflict):
            self.store.put_many(self.scope,self.lease,[{'name':'exceptions','expected_revision':1,'content':b'Changed'},
                                                       {'name':'fee','expected_revision':12,'content':b'Too late'}])
        self.assertEqual(set(search()['pages']),set(result['pages']))
        self.store.clock=lambda:1011
        self.assertEqual(search()['pages'],{})
        status=backlinks(self.store,self.scope,'reader',target={'source':asdict(rules)})
        self.assertEqual({row['cause'] for row in status['entries']},{'expired_or_missing_support'})
        self.store.invalidate(self.scope,self.lease,first)
        impacted=backlinks(self.store,self.scope,'reader',target={'source':asdict(first)})
        self.assertEqual(impacted['entries'][0]['cause'],'source_invalidated')
