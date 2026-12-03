"""Check the host-configured ranker on real scoped evidence and a locked development pair."""
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from contextrail import Store,Target
from contextrail.evidence_memory import consolidate,preload
from contextrail.hybrid_ranker import LocalHybridRanker
from contextrail.models import Scope
FIXTURES=Path(__file__).resolve().parents[1]/'research'/'memory-consolidation-pilot'/'second-pass'/'abstention'
class EvidenceAbstention(TestCase):
    def test_host_omits_unsupported_evidence_and_preserves_supported_rule(self):
        root=os.environ.get('RAIL_MODEL_CACHE')
        if not root:self.skipTest('Needs the two pre-downloaded FastEmbed models')
        lock=json.loads((FIXTURES/'dev-lock.json').read_text(encoding='utf-8-sig'))
        data=json.loads((FIXTURES/'development.json').read_text(encoding='utf-8-sig'))
        gold=json.loads((FIXTURES/'development-gold.json').read_text(encoding='utf-8-sig'))
        with patch.dict(os.environ,{'RAIL_MIN_RERANK_SCORE':str(lock['selected']['cutoff'])}):
            ranker=LocalHybridRanker(root)
            store=Store(':memory:'); self.addCleanup(store.close)
            scope=Scope('test','venue','dev','policy')
            lease=store.create_task(scope,Target('writer','local','test'),'Use venue policy',allowed_providers=('local',))
            store.register_reader(scope,lease,Target('reader','local','test'))
            for name,text in data['docs'].items():
                ref=store.put(scope,lease,name,text.encode('utf-8'),expected_revision=0)
                store.add_task_state(scope,lease,kind='decision',text=text,sources=(ref,))
            consolidate(store,scope,lease)
            bad=lock['negative_witness'];good=lock['positive_witness']
            bad_packet=preload(store,scope,'reader',data['queries'][bad],budget=4096,ranker=ranker)
            good_packet=preload(store,scope,'reader',data['queries'][good],budget=4096,ranker=ranker)
            self.assertEqual([e['source']['name'] for e in bad_packet['entries']],[],f"Unsupported query {bad} must yield no historical evidence")
            self.assertIn(gold[good],[e['source']['name'] for e in good_packet['entries']])
