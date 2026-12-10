"""Task cost at the host receipt, actual tool invocation and public report boundaries."""
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest

from contextrail import Compiler, Scope, Selection, Store, Target
from contextrail.accounting import HostAccounting
from contextrail.errors import Conflict
from contextrail.host import ContextTools


class TaskCostContract(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "rail.sqlite")
        self.addCleanup(self.store.close)
        self.scope = Scope("tenant", "project", "branch", "task")
        self.target = Target("agent", "provider", "model")
        self.lease = self.store.create_task(self.scope, self.target, "Recover the exact rule", allowed_providers=("provider",))
        self.ref = self.store.put(self.scope, self.lease, "rule", b"Keep this rule", expected_revision=0)
        snap = self.store.snapshot(self.scope, self.lease, (Selection(self.ref),))
        self.packet = Compiler(self.store).compile(self.scope, snap, "agent", budget=12000)
        self.meter = HostAccounting(self.store, self.scope, "agent")
        self.tools = ContextTools(self.store, self.scope, "agent")

    def report(self):
        return self.tools.call("context.metrics", {"view": "task_cost"})

    def receipt(self, name, **fields):
        return self.meter.record_request(self.packet, observation_id=name, **fields)

    def test_known_spend_with_one_effect_includes_summary_and_failed_transport(self):
        failed = dict(operation_id="answer", usage_format="openai_responses",
                      usage={"input_tokens": 20, "output_tokens": 2,
                             "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 1}},
                      request_cost=0.125, error_code="interrupted", phase="recovery")
        self.receipt("answer-1", **failed)
        self.receipt("answer-1", **failed)  # resubmit the same usage receipt
        self.receipt("answer-2", operation_id="answer", attempt=2, phase="recovery",
                     usage_format="openai_responses", usage={"input_tokens": 12, "output_tokens": 3,
                     "input_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 0}}, request_cost=0.25)
        self.receipt("summary", phase="summary", usage_format="openai_responses",
                     usage={"input_tokens": 6, "output_tokens": 2,
                            "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0}}, request_cost=0.0625)
        self.meter.call_tool(self.tools, "context.search", {"query": "rule"}, request_observation_id="answer-1")
        for _ in range(2):
            self.meter.call_tool(self.tools, "context.get", asdict(self.ref), observation_id="read",
                                 request_observation_id="answer-2")
        if self.store.begin_action(self.scope, self.lease, "answer"):
            self.store.finish_action(self.scope, self.lease, "answer", state="succeeded")
        self.assertFalse(self.store.begin_action(self.scope, self.lease, "answer"))
        for _ in range(2):
            self.meter.record_task_outcome(self.lease, "succeeded", request_attempts=3)
        report = self.report()
        self.assertEqual(report["requests"]["attempts"], 3)
        self.assertEqual(report["requests"]["failed"], 1)
        self.assertEqual(report["requests"]["retry_attempts"], 1)
        self.assertEqual(report["requests"]["by_phase"]["summary"]["known_cost_usd"], 0.0625)
        units = report["requests"]["by_unit"]["tokens"]
        self.assertEqual([units[k] for k in ("input_units","cached_input_units","cache_write_units","output_units")],
                         [38,14,1,7])
        self.assertEqual(report["cost_per_success_usd"], 0.4375)
        self.assertEqual(report["units_per_success"], {"tokens": 45})
        self.assertEqual(report["actions"], {"succeeded": 1})
        self.assertEqual(report["tools"]["attempts"], 3)
        self.assertEqual(report["tools"]["retrieval_attempts"], 1)
        self.assertEqual(report["tools"]["recovery_attempts"], 2)
        self.assertEqual(report["tools"]["known_readback_bytes"], 28)
        with self.assertRaises(Conflict):
            self.meter.record_task_outcome(self.lease, "failed", request_attempts=3)

    def test_unknown_partial_and_unobserved_attempts_stay_unpriced(self):
        self.receipt("reported", request_cost=0.125)
        self.receipt("no-usage", error_code="timeout")
        self.meter.record_task_outcome(self.lease, "succeeded", request_attempts=3)
        report = self.report()
        self.assertEqual(report["requests"]["known_cost_usd"], 0.125)
        self.assertEqual(report["requests"]["missing_attempts"], 1)
        self.assertEqual(report["requests"]["unknown_cost_attempts"], 1)
        self.assertIsNone(report["cost_per_success_usd"])
        self.assertIsNone(report["total_cost_usd"])
        self.assertIsNone(report["units_per_success"])
        self.assertIsNone(report["requests"]["by_unit"]["unknown"]["input_units"])

    def test_cost_and_task_success_unknown_until_host_verifies_completion(self):
        self.receipt("receipt", request_cost=0.5)
        other = Scope("tenant", "project", "branch", "other")
        lease = self.store.create_task(other, self.target, "Other task", allowed_providers=("provider",))
        self.store.begin_action(other, lease, "other-action")
        original = self.tools.call("context.metrics", {})
        self.assertEqual(original.get("task_cost_view"), {"view":"task_cost"})
        report = self.report()
        self.assertIsNone(report["successful_tasks"])
        self.assertIsNone(report["total_cost_usd"])
        self.assertEqual(report["actions"], {})

    def test_failed_task_keeps_cost_without_success_denominator(self):
        self.receipt("charged", error_code="invalid_response", request_cost=0.25)
        self.meter.record_task_outcome(self.lease, "failed", request_attempts=1)
        report = self.report()
        self.assertEqual(report["successful_tasks"], 0)
        self.assertEqual(report["total_cost_usd"], 0.25)
        self.assertIsNone(report["cost_per_success_usd"])

    def test_evaluation_returns_same_ledger_for_summary_read_and_final_reply(self):
        from contextrail.evaluation.agent import MinimalApiAgent
        from contextrail.evaluation.models import ModelReply, ModelUsage, ToolCall
        from contextrail.evaluation.pricing import PriceBook
        from contextrail.evaluation.tasks import StressTask, Evidence

        class ScriptedModel:
            provider = "local-fixture"
            model = "scripted"

            def __init__(self):
                self.replies = iter((
                    ModelReply("Read the current rule", usage=ModelUsage(8, 3), retries=0),
                    ModelReply("", (ToolCall("read", "context.get", {"name":"rule","revision":1}),),
                               usage=ModelUsage(10, 2), retries=0),
                    ModelReply('{"facts":["Keep this rule"]}', usage=ModelUsage(12, 4), retries=0),
                ))

            def complete(self, messages, tools):
                return next(self.replies)

        task = StressTask("bill", "Rule", "Recover the rule", ("Keep this rule",),
                          (Evidence("rule", "Keep this rule", fact="Keep this rule"),))
        agent = MinimalApiAgent(ScriptedModel(), price_book=PriceBook("fixture", 1, 1))
        result = agent.run(task, "B-summary")
        self.assertTrue(result.success)
        report = getattr(result, "task_cost", None)
        self.assertIsInstance(report, dict)
        self.assertEqual(report["requests"]["by_phase"]["summary"]["attempts"], 1)
        self.assertEqual(report["tools"]["known_readback_bytes"], 14)
        self.assertEqual(report["tools"]["linked_attempts"], 1)
        self.assertAlmostEqual(report["cost_per_success_usd"], 39 / 1_000_000)
