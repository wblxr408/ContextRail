"""Functional and SQLite work bounds for the authorized context.query reader."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contextrail import Scope, Store, Target
from contextrail.event_stream import SCHEMA, get_event
from contextrail.host import ContextTools
from contextrail.source_events import SCHEMA as SOURCES, workspace_key


class Events(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / 'memory'
        self.home.mkdir()
        self.key = workspace_key(str(self.root))
        self.db = self.enterContext(closing(sqlite3.connect(self.home / 'state.sqlite')))
        self.db.row_factory = sqlite3.Row
        self.db.executescript('CREATE TABLE jobs(source TEXT);' + SCHEMA + SOURCES)
        scope = Scope('local','p','w','task')
        store = self.enterContext(Store(self.root/'rail.sqlite'))
        store.create_task(scope, Target('reader','host','external'), 'event task',allowed_providers=('host',))
        self.tools = ContextTools(store, scope, 'reader')
        self.tools.query_binding = dict(schema=1, workspace=str(self.root), memory_home=str(self.home),
            task='task', native_sessions=[dict(client='codex',session=s) for s in ('one','two')])

    def event(self, name, text, session='one', *, workspace=None, client='codex', day=1, message=False):
        when = f'2026-10-{day:02d}T08:00:00Z' if day else None
        kind = 'user.message' if message else 'tool.result'
        meta = dict(id=name, event_type=kind, occurred_at=when, client=client, native_session=session)
        self.db.execute("""INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata)
                           VALUES (?,?,?,?,?,?,?)""",
                        (name,workspace or self.key,client,session,'user' if message else 'tool',kind,json.dumps(meta)))
        content = json.dumps(dict(final=dict(text=text)),ensure_ascii=False)
        self.db.execute("INSERT INTO source_events VALUES(?,'{}',?,NULL,'queued','fixture',0,1)",(name,content))

    def ask(self, *queries, **options):
        self.db.commit()
        connect = sqlite3.connect
        ticks = []
        class Counted(sqlite3.Connection):
            def set_progress_handler(self, fn, n):
                if fn is None:
                    return super().set_progress_handler(None,0)
                def step():
                    ticks.append(100)
                    return fn()
                super().set_progress_handler(step,100)
        def instrument(*args, **kwargs):
            if 'state.sqlite' in str(args[0]):
                kwargs['factory'] = Counted
            return connect(*args,**kwargs)
        with patch.object(sqlite3,'connect',instrument):
            result=self.tools.call('context.query',dict(queries=list(queries),sources=['events'],
                                                     budget=65536,**options))
        for item in result['queries']:
            self.assertEqual(item['sources']['events']['status'],'ok')
        return result['queries'],sum(ticks)

    def test_other_histories_do_not_consume_the_read_budget(self):
        self.event('hit','Straße history','two')
        self.event('foreign','STRASSE',workspace=self.key+'-foreign')
        self.event('wrong-client','STRASSE',client='claude')
        for i in range(4000):
            self.event('other-'+str(i),'STRASSE','other')
        items,steps=self.ask('STRASSE')
        hit,=items[0]['hits']
        self.assertEqual(hit['id'],'hit')
        ref=hit['ref']
        actual=get_event(self.db,ref['workspace'],ref['client'],ref['native_session'],ref['event_id'])
        self.assertIn('Straße',json.dumps(actual,ensure_ascii=False))
        self.assertLess(steps,5000)

    def test_batch_queries_share_the_authorized_scan(self):
        for i in range(1600):
            self.event('candidate-'+str(i),'query-'+str(i))
        words=['query-'+str(i) for i in range(1001,1009)]
        _,single=self.ask(words[0],refresh=True)
        items,batch=self.ask(*words,refresh=True)
        self.assertEqual([[h['id'] for h in item['hits']] for item in items],
                         [['candidate-'+str(i)] for i in range(1001,1009)])
        self.assertLess(batch,single*2)

    def test_paging_and_dates_keep_the_same_scope_and_missing_times(self):
        self.event('no-time','alpha beta',day=None)
        self.event('late','ALPHA beta','two',day=3)
        self.event('early','alpha',day=1)
        self.event('mid','alpha','two',day=2)
        items,_=self.ask('alpha beta',view='timeline',offsets={'events':1},limits={'events':2})
        self.assertEqual([h['id'] for h in items[0]['hits']],['mid','late'])
        self.assertEqual(items[0]['sources']['events']['total'],4)
        items,_=self.ask('alpha beta',since='2026-10-02T08:00:00Z',until='2026-10-03T08:00:00Z')
        self.assertEqual([h['id'] for h in items[0]['hits']],['mid'])
        items,_=self.ask('alpha beta')
        self.assertEqual([h['id'] for h in items[0]['hits']],['late','no-time','mid','early'])

    def test_oversize_exclusion_and_cache_hits_are_per_query(self):
        self.event('old','alpha'+'x'*4194304)
        self.event('new','alpha beta',day=2)
        since='2026-10-02T08:00:00Z'
        self.ask('alpha',since=since)
        items,_=self.ask('beta','alpha',since=since)
        self.assertEqual([i['sources']['events']['cache_hit'] for i in items],[False,True])
        for item in items:
            self.assertTrue(item['partial'])
            self.assertEqual(item['sources']['events']['coverage']['oversized_excluded'],1)
            self.assertEqual([h['id'] for h in item['hits']],['new'])
        self.assertTrue(items[1]['hits'][0]['already_shown'])
        self.assertTrue(items[0]['hits'][0]['preview'])

    def test_message_ranking_precedes_pages_and_new_events_invalidate_reuse(self):
        for i in range(11):
            self.event('message-'+str(i),'alpha '*(i+1)+'beta',message=True)
        initial,_=self.ask('alpha',limits={'events':6},source_bytes=16384)
        page,_=self.ask('alpha',limits={'events':2},offsets={'events':2})
        self.assertEqual([h['id'] for h in page[0]['hits']],[h['id'] for h in initial[0]['hits'][2:4]])
        self.event('added','alpha','two',message=True)
        revised,_=self.ask('alpha',limits={'events':6},source_bytes=16384)
        self.assertEqual(revised[0]['sources']['events']['total'],12)
        self.assertNotEqual(initial[0]['sources']['events']['revision'],revised[0]['sources']['events']['revision'])

    def test_overlapping_questions_share_message_analysis_but_have_independent_rankings(self):
        from contextrail.session_retrieval import _tokens
        questions = ['coffees', 'stories', '发票', 'recommend coffees after work']
        messages = []
        for i in range(25):
            value = 'marker '+str(i)+' '+('coffees '*(i%4))+('stories '*(i%3))+('发票 '*(i%5))
            self.event('doc-'+str(i),value,message=True)
            messages.append(value)
        def ids(items):
            return [[h['id'] for h in item['hits']] for item in items]
        expected=[ids(self.ask(text,refresh=True)[0])[0] for text in questions]
        with patch('contextrail.session_retrieval._tokens',wraps=_tokens) as reader:
            actual,_=self.ask(*questions,refresh=True)
        self.assertEqual(ids(actual),expected)
        scans=[call.args[0] for call in reader.call_args_list if call.args[0] in messages]
        self.assertGreater(len(scans),0)
        self.assertEqual(len(scans),len(set(scans)))
