"""A caller asks for the original session positions, never generated answers."""
import sqlite3
import unittest

from contextrail import ContextTools, event_stream, source_events
from contextrail.errors import InvalidRequest
from contextrail.session_retrieval import SessionIndex
from .common import RailTest


def role_rank(question, sessions):
    return SessionIndex(sessions).search(question)


def turn(text, role="user", **meta):
    return {"role": role, "content": text, **meta}


class SessionRanking(unittest.TestCase):
    def test_advice_can_recover_a_personal_constraint_without_losing_the_first_four(self):
        query = "Can you recommend a pottery studio after work for my first day?"
        sessions = [[turn("Pottery studio " + color, "assistant")] for color in
                    ("red", "blue", "pink", "grey", "green", "white", "yellow")]
        history = ["I only have time after work.", "For my first day I prefer silence."]
        sessions.append([turn(text) for text in history])
        ranked = SessionIndex(sessions).search(query)
        self.assertEqual(ranked, [0, 1, 2, 3, 7])
        old = SessionIndex(sessions, strategy="fusion").search(query)
        self.assertEqual(old, [0, 1, 2, 3, 4])
        self.assertEqual(SessionIndex.rank_once(sessions, query, strategy="fusion"), old)
        self.assertEqual(ranked[:4], old[:4])
        self.assertEqual(SessionIndex.rank_once(sessions, query), ranked)
        self.assertEqual(SessionIndex(sessions).search(query, limit=2), ranked[:2])
        self.assertEqual(SessionIndex(sessions).search(query, limit=10), [0, 1, 2, 3, 7, 4, 5, 6])
        for other in ([turn(text, "assistant") for text in history],
                      [turn("Can you recommend a place?")] * 3,
                      [turn("For my first day after work.")]):
            with self.subTest(other=other):
                sessions[-1] = other
                self.assertEqual(SessionIndex(sessions).search(query), old)
                self.assertEqual(SessionIndex.rank_once(sessions, query), old)

    def test_unseen_compound_can_find_a_user_stem_but_not_an_assistant_guess(self):
        query = "Any ideas for a handpainted birthday card after work?"
        sessions = [[turn("Birthday card " + color, "assistant")] for color in
                    ("red", "blue", "pink", "grey", "green", "white")]
        sessions += [[turn("I like to draw by hand.")],
                     [turn("I paint in watercolor."), turn("Try this card.", "assistant")]]
        ranked = SessionIndex(sessions).search(query)
        self.assertEqual(ranked, [0, 1, 2, 3, 7])
        self.assertEqual(SessionIndex.rank_once(iter(sessions), query), ranked)
        self.assertEqual(SessionIndex(sessions).search(query, limit=8), [0, 1, 2, 3, 7, 4, 5])
        # Decomposition requires two attested parts and a user-authored stem.
        for replacement in ([], [turn("I draw by hand.")]):
            sessions[6] = replacement
            if replacement:
                sessions[7][0] = turn("I paint in watercolor.", "assistant")
            with self.subTest(replacement=replacement):
                self.assertEqual(SessionIndex.rank_once(sessions, query), [0, 1, 2, 3, 4])
                self.assertEqual(SessionIndex(sessions).search(query), [0, 1, 2, 3, 4])

    def test_choice_does_not_lose_work_and_time_constraints_in_top_five(self):
        sessions = [[turn("I like the " + name + " pottery studio.")] for name in
                    ("red","green","big","blue","old","family")]
        sessions.append([turn("I can only do pottery after work and my time is limited to Thursdays.")])
        question = "Can you recommend a pottery studio for my time after work?"
        index = SessionIndex(sessions)
        ranking = index.search(question)
        self.assertIn(6, ranking)
        self.assertEqual(ranking, index.search(question, limit=7)[:5])
        self.assertEqual(ranking[:1],SessionIndex(sessions,strategy="topic").search(question,limit=1))
        self.assertEqual(index.search("Can you recommend a kayak for my time after work?"), [])

    def test_advice_questions_keep_context_even_when_it_looks_like_framing(self):
        from .measure_session_upgrade import guarded

        cases = [
            ("Can you recommend some coffee for my first day at work?",
             "At work on my first day, I need a small espresso.", "coffee beans from ",
             "mexico ethiopia tanzania peru colombia china"),
            ("Any ideas for a new class after work?",
             "My new class after work should start at seven.", "Ideas for a class in ",
             "yoga pilates piano french dance biology"),
            ("Can you recommend another brand for my commute to work?",
             "For my commute to work I intend to use another brand of earplugs.", "I commute to ",
             "peru mexico greece india england china"),
        ]
        for question, target, prefix, topics in cases:
            with self.subTest(question=question):
                sessions = [[turn(prefix + t)] for t in topics.split()] + [[turn(target)]]
                ranking = guarded(SessionIndex(sessions,strategy="topic"), question)
                self.assertIn(6, ranking)
                self.assertEqual(len(set(ranking)), 5)
                self.assertEqual(ranking[:3], SessionIndex(sessions, strategy="topic").search(question, limit=3))
        self.assertEqual(guarded(SessionIndex([[turn("Any tips on cooking?")]],strategy="topic"), "Any tips on kryptonite?"), [])

    def test_topic_support_can_rerank_but_cannot_introduce_nonmatches(self):
        sessions = [[turn("camera puzzle")], [turn("camera lens")], [turn("camera lens")],
                    [turn("camera yellow")], [turn("lens")]] + [[turn("garden")]] * 11
        self.assertEqual(role_rank("camera", sessions), [1, 2, 0, 3])
        self.assertEqual(SessionIndex(sessions, strategy="role").search("camera"), [0, 1, 2, 3])

    def test_all_filler_queries_have_a_literal_fallback_and_unknown_subjects_do_not(self):
        index = SessionIndex([[turn("the new year")], [turn("how to get help")]])
        self.assertEqual(index.search("year"), [0])
        self.assertEqual(index.search("how to get kryptonite"), [])
        self.assertEqual(SessionIndex([[turn("car")]], strategy="role").search("cars"), [])
        with self.assertRaises(InvalidRequest):
            SessionIndex([], strategy="unknown")

    def test_preference_question_retains_inflected_subject_over_generic_questions(self):
        sessions = [
            [turn(f"I'm thinking about trying something new with {topic}. Any suggestions?")]
            for topic in ("fishing", "camping", "cycling", "quilting", "gardening", "running")
        ] + [[turn("I love strong black coffees, especially espresso.")]]
        question = "I'm thinking about trying a new coffee. Any suggestions?"
        self.assertEqual(role_rank(question, sessions)[0], 6)

    def test_plurals_work_in_both_directions_without_matching_embedded_words(self):
        sessions = [[turn("I chose a carrier for my pet.")], [turn("My car is red.")]]
        self.assertEqual(role_rank("cars", sessions), [1])
        self.assertEqual(role_rank("property", [[turn("properties")]]), [0])

    def test_a_shared_subject_in_one_turn_survives_conversational_filler(self):
        sessions = [[turn("I've been wondering if it's a good idea to start gardening this month.")],
                    [turn("My community garden supplied the local high school.")]]
        self.assertEqual(role_rank("I've been wondering if it's a good idea to visit my high school.", sessions)[0], 1)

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


class SingleRanking(unittest.TestCase):
    def test_single_view_matches_reusable_order_at_every_boundary(self):
        phrases = ["work class 1986", "classes after work", "mice parties", "mouse party",
                   "lunch pottery 首选陶器", "pottery ceramic", "pottery ceramic", "cars bus",
                   "CARS glass business", "123456", "first time", ""]
        for count in (0, 1, 2, 11, 12, 32, 256, 257):
            sessions = [[turn(phrases[i % len(phrases)]), turn(str(i % 5), "assistant")]
                        for i in range(count)]
            for question in ("pottery", "陶器", "mouse party", "class bus glass", "the first time",
                             "Can you recommend a pottery class after work?", "123456", "unknown", ""):
                with self.subTest(count=count, question=question):
                    ranked = SessionIndex(sessions).search(question, limit=count)
                    self.assertEqual(SessionIndex.rank_once(sessions, question, limit=count), ranked)
                    self.assertEqual(SessionIndex.rank_once(iter(sessions), question, limit=3), ranked[:3])

    def test_single_lookup_retains_no_positional_index_for_unrelated_words(self):
        import tracemalloc
        # Twenty-four repetitive transcripts make a large reusable index even
        # though this consumer will only ever ask one question of this view.
        text = " ".join(f"marker{i}" for i in range(80))
        sessions = [[turn(text)] * 22 + [turn(f"topic{i}")] for i in range(24)]

        def peak(search):
            tracemalloc.start()
            try:
                self.assertEqual(search(sessions, "topic17"), [17])
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()

        full = peak(lambda docs, q: SessionIndex(docs).search(q))
        self.assertLess(peak(SessionIndex.rank_once), full // 2)


class HistoricalRanking(RailTest):
    question = "I'm thinking about trying a new coffee blend. Any suggestions?"
    target = "I love strong black coffees, especially espresso."

    def setUp(self):
        super().setUp()
        root = self.path.parent
        self.db = sqlite3.connect(root / "state.sqlite")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("CREATE TABLE jobs(source TEXT);" + source_events.SCHEMA + event_stream.SCHEMA)
        self.tools = ContextTools(self.store, self.scope, self.a.session, query_binding={
            "schema": 1, "workspace": str(root), "task": self.scope.task, "memory_home": str(root),
            "native_sessions": [{"client": "codex", "session": "visible"}],
        })
        self.capture(1, turn("I'm thinking about trying something new with fishing. Any suggestions?"))
        self.capture(2, turn(self.target))
        self.capture(3, turn("I can offer coffee suggestions for a new variety.", role="assistant"))
        self.capture(4, turn(self.question), session="other")

    def capture(self, day, message, *, session="visible"):
        row = dict(type="response_item", timestamp=f"2026-01-{min(day, 28):02d}T00:00:00Z",
                   payload={"type": "message", "id": f"event-{day}", **message})
        with self.db:
            self.db.execute("BEGIN")
            event_stream.capture_record(self.db, "codex", row, dict(session=session, cwd=str(self.path.parent)),
                                        "fixture.jsonl", day, day + 1, {}, source_events.workspace_key)

    def page(self, offset=0, limit=5, **options):
        result = self.tools.call("context.query", dict(
            queries=[self.question], sources=["events"], limits={"events": limit},
            offsets={"events": offset}, budget=16384, refresh=True, **options))
        return result["queries"][0]["hits"]

    def body(self, hit):
        ref = hit["ref"]
        return event_stream.get_event(self.db, ref["workspace"], ref["client"],
                                      ref["native_session"], ref["event_id"])["data"]["text"]

    def test_relevance_prefers_user_evidence_and_paginates_the_same_bound_view(self):
        hits = self.page()
        self.assertEqual(self.body(hits[0]), self.target)
        self.assertEqual([hit["source_session"] for hit in hits], ["visible"] * 3)
        self.assertEqual([self.page(i, 1)[0]["ref"] for i in range(3)], [h["ref"] for h in hits])
        self.assertEqual(self.page(3, 1), [])

    def test_compound_advice_preserves_event_scope_and_pagination(self):
        self.question = "Any ideas for a handpainted birthday card after work?"
        for day in range(5, 11):
            self.capture(day, turn(f"Birthday card by hand, design {day}.", "assistant"))
        target = "I paint watercolor card designs. " + "Cerulean wash and pigment. " * 20
        self.capture(11, turn(target))
        self.capture(12, turn("I paint a birthday card by hand."), session="other")
        hits = self.page()
        self.assertEqual(self.body(hits[4]), target)
        self.assertEqual([self.page(i, 1)[0]["ref"] for i in range(5)], [h["ref"] for h in hits])
        self.assertTrue(all(h["source_session"] == "visible" for h in hits))

    def test_history_order_and_exclusive_date_boundaries_are_preserved(self):
        timeline = self.page(view="timeline")
        self.assertEqual(self.body(timeline[1]), self.target)
        self.assertEqual([h["time"]["occurred_at"][:10] for h in timeline],
                         ["2026-01-01", "2026-01-02", "2026-01-03"])
        bounded = self.page(since="2026-01-02T00:00:00Z", until="2026-01-03T00:00:00Z")
        self.assertEqual([self.body(h) for h in bounded], [self.target])

    def test_tool_results_keep_their_positions_between_ranked_messages(self):
        self.capture(5, dict(type="function_call_output", call_id="tool-5", output=self.question))
        hits = self.page()
        self.assertEqual(hits[0]["title"], "tool.result")
        self.assertEqual(self.body(hits[1]), self.target)
        self.assertEqual(self.page(1, 1)[0]["ref"], hits[1]["ref"])

    def test_large_windows_retain_lexical_order_for_every_page(self):
        for i in range(5, 259):
            self.capture(i, turn(f"coffee garden {i}"))
        first = self.page(0, 1)
        self.assertIn("fishing", self.body(first[0]))
        self.assertEqual(self.body(self.page(2, 1)[0]), "coffee garden 258")
        self.assertEqual(self.body(self.page(256, 1)[0]), self.target)
