"""A caller asks for the original session positions, never generated answers."""
import unittest

from contextrail.errors import InvalidRequest
from contextrail.session_retrieval import SessionIndex


def role_rank(question, sessions):
    return SessionIndex(sessions).search(question)


def turn(text, role="user", **meta):
    return {"role": role, "content": text, **meta}


class SessionRanking(unittest.TestCase):
    def test_chinese_content_and_overlapping_terms(self):
        sessions = [[turn("我的宠物喜欢散步")], [turn("退款请保留原始发票和付款记录")]]
        self.assertEqual(role_rank("发票 退款", sessions), [1])

    def test_user_statement_beats_suggestions_and_split_mentions(self):
        sessions = [
            [turn("violet kayak", "assistant")],
            [turn("violet"), turn("kayak")],
            [turn("violet kayak")],
        ]
        self.assertEqual(role_rank("violet kayak", sessions)[0], 2)

    def test_metadata_is_never_evidence_and_ties_keep_original_order(self):
        sessions = [[turn("unrelated", title="bravo", has_answer=True)],
                    [turn("bravo")], [turn("bravo")]]
        self.assertEqual(role_rank("bravo", sessions), [1, 2])
        self.assertEqual(role_rank("bravo bravo", sessions), [1, 2])
        self.assertEqual(role_rank("noresults", sessions), [])
        self.assertEqual(role_rank("bravo", []), [])

    def test_queries_are_independent_and_positions_reference_the_supplied_view(self):
        sessions = [[turn("red 318")], [turn("blue 701")], [turn("red 802")]]
        index = SessionIndex(sessions)
        self.assertEqual(index.search("red", limit=1), [0])
        self.assertEqual(index.search("BLUE"), [1])
        self.assertEqual(index.search("red"), [0, 2])
        self.assertEqual(index.search("red", limit=0), [])
        self.assertEqual(SessionIndex(sessions[1:]).search("318"), [])
        with self.assertRaises(InvalidRequest):
            index.search("red", limit=-1)
        with self.assertRaises(InvalidRequest):
            SessionIndex([[{"role": "user", "content": None}]])
