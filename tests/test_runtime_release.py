"""Exercise source switching through real consumers and a shared durable store."""

from dataclasses import asdict
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from contextrail import Lease, Scope, Selection, Store, Target
from contextrail.errors import AccessDenied, Conflict
from contextrail.runtime_release import activate
from contextrail.store import CORE_SCHEMA_VERSION


CONSUMER = '''
from pathlib import Path
import json,sys
from contextrail import Compiler,Scope,Store
root=Path(sys.argv[1]);data=json.loads((root/'task.json').read_text())
with Store(root/'.context-rail/state.sqlite3') as store:
    packet=Compiler(store).compile(Scope(**data['scope']),data['snapshot'],'owner',
        budget=6000 if sys.argv[2]=='query' else 50000,**({'query':'refund'} if sys.argv[2]=='query' else {}))
    print(json.dumps([row['text'] for row in json.loads(packet.body)['evidence']]))
'''


class RuntimeReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='rail runtime 中文 ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        repo = Path(__file__).resolve().parents[1]
        package = repo / 'contextrail'
        # Actual prior Compiler is the frozen consumer baseline; it cannot
        # perform R03 query selection. Other source files remain ordinary code.
        legacy = subprocess.check_output(['git', 'show', 'e5951d25:contextrail/context.py'], cwd=repo)
        shutil.copytree(package, self.root / 'contextrail', ignore=shutil.ignore_patterns('__pycache__'))
        (self.root / 'contextrail/context.py').write_bytes(legacy)
        self.original_entry = (self.root / 'contextrail/__init__.py').read_bytes()
        for name in ('baseline', 'candidate'):
            release = self.root / '.context-rail/releases' / name
            shutil.copytree(package, release / 'contextrail', ignore=shutil.ignore_patterns('__pycache__'))
            (release / 'runtime-release.json').write_text(json.dumps({'schema': 1, 'release_id': name,
                'revision': name, 'store_schema': CORE_SCHEMA_VERSION, 'workspace': str(self.root)}), encoding='utf-8')
            if name == 'baseline':
                (release / 'contextrail/context.py').write_bytes(legacy)
        self.scope = Scope('tenant', 'project', 'branch', 'runtime-task')
        with Store(self.root / '.context-rail/state.sqlite3') as store:
            owner = store.create_task(self.scope, Target('owner', 'local', 'test'), 'Answer the refund policy',
                                      allowed_providers=('local',))
            hard = store.put(self.scope, owner, 'rule', b'Never charge twice.', expected_revision=0)
            source = store.put(self.scope, owner, 'facts.md', b'# Old notes\n' + b'x' * 18000
                               + b'\n# Refund\nRefund limit is 42.\n', expected_revision=0)
            self.selections = (Selection(hard, required=True), Selection(source))
            self.snapshot = store.snapshot(self.scope, owner, self.selections)
        self.task(self.snapshot)

    def task(self, snapshot):
        (self.root / 'task.json').write_text(json.dumps({'scope': asdict(self.scope), 'snapshot': snapshot}), encoding='utf-8')

    def consume(self, mode='query'):
        result = subprocess.run([sys.executable, '-c', CONSUMER, str(self.root), mode],
                                cwd=self.root, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, 'The selected runtime must deliver the requested evidence: '
                         + result.stderr.decode('utf-8', 'replace'))
        return '\n'.join(json.loads(result.stdout))

    def test_activation_routes_existing_workspace_consumer_to_exact_query_evidence(self):
        activate(self.root, 'candidate', expected_entry=self.original_entry)
        text = self.consume()
        self.assertIn('Never charge twice.', text)
        self.assertIn('Refund limit is 42.', text)
        self.assertNotIn('# Old notes', text)

    def test_compatible_rollback_keeps_business_data_written_after_activation(self):
        activate(self.root, 'candidate', expected_entry=self.original_entry)
        self.assertIn('Refund limit is 42.', self.consume())
        with Store(self.root / '.context-rail/state.sqlite3') as store:
            update = store.put(self.scope, Lease('owner', 0), 'new-correction', b'Escalate refunds above 42.', expected_revision=0)
            self.task(store.snapshot(self.scope, Lease('owner', 0), (*self.selections, Selection(update, required=True))))
        activate(self.root, 'baseline', expected_generation=1)
        text = self.consume('full')
        self.assertIn('Escalate refunds above 42.', text)
        self.assertIn('Refund limit is 42.', text)
        activate(self.root, 'candidate', expected_generation=2)
        self.assertIn('Escalate refunds above 42.', self.consume())

    def test_stale_writer_and_outside_release_cannot_replace_active_runtime(self):
        activate(self.root, 'candidate', expected_entry=self.original_entry)
        with self.assertRaises(Conflict):
            activate(self.root, 'baseline', expected_generation=0)
        with self.assertRaises(AccessDenied):
            activate(self.root, '../other-workspace', expected_generation=1)
        self.assertIn('Refund limit is 42.', self.consume())

    def test_unreviewed_entry_edit_is_not_overwritten(self):
        with self.assertRaises(Conflict):
            activate(self.root, 'candidate', expected_entry=b'an older entry that the caller reviewed')
        self.assertIn('Refund limit is 42.', self.consume('full'))

    def test_incompatible_rollback_is_rejected_without_reverting_business_data(self):
        activate(self.root, 'candidate', expected_entry=self.original_entry)
        with Store(self.root / '.context-rail/state.sqlite3') as store:
            update = store.put(self.scope, Lease('owner', 0), 'refund-update', b'New accepted refund ID: 761.', expected_revision=0)
            self.task(store.snapshot(self.scope, Lease('owner', 0), (*self.selections, Selection(update, required=True))))
        metadata = self.root / '.context-rail/releases/baseline/runtime-release.json'
        value = json.loads(metadata.read_text(encoding='utf-8'))
        value['store_schema'] = 10
        metadata.write_text(json.dumps(value), encoding='utf-8')
        with self.assertRaises(Conflict):
            activate(self.root, 'baseline', expected_generation=1)
        self.assertIn('New accepted refund ID: 761.', self.consume())
