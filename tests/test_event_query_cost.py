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
        self.body_rows = 0
        self.source_opens = 0
        def counted_row(cursor, row):
            if any(isinstance(value,str) and 'batchmarker' in value for value in row):
                self.body_rows += 1
            return sqlite3.Row(cursor,row)
        class Counted(sqlite3.Connection):
            def __setattr__(self,name,value):
                if name == 'row_factory' and value is sqlite3.Row:
                    value = counted_row
                return super().__setattr__(name,value)

            def set_progress_handler(self, fn, n):
                if fn is None:
                    return super().set_progress_handler(None,0)
                def step():
                    ticks.append(100)
                    return fn()
                super().set_progress_handler(step,100)
        def instrument(*args, **kwargs):
            if 'state.sqlite' in str(args[0]):
                self.source_opens += 1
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
        action = hit['navigation']['details']
        detail = self.tools.call(action['tool'],action['arguments'])
        self.assertEqual(detail['items'][0]['data'],actual)
        self.assertLess(steps,5000)

    def test_event_scan_and_initial_lifecycle_check_share_a_snapshot(self):
        self.event('bound','scope checkpoint')
        rows,_=self.ask('checkpoint')
        self.assertEqual(rows[0]['hits'][0]['id'],'bound')
        self.assertEqual(self.source_opens,2)  # One snapshot, one fresh delivery check.

    def test_cached_revision_work_is_bounded_across_disjoint_sessions(self):
        for i in range(500):
            self.event(str(i),'target','two' if i%2 else 'one')
        self.ask('target')
        rows,steps=self.ask('target')
        source=rows[0]['sources']['events']
        self.assertTrue(source['cache_hit'])
        self.assertEqual(source['total'],500)
        self.assertLess(steps,4500)

    def test_large_multibyte_body_uses_character_cutoff(self):
        self.event('wide','target '+'界'*1400000)
        rows,_=self.ask('target')
        self.assertEqual([hit['id'] for hit in rows[0]['hits']],['wide'])
        self.assertTrue(rows[0]['sources']['events']['coverage']['complete'])

    def test_rank_budget_includes_metadata_of_every_match(self):
        self.event('older','alpha',message=True)
        self.event('newer','alpha '+'noise '*20,'two',message=True)
        self.db.execute("UPDATE normalized_events SET metadata=json_set(metadata,'$.padding',?) WHERE event_id='older'",
                        ('x'*1048576,))
        rows,_=self.ask('alpha',limits={'events':1})
        self.assertEqual(rows[0]['hits'][0]['id'],'newer')
        self.assertEqual(rows[0]['sources']['events']['coverage']['ranking'],'matched_lexical_terms')

    def test_concurrent_knowledge_change_prevents_stale_delivery_and_reuse(self):
        from contextrail import federation
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE knowledge_assertion_revisions(sequence INTEGER PRIMARY KEY)')
        self.event('bound','scope checkpoint')
        self.db.commit()
        scan = federation.event_candidates
        def changed(*args,**kwargs):
            batch=scan(*args,**kwargs)
            with closing(sqlite3.connect(self.home/'state.sqlite')) as writer, writer:
                writer.execute('INSERT INTO knowledge_assertion_revisions VALUES(1)')
            return batch
        with patch.object(federation,'event_candidates',changed):
            reply = self.tools.call('context.query',dict(queries=['checkpoint'],sources=['events'],budget=65536))
        item=reply['queries'][0]
        self.assertEqual(item['hits'],[])
        self.assertEqual(item['sources']['events']['error']['code'],'bridge_revision_changed')
        refreshed,_=self.ask('checkpoint')
        self.assertFalse(refreshed[0]['sources']['events']['cache_hit'])
        self.assertEqual(refreshed[0]['hits'][0]['id'],'bound')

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

    def test_cold_ranking_only_rereads_the_visible_page(self):
        for i in range(64):
            self.event('item-'+str(i),'batchmarker '+str(i),message=True)
        self.event('strong','batchmarker '*5,message=True)
        self.event('tool','batchmarker')
        items,_=self.ask('batchmarker',limits={'events':3})
        self.assertEqual([hit['id'] for hit in items[0]['hits']],['tool','strong','item-63'])
        self.assertEqual(items[0]['sources']['events']['total'],66)
        self.assertLessEqual(self.body_rows,66+3)

    def test_repeated_multilingual_instructions_share_one_tokenization_per_turn_batch(self):
        from contextrail.session_retrieval import _tokens
        prefix='Ticket workflows 复核发票与账簿 票据\n' * 60
        for i in range(24):
            self.event('message-'+str(i),prefix+'unique-'+str(i),message=True)
        self.event('short','books 发票',message=True)
        with patch('contextrail.session_retrieval._tokens',wraps=_tokens) as tokenizer:
            items,_=self.ask('发票')
        self.assertEqual(items[0]['sources']['events']['total'],25)
        self.assertEqual(items[0]['hits'][0]['id'],'message-23')
        self.assertLess(sum(len(call.args[0]) for call in tokenizer.call_args_list),len(prefix)*8)

    def test_overlapping_rankings_decode_each_message_once(self):
        for i in range(16):
            self.event('chat-'+str(i),'decode-ticket '+str(i)+' coffee 茶叶',message=True)
        decoded=[]
        load=json.loads
        def observe(*args,**kwargs):
            result=load(*args,**kwargs)
            if isinstance(result,dict) and str(result.get('text','')).startswith('decode-ticket '):
                decoded.append(result['text'])
            return result
        with patch.object(json,'loads',observe):
            items,_=self.ask('coffee','茶叶',refresh=True)
        self.assertEqual([item['sources']['events']['total'] for item in items],[16,16])
        self.assertEqual(len(decoded),16)

    def test_scalar_json_lookalikes_are_matches_but_do_not_change_dialogue_order(self):
        self.event('real','topic',message=True)
        self.event('scalar','placeholder',message=True)
        self.db.execute('UPDATE source_events SET content=? WHERE id=?',
                        (json.dumps({'final':json.dumps({'text':'topic'})}),'scalar'))
        items,_=self.ask('topic')
        self.assertEqual([hit['id'] for hit in items[0]['hits']],['scalar','real'])
        self.assertEqual(items[0]['sources']['events']['coverage']['ranking'],'matched_lexical_terms')

    def test_union_above_memory_limit_keeps_each_complete_ranking(self):
        for word in ('coffee','tickets'):
            for i in range(145):
                self.event(word+str(i),word+' news '+str(i),message=True)
            self.event(word+'-last',word+' extra '+('long '*40),message=True)
        def pages(*words):
            items,_=self.ask(*words,refresh=True,limits={'events':4},offsets={'events':2})
            for item in items:
                self.assertEqual(item['sources']['events']['total'],146)
                self.assertEqual(item['sources']['events']['coverage']['ranking'],
                                 'matched_lexical_terms_with_message_reranking')
            return [[hit['ref'] for hit in item['hits']] for item in items]
        self.assertEqual(pages('coffee','tickets'),pages('coffee')+pages('tickets'))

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
