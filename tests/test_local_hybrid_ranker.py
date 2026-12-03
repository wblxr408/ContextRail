"""Small, opt-in retrieval evaluation using local model files and public synthetic text."""
import os
import unittest

from contextrail.models import Ref
from contextrail.semantic import LexicalCohesionRanker, SemanticIndex, SemanticNode

DOC = {
    'a': 'Undo the last release by restoring the previous stable build from the backup.',
    'b': 'New employees must request a badge from the reception desk before entering the office.',
    'c': 'Customer invoices must specify both the tax rate and the payment deadline.',
    'd': 'Water the seedlings only when the top layer of soil feels dry.',
    'e': 'Images in the gallery must include an accessible description for screen readers.',
    'f': 'Audit label EVT_QUEUE_FULL identifies exhausted queue capacity.',
}
CASES = [('怎么把失败的部署回退到上一个稳定版本', 'a'),
         ('刚入职的同事去哪里领取门禁证件', 'b'),
         ('开给客户的账单需要标明哪些税费和付款日期', 'c'),
         ('什么时候该给幼苗浇水', 'd'),
         ('图库怎样方便盲人使用', 'e'),
         ('EVT_QUEUE_FULL', 'f')]


@unittest.skipUnless(os.getenv('RAIL_MODEL_CACHE') or os.getenv('RAIL_RANK_BASELINE'), 'opt-in local model evaluation')
class BilingualRetrieval(unittest.TestCase):
    def test_rank_the_source_needed_to_answer_each_question(self):
        nodes = tuple(SemanticNode(k, Ref(k, 1), '0'*64, 'paragraph', k) for k in DOC)
        index=SemanticIndex('pilot', (), nodes, ())
        if os.getenv('RAIL_RANK_BASELINE'):
            ranker=LexicalCohesionRanker()
        else:
            from contextrail.hybrid_ranker import LocalHybridRanker
            ranker=LocalHybridRanker(os.environ['RAIL_MODEL_CACHE'])
        outcomes=[]
        for query,expected in CASES:
            res=ranker.rank(query,index,DOC,config={'limit':1})
            outcomes.append((res.ranked[0].node_id if res.ranked else None,expected))
        self.assertEqual([e for _,e in outcomes], [x for x,_ in outcomes], outcomes)
