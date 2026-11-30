"""Consumer contracts for recovering bounded evidence across model turns."""

from dataclasses import asdict
import json

from contextrail import ContextController, ContextTools, Ref, RequestBudget, Selection, SelectionGroup
from contextrail.errors import AccessDenied, BudgetExceeded, InvalidRequest
from .common import RailTest


class RangeRecoveryTests(RailTest):
    def controller(self, snapshot, budget=50_000, **options):
        return ContextController(self.compiler, self.scope, snapshot, self.a.session,
                                 budget=RequestBudget(budget), **options)

    def observe(self, controller, ref):
        result = ContextTools(self.store, self.scope, self.a.session).call("context.get", asdict(ref))
        return controller.observe_tool_result("context.get", result)

    def text(self, packet, name):
        body = json.loads(packet.body)
        return [entry["text"] for entry in body.get("stable_evidence", []) + body["evidence"]
                if entry["ref"]["name"] == name]

    def test_small_read_keeps_only_exact_bytes_even_when_whole_page_would_fit(self):
        source = self.put("diagnostic", b"answer=42\n" + b"irrelevant detail\n" * 1000)
        wanted = Ref(source.name, source.revision, 0, 10)
        controller = self.controller(self.snapshot(Selection(source)))
        self.observe(controller, wanted)
        packet = controller.compile("modify").packet
        self.assertEqual(self.text(packet, source.name), ["answer=42\n"])
        self.assertEqual(packet.included, (wanted,))
        self.assertIn(source, packet.omitted)

    def test_bounded_read_fits_budget_with_original_hard_constraint(self):
        contract = self.put("contract", b"Never charge twice.")
        source = self.put("diagnostic", b"answer=42\n" + b"x" * 30_000)
        wanted = Ref(source.name, source.revision, 0, 10)
        controller = self.controller(self.snapshot(Selection(contract, required=True), Selection(source)), 4000)
        self.observe(controller, wanted)
        try:
            packet = controller.compile("modify").packet
        except BudgetExceeded:
            self.fail("A 10-byte recovery and the hard constraint must fit the 4000-byte request.")
        self.assertEqual(self.text(packet, source.name), ["answer=42\n"])
        self.assertIn(contract, packet.included)
        self.assertLessEqual(packet.units, 4000)

    def test_overlapping_reads_are_delivered_once_and_cleared_independently(self):
        source = self.put("source", b"0123456789abcdefghij")
        controller = self.controller(self.snapshot(Selection(source)))
        left, right = Ref(source.name, 1, 2, 10), Ref(source.name, 1, 7, 15)
        self.observe(controller, left)
        self.observe(controller, right)
        self.assertEqual(self.text(controller.compile("modify").packet, source.name), ["23456789abcde"])
        controller.clear_recovery(left)
        self.assertEqual(self.text(controller.compile("modify").packet, source.name), ["789abcde"])

    def test_range_selection_allows_contained_reads_but_not_expansion_or_other_version(self):
        source = self.put("source", b"0123456789abcdefghij")
        selected, wanted = Ref(source.name, 1, 4, 16), Ref(source.name, 1, 7, 10)
        sid = self.snapshot(Selection(selected))
        controller = self.controller(sid)
        try:
            self.observe(controller, wanted)
        except InvalidRequest:
            self.fail("A same-version window inside a snapshot selection must be recoverable.")
        self.assertEqual(self.text(controller.compile("modify").packet, source.name), ["789"])
        for denied in (Ref(source.name, 1, 3, 10), Ref(source.name, 1, 7, 17),
                       Ref(source.name, 1, 7), Ref(source.name, 2, 7, 10), Ref("outside", 1, 7, 10)):
            with self.subTest(denied=denied):
                with self.assertRaises(InvalidRequest):
                    controller.request(denied)
                with self.assertRaises(AccessDenied):
                    self.compiler.compile(self.scope, sid, self.a.session, budget=50_000, requested=(denied,))

    def test_window_inherits_parent_transitive_dependencies_without_whole_parent(self):
        source = self.put("source", b"answer=42\n" + b"x" * 20_000)
        contract, policy = self.put("contract", b"Use cents."), self.put("policy", b"Check permission.")
        sid = self.snapshot(Selection(source), Selection(contract), Selection(policy))
        controller = self.controller(sid, dependencies={source: (contract,), contract: (policy,)})
        wanted = Ref(source.name, 1, 0, 10)
        self.observe(controller, wanted)
        packet = controller.compile("modify").packet
        self.assertEqual(self.text(packet, source.name), ["answer=42\n"])
        self.assertTrue({wanted, contract, policy}.issubset(packet.included))

    def test_range_cannot_split_transitively_overlapping_atomic_groups(self):
        a, b, c = self.put("a", b"condition A"), self.put("b", b"condition B"), self.put("c", b"x" * 10_000)
        sid = self.store.snapshot(self.scope, self.lease, (Selection(a), Selection(b), Selection(c)),
                                  groups=(SelectionGroup("ab", (a, b)), SelectionGroup("bc", (b, c))))
        controller = self.controller(sid)
        self.observe(controller, Ref(a.name, 1, 0, 4))
        packet = controller.compile("modify").packet
        self.assertEqual(set(packet.included), {a, b, c})
        controller.budget = RequestBudget(4000)
        with self.assertRaises(BudgetExceeded):
            controller.compile("modify")

    def test_small_range_does_not_replace_required_whole_source(self):
        source = self.put("contract", b"retry only if status says not charged")
        controller = self.controller(self.snapshot(Selection(source, required=True)))
        self.observe(controller, Ref(source.name, 1, 0, 5))
        self.assertEqual(self.text(controller.compile("modify").packet, source.name),
                         ["retry only if status says not charged"])

    def test_inactive_recovery_expires_after_two_turns_and_can_be_read_again(self):
        source = self.put("diagnostic", b"answer=42\n" + b"x" * 20_000)
        wanted = Ref(source.name, 1, 0, 10)
        controller = self.controller(self.snapshot(Selection(source)), 4000)
        self.observe(controller, wanted)
        try:
            first = controller.compile("modify")
        except BudgetExceeded:
            self.fail("The retained byte window must fit before testing turn expiry.")
        self.assertIn(wanted, first.packet.included)
        self.assertIn(wanted, controller.compile("verify").packet.included)
        self.assertEqual(controller.compile("verify").requested, ())
        self.observe(controller, wanted)
        self.assertIn(wanted, controller.compile("modify").packet.included)

    def test_brief_recovers_the_same_exact_range_without_duplicating_parent(self):
        source = self.put("source", b"answer=42\n" + b"x" * 20_000)
        wanted = Ref(source.name, 1, 0, 10)
        sid = self.snapshot(Selection(source))
        try:
            packet = self.compiler.brief(self.scope, sid, self.a.session, budget=50_000, requested=(wanted,))
        except AccessDenied:
            self.fail("Brief must accept the same authorized contained read as the full compiler.")
        body = json.loads(packet.body)
        text = [row["text"] for row in body["required"] + body["optional"] if "text" in row]
        self.assertEqual(text, ["answer=42\n"])
        self.assertEqual(packet.included, (wanted,))

    def test_expired_window_stays_cold_even_when_full_source_would_fit(self):
        source = self.put("source", b"0123456789abcdefghij")
        controller = self.controller(self.snapshot(Selection(source)))
        self.observe(controller, Ref(source.name, 1, 2, 5))
        controller.compile("modify")
        controller.compile("verify")
        expired = controller.compile("verify")
        self.assertEqual(self.text(expired.packet, source.name), [])
        self.assertIn(source, expired.packet.omitted)

    def test_refreshing_one_root_retains_shared_dependency_after_other_root_expires(self):
        a, b, shared = self.put("a", b"aaaaaaa"), self.put("b", b"bbbbbbb"), self.put("shared", b"rules")
        controller = self.controller(self.snapshot(Selection(a), Selection(b), Selection(shared)),
                                     dependencies={a: (shared,), b: (shared,)})
        ar, br = Ref(a.name, 1, 1, 3), Ref(b.name, 1, 1, 3)
        self.observe(controller, ar)
        self.observe(controller, br)
        controller.compile("modify")
        self.observe(controller, br)
        controller.compile("verify")
        turn = controller.compile("verify")
        self.assertEqual(self.text(turn.packet, a.name), [])
        self.assertEqual(self.text(turn.packet, b.name), ["bb"])
        self.assertIn(shared, turn.packet.included)

    def test_disjoint_windows_never_pull_unread_gap_into_packet(self):
        source = self.put("source", b"left secret gap right")
        controller = self.controller(self.snapshot(Selection(source)))
        self.observe(controller, Ref(source.name, 1, 0, 4))
        self.observe(controller, Ref(source.name, 1, 16, 21))
        self.assertCountEqual(self.text(controller.compile("modify").packet, source.name), ["left", "right"])

    def test_unaligned_utf8_window_is_rejected_without_widening(self):
        source = self.put("source", "约束必须保持".encode())
        controller = self.controller(self.snapshot(Selection(source)))
        self.observe(controller, Ref(source.name, 1, 1, 3))
        with self.assertRaises(InvalidRequest):
            controller.compile("modify")

    def test_host_can_disable_expiry_for_long_lived_explicit_recovery(self):
        source = self.put("source", b"0123456789")
        controller = self.controller(self.snapshot(Selection(source)), recovery_idle_turns=None)
        self.observe(controller, Ref(source.name, 1, 1, 4))
        for _ in range(4):
            self.assertEqual(self.text(controller.compile("modify").packet, source.name), ["123"])
