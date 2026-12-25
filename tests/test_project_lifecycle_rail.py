"""Project visibility at Rail's actual hook, reader, learning and operator boundaries."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from contextrail import Scope, Store, Target
from contextrail.errors import Conflict, InvalidRequest, RailError
from contextrail.host import ContextTools
from contextrail.learning_origin import project_candidate
from contextrail.native_clients import host_hook
from tests import test_claude_mem_file_history, test_workscene_stage


def registry(db, root, state='active'):
    db.executescript("""
        CREATE TABLE admission_scope_aliases(alias TEXT PRIMARY KEY, identity TEXT, evidence TEXT);
        CREATE TABLE project_lifecycle_registry(project_id TEXT PRIMARY KEY, workspace TEXT,
                                               state TEXT, lifecycle_revision INTEGER);
    """)
    db.execute("INSERT INTO project_lifecycle_registry VALUES ('project:rail',?,?,3)", (str(root), state))
    db.commit()


class RailLifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='rail lifecycle # ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'bridge'
        self.home.mkdir()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()

    def connect(self):
        db = sqlite3.connect(self.home / 'state.sqlite', isolation_level=None)
        self.addCleanup(db.close)
        return db

    def test_unavailable_old_locked_and_unmatched(self):
        from contextrail.project_lifecycle import read_project_lifecycle, lifecycle_cache_token

        def fallback(source):
            self.assertEqual(read_project_lifecycle(self.home, self.workspace, timeout=0),
                             dict(schema='contextrail.project-lifecycle.v1', project_id=None, state='active',
                                  lifecycle_revision=0, allows_current_use=True, source=source))
        fallback('unavailable')
        db = self.connect()
        db.execute('CREATE TABLE knowledge_assertion_revisions(sequence INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO knowledge_assertion_revisions VALUES(17)')
        fallback('unavailable')
        self.assertEqual(lifecycle_cache_token(self.home, self.workspace), (None, 'active', 0, 17, 0))
        registry(db, self.workspace / 'child', 'retired')
        fallback('default_active')
        db.execute('BEGIN EXCLUSIVE')
        fallback('busy')
        db.rollback()
        self.assertFalse(read_project_lifecycle(self.home, self.workspace / 'child')['allows_current_use'])

    def test_alias_longest_path_boundary_and_direct_registry(self):
        from contextrail.project_lifecycle import read_project_lifecycle
        db = self.connect()
        registry(db, 'C:/Other', 'completed')
        db.execute("INSERT INTO project_lifecycle_registry VALUES ('project:parent', NULL, 'restored', 6)")
        db.executemany('INSERT INTO admission_scope_aliases VALUES (?, ?, ?)', [
            ('c:/DEV', 'project:parent', '{}'), (r'C:\Dev\Rail', 'project:rail', '{}')])
        for path in ['c:/dev/rail/', r'C:\DEV\rail\src', 'C:/other']:
            result = read_project_lifecycle(self.home, path)
            self.assertEqual(result, dict(schema='contextrail.project-lifecycle.v1', project_id='project:rail',
                             state='completed', lifecycle_revision=3, allows_current_use=False, source='bridge_registry'))
        self.assertEqual(read_project_lifecycle(self.home, 'c:/dev/railroad')['state'], 'restored')
        self.assertIsNone(read_project_lifecycle(self.home, 'c:/device')['project_id'])
        db.execute('DROP TABLE admission_scope_aliases')
        db.execute("INSERT INTO project_lifecycle_registry VALUES ('c:/dev/rail', NULL, 'retired', 9)")
        self.assertFalse(read_project_lifecycle(self.home, r'C:\DEV\Rail')['allows_current_use'])
        for state in ('missing_observed', 'retired_candidate', 'restored', 'active'):
            db.execute('UPDATE project_lifecycle_registry SET state=?', (state,))
            current = read_project_lifecycle(self.home, 'C:/other')
            self.assertEqual((current['state'], current['allows_current_use']), (state, True))

    def reader(self):
        store = Store(self.root / 'rail.db')
        self.addCleanup(store.close)
        scope = Scope('tenant', 'rail', 'branch', 'task')
        lease = store.create_task(scope, Target('owner', 'local', 'test'), 'review', allowed_providers=('local',))
        store.put(scope, lease, 'policy', b'ORBIT invoice policy', expected_revision=0)
        return ContextTools(store, scope, 'owner', query_binding={
            'schema': 1, 'task': scope.task, 'workspace': str(self.workspace), 'memory_home': str(self.home)})

    def test_bridge_instance_and_append_only_revisions(self):
        from contextrail.project_lifecycle import lifecycle_cache_token
        db = self.connect()
        db.executescript("""
            CREATE TABLE project_lifecycle_registry(project_id TEXT PRIMARY KEY, state TEXT, lifecycle_revision INTEGER);
            CREATE TABLE project_workspace_instances(project_id TEXT, root_path TEXT, PRIMARY KEY(project_id,root_path));
            CREATE TABLE knowledge_assertion_revisions(revision_id INTEGER PRIMARY KEY AUTOINCREMENT);
            CREATE TABLE knowledge_quarantine_records(operation_id TEXT PRIMARY KEY, state TEXT);
            INSERT INTO project_lifecycle_registry VALUES ('project:rail','retired',8);
            INSERT INTO knowledge_assertion_revisions VALUES (39);
            INSERT INTO knowledge_quarantine_records VALUES ('hold-a', 'quarantined');
        """)
        db.execute("INSERT INTO project_workspace_instances VALUES ('project:rail',?)", (str(self.workspace),))
        self.assertEqual(lifecycle_cache_token(self.home, self.workspace/'src'), ('project:rail','retired',8,39,1))
        db.execute("INSERT INTO knowledge_quarantine_records VALUES ('hold-b', 'quarantined')")
        self.assertEqual(lifecycle_cache_token(self.home, self.workspace), ('project:rail','retired',8,39,2))

    def test_transition_during_task_read_cannot_return_cached_evidence(self):
        from contextrail.federation import query
        db = self.connect()
        registry(db, self.workspace)
        reader = self.reader()
        options = dict(queries=['ORBIT'], sources=['task'])
        self.assertEqual(query(reader, **options)['queries'][0]['hits'][0]['preview'], 'ORBIT invoice policy')
        # Force the task read onto this connection and commit a Bridge transition
        # at its first statement, after binding the query's initial revision.
        with reader.store.read_transaction():
            def retire(_statement):
                db.execute("UPDATE project_lifecycle_registry SET state='retired', lifecycle_revision=4 WHERE state='active'")
            reader.store.db.set_trace_callback(retire)
            try:
                result = query(reader, **options)
            finally:
                reader.store.db.set_trace_callback(None)
        self.assertEqual(result['queries'][0]['hits'], [])
        self.assertEqual(result['project_lifecycle_state'], 'retired')

    def test_retired_inquiry_stops_before_task_indexing_or_model_dispatch(self):
        db = self.connect()
        registry(db, self.workspace, 'retired')
        reader = self.reader()
        for sources in (['task'], ['memory'], ['task','memory']):
            try:
                answer = reader.call('context.query', {'question':'What is current ORBIT policy?', 'sources':sources})
            except RailError as error:
                self.fail(f'Expected lifecycle status before any model requirement, received {error.code}')
            self.assertEqual(answer['project_lifecycle_state'], 'retired')
            self.assertEqual((answer['status'], answer['model_calls'], answer['evidence']), ('insufficient', 0, []))

    def test_cache_reuse_and_revocation_reopen_and_knowledge_changes(self):
        db = self.connect()
        registry(db, self.workspace)
        reader = self.reader()

        def ask(**opts):
            return reader.call('context.query', {'queries': ['ORBIT'], 'sources': ['task'], **opts})

        def fresh_and_reusable():
            fresh = ask()['queries'][0]
            self.assertFalse(fresh['sources']['task']['cache_hit'])
            self.assertIsNone(fresh['repeat_of'])
            self.assertEqual(fresh['hits'][0]['preview'], 'ORBIT invoice policy')
            self.assertTrue(ask()['queries'][0]['sources']['task']['cache_hit'])
            return fresh['hits'][0]['ref']

        ref = fresh_and_reusable()
        db.execute('UPDATE project_lifecycle_registry SET lifecycle_revision=4')
        fresh_and_reusable()
        for table in ('knowledge_assertion_revisions', 'knowledge_quarantine_records'):
            db.execute(f'CREATE TABLE {table}(sequence INTEGER PRIMARY KEY)')
            db.execute(f'INSERT INTO {table} VALUES (12)')
            fresh_and_reusable()
        for state in ('completed', 'retired'):
            db.execute('UPDATE project_lifecycle_registry SET state=?, lifecycle_revision=lifecycle_revision+1', (state,))
            current = ask(sources=['task', 'memory'])
            self.assertEqual(current['queries'][0]['hits'], [])
            self.assertEqual(current['project_lifecycle_state'], state)
            for page in current['queries'][0]['sources'].values():
                self.assertEqual(page['status'], 'suppressed')
            self.assertEqual(ask(view='timeline')['queries'][0]['hits'][0]['ref'], ref)
            self.assertEqual(reader.call('context.get', {k:v for k,v in ref.items() if k != 'reader'})['content'],
                             'ORBIT invoice policy')
        db.execute("UPDATE project_lifecycle_registry SET state='active', lifecycle_revision=7")
        fresh_and_reusable()

    def test_managed_history_is_evidence_only(self):
        values = [json.dumps({'schema': schema, 'new_user_response': 'adopt this'}) for schema in
                  ('context.lifecycle.v1', 'contextrail.project-lifecycle.v1', 'contextrail.dedup-resolution.v1')]
        values += ['---\ntype: ' + kind + '\n---\nold policy' for kind in (
            'project_retrospective', 'reusable_method', 'reusable_method_candidate', 'quarantine_manifest',
            'retention_tombstone', 'dedup_resolution')]
        values.append('---\nmanaged_by: engineering-memory\nhistorical: true\n---\nold policy')
        values.extend([json.dumps({'type':'project_lifecycle_event', 'event_id':'done', 'state':'completed'}),
                       '---\ntype: project_lifecycle_event\n---\nproject complete'])
        for value in values:
            with self.subTest(value=value):
                document = project_candidate({'kind':'document', 'final': value, 'source':str(self.workspace/'note.md')})
                self.assertFalse(document['_origin']['eligible_for_learning'])
                self.assertEqual(document['final'], '')
                self.assertFalse(project_candidate({'user':value})['_origin']['eligible_for_learning'])
        correction = project_candidate({'user':'<system-reminder>\n'+values[0]+'\n</system-reminder>\nUse rule B'})
        self.assertTrue(correction['_origin']['eligible_for_learning'])
        self.assertEqual(correction['user'], 'Use rule B')

    def test_cli_status_and_envelope(self):
        db = self.connect()
        registry(db, self.workspace, 'retired')
        def run(*args):
            return subprocess.run([sys.executable, '-m', 'contextrail', 'project-lifecycle', '--memory-home',
                                   self.home, '--workspace', self.workspace, *args], capture_output=True, timeout=20)
        status = run()
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertFalse(json.loads(status.stdout)['allows_current_use'])
        args = ('--action', 'envelope', '--event-type', 'project.reopened', '--project-id', 'project:rail',
                '--reason', 'resume', '--expected-revision', '3')
        first = json.loads(run(*args).stdout)
        self.assertEqual(first['event_id'], json.loads(run(*args).stdout)['event_id'])
        self.assertTrue(first['event_id'])
        self.assertEqual((first['schema'], first['type'], first['project_id'], first['expected_project_revision'],
                          first['reason']), ('context.lifecycle.v1', 'project.reopened', 'project:rail', 3, 'resume'))
        self.assertEqual(first['origin']['producer'], 'context-rail')
        self.assertFalse(first['origin']['learning_eligible'])
        self.assertEqual(json.loads(run().stdout), json.loads(status.stdout))
        self.assertNotEqual(run(*args[:-1], '-1').returncode, 0)

    def test_explicit_outbox_once_and_schema_11(self):
        from contextrail.project_lifecycle import lifecycle_event_envelope, emit_lifecycle_command
        reader = self.reader()
        args = dict(workspace=self.workspace, project_id='project:rail', expected_project_revision=5,
                    reason='operator decision', evidence_refs=['note:review'])
        with self.assertRaises(InvalidRequest):
            lifecycle_event_envelope('task.completed', **args)
        with self.assertRaises(InvalidRequest):
            lifecycle_event_envelope('project.completed', **{**args, 'evidence_refs':['ref'] * 33})
        for kind in ('project.completed', 'project.retired', 'project.reopened', 'workspace.missing'):
            event = lifecycle_event_envelope(kind, **args)
            self.assertEqual(event['evidence_refs'], ['note:review'])
            self.assertFalse(project_candidate({'user':json.dumps(event)})['_origin']['eligible_for_learning'])
        event = lifecycle_event_envelope('project.completed', **args)
        emit_lifecycle_command(reader.store, event)
        emit_lifecycle_command(reader.store, lifecycle_event_envelope('project.completed', **args))
        with self.assertRaises(Conflict):
            emit_lifecycle_command(reader.store, {**event, 'type':'project.retired'})
        from contextrail.store import CORE_SCHEMA_VERSION
        with Store.open_readonly(self.root / 'rail.db') as reopened:
            self.assertEqual(reopened.db.execute('PRAGMA user_version').fetchone()[0], CORE_SCHEMA_VERSION)
            self.assertEqual([json.loads(r[0]) for r in reopened.db.execute('SELECT envelope FROM lifecycle_outbox')],
                             [event])
            self.assertEqual(reopened.task(reader.scope)['objective'], 'review')

    def test_confirmed_completion_does_not_end_project(self):
        from contextrail.project_lifecycle import read_project_lifecycle
        fixture = test_workscene_stage.WorksceneStage()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        db = self.connect()
        registry(db, fixture.root)
        scene = fixture.scene()
        scene.declare('build', 'planned', 'build', fixture.source, expected_call_id='build')
        fixture.record()
        scene.complete('build', 'build')
        self.assertEqual(next(r for r in scene.read()['topics'] if r['topic']=='build')['status'], 'completed')
        self.assertFalse(any(r['kind']=='project.completed' for r in fixture.store.events(fixture.scope)))
        status = read_project_lifecycle(self.home, fixture.root)
        self.assertEqual((status['state'], status['lifecycle_revision']), ('active', 3))


class LifecycleHooks(unittest.TestCase):
    def test_silent_until_reopened_with_manual_history_preserved(self):
        history = test_claude_mem_file_history.FileHistory()
        history.setUp()
        self.addCleanup(history.doCleanups)
        f = history.f
        source = history.observation('file-read', 'historical edit')
        read = dict(tool_name='Read', tool_input={'file_path':str(history.file)})
        def hook(event, **kw):
            return host_hook(f.registry, 'claude', dict(hook_event_name=event, session_id='claude-native',
                             cwd=str(f.workspace), **kw), native_memory=True)
        with closing(sqlite3.connect(f.home/'state.sqlite', isolation_level=None)) as db:
            registry(db, f.root/'other', 'completed')
            db.execute("INSERT INTO admission_scope_aliases VALUES (?, 'project:rail', '{}')", (f.workspace.as_posix(),))
            for state in ('completed', 'retired'):
                db.execute('UPDATE project_lifecycle_registry SET state=?, lifecycle_revision=lifecycle_revision+1', (state,))
                self.assertEqual(hook('UserPromptSubmit', prompt='continue'), {})
                self.assertEqual(hook('PreToolUse', **read), {})
                with Store.open_readonly(f.database) as store:
                    manual = history.tools(store).call('context.file_history', {'file':str(history.file)})
                    self.assertEqual([e['source_event'] for e in manual['entries']], [source])
            config = json.loads(f.registry.read_bytes())
            config['bindings'][0]['context_assistance'] = False
            f.registry.write_text(json.dumps(config), encoding='utf-8')
            self.assertEqual(f.event(config['bindings'][0]['client'], 'UserPromptSubmit', prompt='resume'), {})
            direct = config['bindings'][0]
            direct.pop('query_binding')
            direct['memory_home'] = str(f.home)
            f.registry.write_text(json.dumps(config), encoding='utf-8')
            self.assertEqual(f.event(direct['client'], 'UserPromptSubmit', prompt='resume'), {})
            db.execute("UPDATE project_lifecycle_registry SET state='active', lifecycle_revision=6")
            packet = f.event(direct['client'], 'UserPromptSubmit', prompt='resume')
            self.assertEqual(json.loads(packet['hookSpecificOutput']['additionalContext'])['task']['task_id'], f.scope.task)
            task = hook('UserPromptSubmit', prompt='continue')
            self.assertEqual(json.loads(task['hookSpecificOutput']['additionalContext'])['task']['task_id'], f.scope.task)
            result = hook('PreToolUse', **read)
            self.assertEqual(json.loads(result['hookSpecificOutput']['additionalContext'])['entries'][0]['source_event'], source)
