import unittest
from contextrail import coevo


class Coevolution(unittest.TestCase):
    def test_temporal_expansion_feedback_repair_and_alternation(self):
        graph = coevo.empty()
        for i, (word, vector) in enumerate([("tax", [1, 0]), ("invoice", [0, 1])]):
            coevo.insert(
                graph,
                str(i),
                {"description": word, "keywords": [word], "vector": vector, "time": i},
                previous=["0"] if i else [],
            )
        route = coevo.plan(
            "tax",
            {
                "dense_queries": ["tax"],
                "sparse_queries": ["tax"],
                "keywords": ["tax"],
                "route_prior": [0.6, 0.4],
                "confidence": 1,
            },
        )
        hits, route_info = coevo.retrieve(graph, route, [[1, 0]], k=2)
        self.assertEqual(hits[0]["id"], "0")
        self.assertIn("time", hits[1]["channels"])
        before = graph["nodes"]["0"]["q"]
        coevo.credit(graph, hits, {}, 1, 0, True)
        self.assertEqual(graph["nodes"]["0"]["q"], before)
        coevo.credit(graph, hits, {"0": 1, "1": 0}, 1, 0, True)
        self.assertGreater(graph["nodes"]["0"]["q"], before)
        original = graph["nodes"]["0"]["q"]
        coevo.repair(
            graph,
            "0",
            {
                "description": "new tax terminology",
                "keywords": ["vat"],
                "vector": [1, 0],
                "time": 0,
            },
            [],
        )
        self.assertEqual(graph["nodes"]["0"]["q"], original)
        self.assertEqual(graph["nodes"]["0"]["keywords"], ["vat"])
        prior = coevo.route_weight(graph, route, [1, 0])
        for _ in range(10):
            coevo.learn(graph, route, [1, 0], 0.9, 1)
        self.assertGreater(coevo.route_weight(graph, route, [1, 0]), prior)
