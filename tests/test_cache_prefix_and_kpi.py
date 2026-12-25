"""Consumer-boundary TDD tests for P1: Cache-Stable Prefix Layout & Cache Read/Write KPIs."""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing

from contextrail import (
    CacheLayout,
    CacheLayoutPolicy,
    Compiler,
    ContextController,
    ContextTools,
    IndexPolicy,
    Lease,
    Ref,
    RequestBudget,
    Scope,
    Selection,
    SelectionGroup,
    Store,
    Target,
    UsageLedger,
)
from contextrail.accounting import HostAccounting, cache_ratio
from contextrail.bridge import BridgeEvidence
from contextrail.models import canonical
from contextrail.source_events import workspace_key


class CacheStablePrefixLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-p1-prefix-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "rail.sqlite3", clock=lambda: 1000.0)
        self.addCleanup(self.store.close)
        self.scope = Scope("tenant", "project", "main", "p1-prefix")
        self.target = Target("agent", "provider", "model")
        self.lease = self.store.create_task(
            self.scope,
            self.target,
            "Preserve stable prefix across turns",
            constraints=("Never reorder pinned required items",),
            acceptance=("Prefix bytes stay identical across turns",),
            allowed_providers=("provider",),
        )
        self.compiler = Compiler(self.store)

    def put(self, name: str, data: bytes, rev: int = 0) -> Ref:
        return self.store.put(self.scope, self.lease, name, data, expected_revision=rev)

    def test_v2_prefix_order_is_header_then_pinned_sorted_by_name_rev_then_L0_then_volatile_tail(self):
        # Put revisions > 1 and byte windows to prove sorting uses (name, revision, start, end),
        # not priority or JSON key order (where "end" precedes "name" and "10" precedes "2").
        self.put("b-doc", b"v1", 0)
        b_rev2 = self.put("b-doc", b"required B rev 2", 1)
        a_rev2 = None
        for i in range(1, 10):
            r = self.put("a-doc", f"a-v{i}".encode(), i - 1)
            if i == 2:
                a_rev2 = r
        a_rev10 = self.put("a-doc", b"required A rev 10", 9)
        z_window = Ref(self.put("z-doc", b"0123456789required Z", 0).name, 1, 10, 20)
        opt_alpha = self.put("opt-alpha", b"alpha optional retrieval hit for turn one")
        opt_beta = self.put("opt-beta", b"beta optional retrieval hit for turn two")

        # Deliberately pass selections with inverted priorities and unsorted order,
        # including rev 10 vs rev 2 of the same name to verify numeric revision ordering.
        sid = self.store.snapshot(
            self.scope,
            self.lease,
            (
                Selection(z_window, required=True, cache_stable=True, priority=999),
                Selection(b_rev2, required=True, cache_stable=True, priority=500),
                Selection(a_rev10, required=True, cache_stable=True, priority=1),
                Selection(a_rev2, required=True, current=False, cache_stable=True, priority=2),
                Selection(opt_alpha, priority=10),
                Selection(opt_beta, priority=5),
            ),
        )
        policy = CacheLayoutPolicy(CacheLayout("p1-prefix-key", output_reserve=100, tool_reserve=50), index=IndexPolicy(2))
        turn1 = policy.compile(self.compiler, self.scope, sid, self.target.session, budget=12000, query="alpha")
        turn2 = policy.compile(self.compiler, self.scope, sid, self.target.session, budget=12000, query="beta")
        turn3 = policy.compile(self.compiler, self.scope, sid, self.target.session, budget=12000, requested=(opt_beta,))

        body1 = json.loads(turn1.body)
        # Pinned cache-stable items must be deterministically sorted by (name, revision, start, end):
        # a-doc@2 before a-doc@10 (numeric revision order, NOT lexicographical "10" < "2"!).
        self.assertEqual(
            [(e["ref"]["name"], e["ref"]["revision"]) for e in body1["stable_evidence"]],
            [("a-doc", 2), ("a-doc", 10), ("b-doc", 2), ("z-doc", 1)],
        )
        # Top-level key ordering must place static header -> stable_evidence -> L0 task -> volatile tail.
        keys1 = list(body1.keys())
        self.assertLess(keys1.index("schema"), keys1.index("stable_evidence"))
        self.assertLess(keys1.index("scope"), keys1.index("stable_evidence"))
        self.assertLess(keys1.index("stable_evidence"), keys1.index("task"))
        self.assertLess(keys1.index("task"), keys1.index("evidence"))
        self.assertLess(keys1.index("evidence"), keys1.index("available"))
        # Volatile per-turn query_selection must be at the tail, NEVER inside L0 `task` in v2!
        self.assertNotIn("query_selection", body1["task"])
        self.assertIn("query_selection", body1)
        self.assertGreater(keys1.index("query_selection"), keys1.index("evidence"))

        # Exact byte-prefix invariance across all 3 turns (different queries / requested pages / optional items)!
        self.assertIsNotNone(turn1.prefix_digest)
        self.assertEqual(turn1.prefix_digest, turn2.prefix_digest)
        self.assertEqual(turn1.prefix_digest, turn3.prefix_digest)
        self.assertEqual(turn1.stable_digest, turn2.stable_digest)
        self.assertEqual(turn1.stable_digest, turn3.stable_digest)
        marker = '"evidence":['
        prefix1 = turn1.body[: turn1.body.index(marker) + len(marker)]
        prefix2 = turn2.body[: turn2.body.index(marker) + len(marker)]
        prefix3 = turn3.body[: turn3.body.index(marker) + len(marker)]
        self.assertEqual(prefix1.encode("utf-8"), prefix2.encode("utf-8"))
        self.assertEqual(prefix1.encode("utf-8"), prefix3.encode("utf-8"))
        self.assertEqual(hashlib.sha256(prefix1.encode("utf-8")).hexdigest(), turn1.prefix_digest)

    def test_required_non_cache_stable_and_grouped_items_stay_byte_stable_across_controller_turns(self):
        req_b = self.put("req-b", b"required B content")
        req_a = self.put("req-a", b"required A content")
        opt_1 = self.put("opt-1", b"optional alpha topic")
        opt_2 = self.put("opt-2", b"optional beta topic")

        # Reverse group order and inverted priority on required items.
        sid = self.store.snapshot(
            self.scope,
            self.lease,
            (
                Selection(req_b, required=True, priority=100),
                Selection(req_a, required=True, priority=1),
                Selection(opt_1, priority=10),
                Selection(opt_2, priority=5),
            ),
            groups=(
                SelectionGroup("g-req-b", (req_b,), required=True, priority=100),
                SelectionGroup("g-req-a", (req_a,), required=True, priority=1),
            ),
        )
        controller = ContextController(
            self.compiler,
            self.scope,
            sid,
            self.target.session,
            budget=RequestBudget(12000, output_reserve=100, tool_reserve=50),
            cache_key="ctrl-turn-key",
            index=IndexPolicy(2),
        )
        # Turn 1: query alpha
        ctx1 = controller.compile("explore", query="alpha")
        # Simulate read heat changing between turns
        meter = HostAccounting(self.store, self.scope, self.target.session)
        tools = ContextTools(self.store, self.scope, self.target.session)
        meter.call_tool(tools, "context.get", asdict(opt_2), observation_id="heat-opt2")
        # Turn 2: query beta + prefer_frequent_reads
        ctx2 = controller.compile("locate", query="beta", prefer_frequent_reads=True)
        # Turn 3: recover opt_1 via controller.request
        controller.request(opt_1)
        ctx3 = controller.compile("modify")

        # Required items must always come first in deterministic (name, revision) order: req-a then req-b.
        for ctx in (ctx1, ctx2, ctx3):
            ev = json.loads(ctx.packet.body)["evidence"]
            req_names = [e["ref"]["name"] for e in ev if e["required"]]
            self.assertEqual(req_names, ["req-a", "req-b"])
            self.assertEqual([e["ref"]["name"] for e in ev[:2]], ["req-a", "req-b"])

        # Prefix digest and exact raw UTF-8 prefix bytes through the pinned required items must be identical!
        self.assertIsNotNone(ctx1.packet.prefix_digest)
        self.assertEqual(ctx1.packet.prefix_digest, ctx2.packet.prefix_digest)
        self.assertEqual(ctx1.packet.prefix_digest, ctx3.packet.prefix_digest)
        # Verify the actual raw prefix bytes up through req-b are byte-for-byte identical across all turns.
        end_req_b = ctx1.packet.body.index('"required B content"')
        self.assertEqual(ctx1.packet.body[:end_req_b], ctx2.packet.body[:end_req_b])
        self.assertEqual(ctx1.packet.body[:end_req_b], ctx3.packet.body[:end_req_b])


class NativeHookPrefixStabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-p1-hook-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        (self.workspace / ".contextrail.toml").write_text('[project]\ntask="hook-prefix"\n', encoding="utf-8")
        self.home = self.root / "memory"
        self.home.mkdir()
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.quote = "Keep cache prefix byte-identical across hook turns and compaction."
        (self.bundle / "user.md").write_text(self.quote, encoding="utf-8")
        ledger = {
            "schema": 1,
            "task_id": "hook-prefix",
            "snapshot_id": "hook-prefix/rev-1",
            "requirements": [
                {
                    "id": "R002",
                    "revision": 1,
                    "status": "active",
                    "kind": "constraint",
                    "scope": "implementation",
                    "always_load": True,
                    "statement": "Second constraint must sort deterministically.",
                    "source": {"path": "user.md", "quote": self.quote, "locator": "user"},
                    "acceptance": "Deterministic order",
                    "progress": "pending",
                    "evidence": [],
                },
                {
                    "id": "R001",
                    "revision": 1,
                    "status": "active",
                    "kind": "goal",
                    "scope": "implementation",
                    "always_load": True,
                    "statement": self.quote,
                    "source": {"path": "user.md", "quote": self.quote, "locator": "user"},
                    "acceptance": "Exact prefix fingerprint",
                    "progress": "pending",
                    "evidence": [],
                },
            ],
        }
        (self.bundle / "requirements.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
        init = self.cli("project-init", "--session", "owner", "--objective", "hook prefix test")
        self.scope = Scope(**init["scope"])
        self.database = Path(init["store"])
        with Store(self.database) as store:
            self.exported = BridgeEvidence(store, self.scope, "owner").import_bundle(
                self.bundle, "implementation", Lease("owner", 0)
            )
            base = store.load_snapshot(self.scope, self.exported["snapshot"])
            opt_a = store.put(self.scope, Lease("owner", 0), "topic-alpha.md", b"# alpha\nAlpha details here.\n", expected_revision=0)
            opt_b = store.put(self.scope, Lease("owner", 0), "topic-beta.md", b"# beta\nBeta details here.\n", expected_revision=0)
            selections = [
                Selection(
                    Ref(**r["ref"]),
                    required=r["required"],
                    priority=r["priority"],
                    current=r["current"],
                    cache_stable=r.get("cache_stable", False),
                )
                for r in base["evidence"]
            ]
            self.exported["snapshot"] = store.snapshot(
                self.scope, Lease("owner", 0), (*selections, Selection(opt_a), Selection(opt_b))
            )
        with closing(sqlite3.connect(self.home / "state.sqlite")) as db:
            db.execute(
                "CREATE TABLE normalized_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,"
                "event_id TEXT UNIQUE,workspace TEXT,client TEXT,native_session TEXT,role TEXT,event_type TEXT,metadata TEXT)"
            )
            db.commit()
        self.query = self.root / "query.json"
        self.query.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "workspace": str(self.workspace),
                    "task": "hook-prefix",
                    "memory_home": str(self.home),
                    "native_sessions": [{"client": "codex", "session": "codex-s1"}, {"client": "codex", "session": "codex-s2"}],
                }
            ),
            encoding="utf-8",
        )
        layout = self.cli(
            "client-prepare",
            "--session",
            "owner",
            "--epoch",
            "0",
            "--snapshot",
            self.exported["snapshot"],
            "--output",
            self.root / "layout",
            "--query-binding",
            self.query,
            "--context-assistance",
        )
        self.registry = Path(layout["registry"])

    def cli(self, command, *args, input=None):
        res = subprocess.run(
            [sys.executable, "-m", "contextrail", command, "--workspace", str(self.workspace), *map(str, args)],
            input=json.dumps(input, ensure_ascii=False).encode("utf-8") if input is not None else None,
            capture_output=True,
            timeout=40,
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
        return json.loads(res.stdout)

    def hook(self, event, session_id="codex-s1", **fields):
        return self.cli(
            "host-hook",
            "--registry",
            self.registry,
            "--client",
            "codex",
            "--native-memory",
            input={"hook_event_name": event, "cwd": str(self.workspace), "session_id": session_id, **fields},
        )

    def capture_compact(self, session_id, source_event):
        with closing(sqlite3.connect(self.home / "state.sqlite")) as db:
            db.execute(
                "INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)",
                (
                    source_event,
                    workspace_key(self.workspace),
                    "codex",
                    session_id,
                    "lifecycle",
                    "context.compacted",
                    json.dumps({"id": source_event, "event_type": "context.compacted", "observed_at": 100}),
                ),
            )
            db.commit()

    def test_native_hook_prefix_is_byte_identical_across_turns_and_compaction_with_sha256_fingerprint(self):
        # Turn 1 (UserPromptSubmit on session 1 with query matching alpha)
        first = self.hook("UserPromptSubmit", session_id="codex-s1", prompt="alpha details", turn_id="turn-1")
        raw1 = first["hookSpecificOutput"]["additionalContext"]
        doc1 = json.loads(raw1)

        # Turn 2 (SessionStart after compaction on session 1 — different event, recovery UUID, no query)
        self.hook("PostCompact", session_id="codex-s1", trigger="auto")
        self.capture_compact("codex-s1", "compact-evt-1")
        resumed = self.hook("SessionStart", session_id="codex-s1", source="compact")
        raw2 = resumed["hookSpecificOutput"]["additionalContext"]
        doc2 = json.loads(raw2)

        # Turn 3 (Fresh session 2 with different turn_id and query matching beta)
        third = self.hook("UserPromptSubmit", session_id="codex-s2", prompt="beta details", turn_id="turn-99")
        raw3 = third["hookSpecificOutput"]["additionalContext"]
        doc3 = json.loads(raw3)

        # Static header & task must precede volatile memory/origin/recovery in the serialized wire JSON!
        for raw, doc in ((raw1, doc1), (raw2, doc2), (raw3, doc3)):
            top_keys = list(doc.keys())
            self.assertEqual(top_keys[0], "schema")
            self.assertLess(top_keys.index("schema"), top_keys.index("task"))
            self.assertLess(top_keys.index("task"), top_keys.index("memory"))
            self.assertLess(top_keys.index("task"), top_keys.index("origin"))
            # Deterministic prefix-stability fingerprint must be present and verify against raw UTF-8 prefix bytes.
            self.assertIn("cache_prefix", doc)
            cp = doc["cache_prefix"]
            self.assertIsInstance(cp["sha256"], str)
            self.assertEqual(len(cp["sha256"]), 64)
            self.assertGreater(cp["bytes"], 0)
            prefix_bytes = raw.encode("utf-8")[: cp["bytes"]]
            self.assertEqual(hashlib.sha256(prefix_bytes).hexdigest(), cp["sha256"])

        # Prefix sha256 AND exact raw prefix bytes must match across UserPromptSubmit, SessionStart/compact, and turn 3!
        cp1, cp2, cp3 = doc1["cache_prefix"], doc2["cache_prefix"], doc3["cache_prefix"]
        self.assertEqual(cp1["sha256"], cp2["sha256"])
        self.assertEqual(cp1["sha256"], cp3["sha256"])
        self.assertEqual(cp1["bytes"], cp2["bytes"])
        self.assertEqual(cp1["bytes"], cp3["bytes"])
        self.assertEqual(raw1.encode("utf-8")[: cp1["bytes"]], raw2.encode("utf-8")[: cp2["bytes"]])
        self.assertEqual(raw1.encode("utf-8")[: cp1["bytes"]], raw3.encode("utf-8")[: cp3["bytes"]])

        # Audit log should also record prefix_sha256 on native_context.prepared / returned events.
        with Store.open_readonly(self.database) as store:
            prepared = [e["metadata"] for e in store.events(self.scope) if e["kind"] == "native_context.prepared"]
            self.assertGreaterEqual(len(prepared), 3)
            self.assertEqual({m.get("prefix_sha256") for m in prepared}, {cp1["sha256"]})


class CacheRatioAccountingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-p1-kpi-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".contextrail.toml").write_text('[project]\ntask="kpi-stage"\n', encoding="utf-8")
        self.store = Store(self.root / "rail.sqlite3")
        self.addCleanup(self.store.close)
        self.scope = Scope("tenant", "project", "main", "kpi-stage")
        self.target = Target("host", "provider", "model")
        self.lease = self.store.create_task(self.scope, self.target, "Measure cache read KPI", allowed_providers=("provider",))
        ref = self.store.put(self.scope, self.lease, "rule", b"Keep cache metrics honest", expected_revision=0)
        sid = self.store.snapshot(self.scope, self.lease, (Selection(ref, required=True, cache_stable=True),))
        self.packet = Compiler(self.store).compile(self.scope, sid, "host", budget=12000, layout=CacheLayout("kpi-key"))
        self.meter = HostAccounting(self.store, self.scope, "host")
        self.tools = ContextTools(self.store, self.scope, "host")

    def test_cache_ratio_helper_never_coerces_none_to_zero_and_rejects_nonpositive_denominator(self):
        self.assertIsNone(cache_ratio(None, 100))
        self.assertIsNone(cache_ratio(50, None))
        self.assertIsNone(cache_ratio(None, None))
        self.assertIsNone(cache_ratio(0, 0))
        self.assertIsNone(cache_ratio(10, 0))
        self.assertIsNone(cache_ratio(10, -5))
        self.assertEqual(cache_ratio(0, 100), 0.0)
        self.assertAlmostEqual(cache_ratio(75, 100), 0.75)

    def test_metrics_and_task_cost_report_cache_ratios_broken_down_by_transport(self):
        # Record native_hook requests (simulating low cache read ratio regression)
        r_hook1 = self.meter.record_request(
            self.packet,
            observation_id="hook-1",
            transport="native_hook",
            usage_format="openai_responses",
            usage={
                "input_tokens": 1000,
                "output_tokens": 50,
                "input_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 400},
            },
            request_cost=0.01,
        )
        r_hook2 = self.meter.record_request(
            self.packet,
            observation_id="hook-2",
            transport="native_hook",
            usage_format="openai_responses",
            usage={
                "input_tokens": 1000,
                "output_tokens": 50,
                "input_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 200},
            },
            request_cost=0.01,
        )
        # Record sdk requests (high cache read ratio)
        self.meter.record_request(
            self.packet,
            observation_id="sdk-1",
            transport="sdk",
            usage_format="openai_responses",
            usage={
                "input_tokens": 2000,
                "output_tokens": 100,
                "input_tokens_details": {"cached_tokens": 1600, "cache_write_tokens": 100},
            },
            request_cost=0.005,
        )
        # Record mcp request with MISSING cached_tokens & cache_write_tokens (must remain None, NEVER 0!)
        r_mcp = self.meter.record_request(
            self.packet,
            observation_id="mcp-missing-cache",
            transport="mcp",
            usage_format="openai_responses",
            usage={"input_tokens": 500, "output_tokens": 25},
        )
        # Record request with missing usage altogether
        r_unknown = self.meter.record_request(self.packet, observation_id="unknown-usage", transport="cli")

        # Per-request ratios
        self.assertAlmostEqual(r_hook1["cache_read_ratio"], 0.1)
        self.assertAlmostEqual(r_hook1["cache_write_ratio"], 0.4)
        self.assertEqual(r_hook1["transport"], "native_hook")
        self.assertAlmostEqual(r_hook2["cache_write_ratio"], 0.2)
        self.assertIsNone(r_mcp["cache_read_ratio"])
        self.assertIsNone(r_mcp["cache_write_ratio"])
        self.assertIsNone(r_unknown["cache_read_ratio"])
        self.assertIsNone(r_unknown["cache_write_ratio"])

        # Check observations view
        obs = self.tools.call("context.metrics", {"budget": 32768})
        by_t = obs["requests"]["by_transport"]
        self.assertAlmostEqual(by_t["native_hook"]["cache_read_ratio"], 200 / 2000)
        self.assertAlmostEqual(by_t["native_hook"]["cache_write_ratio"], 600 / 2000)
        self.assertEqual(by_t["native_hook"]["attempts"], 2)
        self.assertAlmostEqual(by_t["sdk"]["cache_read_ratio"], 1600 / 2000)
        self.assertAlmostEqual(by_t["sdk"]["cache_write_ratio"], 100 / 2000)
        # mcp had missing cache fields -> strictly None!
        self.assertIsNone(by_t["mcp"]["cache_read_ratio"])
        self.assertIsNone(by_t["mcp"]["cache_write_ratio"])
        # cli had missing usage -> strictly None!
        self.assertIsNone(by_t["cli"]["cache_read_ratio"])
        self.assertIsNone(by_t["cli"]["cache_write_ratio"])

        # Across ALL tokens requests, because mcp is missing cached_tokens, complete ratio for 'tokens' is None!
        token_unit = next(row for row in obs["requests"]["totals_by_unit"] if row["unit"] == "tokens")
        self.assertIsNone(token_unit["cache_read_ratio"])
        self.assertIsNone(token_unit["cache_write_ratio"])

        # Check task_cost view
        cost_view = self.tools.call("context.metrics", {"view": "task_cost", "budget": 32768})
        tc_by_t = cost_view["requests"]["by_transport"]
        self.assertAlmostEqual(tc_by_t["native_hook"]["cache_read_ratio"], 0.1)
        self.assertAlmostEqual(tc_by_t["native_hook"]["cache_write_ratio"], 0.3)
        self.assertAlmostEqual(tc_by_t["sdk"]["cache_read_ratio"], 0.8)
        self.assertAlmostEqual(tc_by_t["sdk"]["cache_write_ratio"], 0.05)
        self.assertIsNone(tc_by_t["mcp"]["cache_read_ratio"])
        self.assertIsNone(tc_by_t["cli"]["cache_read_ratio"])
        self.assertIsNone(cost_view["requests"]["by_unit"]["tokens"]["cache_read_ratio"])

    def test_partial_missing_cached_tokens_within_same_transport_keeps_ratio_none(self):
        # One request reports cached_tokens, another in same transport omits it -> ratio MUST be None (never treat missing as 0).
        self.meter.record_request(
            self.packet,
            observation_id="part-1",
            transport="native_hook",
            usage_format="openai_responses",
            usage={"input_tokens": 100, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 80}},
        )
        self.meter.record_request(
            self.packet,
            observation_id="part-2",
            transport="native_hook",
            usage_format="openai_responses",
            usage={"input_tokens": 100, "output_tokens": 10},
        )
        obs = self.tools.call("context.metrics", {"budget": 32768})
        hook_stats = obs["requests"]["by_transport"]["native_hook"]
        self.assertIsNone(hook_stats["cache_read_ratio"])
        self.assertIsNone(hook_stats["cache_write_ratio"])
        self.assertEqual(hook_stats["input_units"], 200)

    def test_usage_ledger_totals_expose_cache_ratios_and_preserve_none(self):
        ledger = UsageLedger(self.store)
        ledger.record_request(
            self.scope,
            self.packet,
            unit="tokens",
            input_units=400,
            cached_input_units=300,
            cache_write_units=40,
            output_units=50,
            request_id="req-1",
        )
        totals = ledger.totals(self.scope)
        self.assertAlmostEqual(totals["cache_read_ratio"], 0.75)
        self.assertAlmostEqual(totals["cache_write_ratio"], 0.1)
        self.assertAlmostEqual(totals["by_unit"]["tokens"]["cache_read_ratio"], 0.75)

        # Adding a request with missing cached_input_units makes ratio None (never coerced to 0)
        ledger.record_request(
            self.scope,
            self.packet,
            unit="tokens",
            input_units=400,
            cached_input_units=None,
            cache_write_units=None,
            output_units=50,
            request_id="req-2",
        )
        totals2 = ledger.totals(self.scope)
        self.assertIsNone(totals2["cache_read_ratio"])
        self.assertIsNone(totals2["cache_write_ratio"])

    def test_native_usage_exposes_cache_ratios_without_coercing_missing_to_zero(self):
        home = self.root / "native-home"
        home.mkdir()
        with closing(sqlite3.connect(home / "state.sqlite")) as db:
            db.execute(
                "CREATE TABLE normalized_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,"
                "event_id TEXT UNIQUE,workspace TEXT,client TEXT,native_session TEXT,role TEXT,event_type TEXT,metadata TEXT)"
            )
            db.execute("CREATE TABLE source_events(id TEXT PRIMARY KEY, content TEXT)")
            ws = workspace_key(self.root)
            # Session 1: input_tokens=1000, cached_input_tokens=250, cache_write_tokens omitted -> read=0.25, write=None
            db.execute(
                "INSERT INTO source_events VALUES(?,?)",
                (
                    "u1",
                    json.dumps(
                        {
                            "final": {
                                "model": "gpt-5",
                                "counts": {"input_tokens": 1000},
                                "cumulative": {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 40},
                            }
                        }
                    ),
                ),
            )
            db.execute(
                "INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)",
                (
                    "u1",
                    ws,
                    "codex",
                    "native-s1",
                    "lifecycle",
                    "usage.reported",
                    json.dumps({"id": "u1", "client": "codex", "native_session": "native-s1", "occurred_at": 100}),
                ),
            )
            # Session 2: cumulative has no cached_input_tokens -> both ratios must be None
            db.execute(
                "INSERT INTO source_events VALUES(?,?)",
                (
                    "u2",
                    json.dumps(
                        {
                            "final": {
                                "model": "claude-opus",
                                "counts": {"input_tokens": 500},
                                "cumulative": {"input_tokens": 500, "output_tokens": 20},
                            }
                        }
                    ),
                ),
            )
            db.execute(
                "INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)",
                (
                    "u2",
                    ws,
                    "claude",
                    "native-s2",
                    "lifecycle",
                    "usage.reported",
                    json.dumps({"id": "u2", "client": "claude", "native_session": "native-s2", "occurred_at": 101}),
                ),
            )
            db.commit()
        self.tools.query_binding = {
            "schema": 1,
            "task": self.scope.task,
            "workspace": str(self.root),
            "memory_home": str(home),
            "native_sessions": [
                {"client": "codex", "session": "native-s1"},
                {"client": "claude", "session": "native-s2"},
            ],
        }
        nu = self.tools.call("context.metrics", {"budget": 32768})["native_usage"]
        by_s = {s["native_session"]: s for s in nu["sessions"]}
        self.assertAlmostEqual(by_s["native-s1"]["cache_read_ratio"], 0.25)
        self.assertIsNone(by_s["native-s1"]["cache_write_ratio"])
        self.assertIsNone(by_s["native-s2"]["cache_read_ratio"])
        self.assertIsNone(by_s["native-s2"]["cache_write_ratio"])

    def test_cli_record_request_persists_transport_and_cache_ratios(self):
        # Create a workspace with .contextrail.toml and store in default location for CLI invocation.
        ws = self.root / "cli-ws"
        ws.mkdir()
        (ws / ".contextrail.toml").write_text('[project]\ntask="cli-kpi"\n', encoding="utf-8")
        init = subprocess.run(
            [sys.executable, "-m", "contextrail", "project-init", "--workspace", str(ws), "--session", "host", "--objective", "cli kpi"],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(init.returncode, 0, init.stderr.decode("utf-8", "replace"))
        init_data = json.loads(init.stdout)
        scope = Scope(**init_data["scope"])
        with Store(init_data["store"]) as store:
            ref = store.put(scope, Lease("host", 0), "rule", b"cli rule", expected_revision=0)
            sid = store.snapshot(scope, Lease("host", 0), (Selection(ref, required=True, cache_stable=True),))
            pkt = Compiler(store).compile(scope, sid, "host", budget=12000, layout=CacheLayout("cli-key"))
        pkt_path = self.root / "pkt.json"
        pkt_path.write_text(json.dumps(asdict(pkt), ensure_ascii=False), encoding="utf-8")
        rec_path = self.root / "rec.json"
        rec_path.write_text(
            json.dumps(
                {
                    "observation_id": "cli-native-1",
                    "transport": "native_hook",
                    "usage_format": "openai_responses",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 100},
                    },
                }
            ),
            encoding="utf-8",
        )
        rec = subprocess.run(
            [
                sys.executable,
                "-m",
                "contextrail",
                "record-request",
                "--workspace",
                str(ws),
                "--session",
                "host",
                "--packet",
                str(pkt_path),
                "--input",
                str(rec_path),
            ],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(rec.returncode, 0, rec.stderr.decode("utf-8", "replace"))
        rec_out = json.loads(rec.stdout)
        self.assertEqual(rec_out["transport"], "native_hook")
        self.assertAlmostEqual(rec_out["cache_read_ratio"], 0.6)
        self.assertAlmostEqual(rec_out["cache_write_ratio"], 0.1)
        rep = subprocess.run(
            [sys.executable, "-m", "contextrail", "metrics", "--workspace", str(ws), "--session", "host"],
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(rep.returncode, 0, rep.stderr.decode("utf-8", "replace"))
        rep_out = json.loads(rep.stdout)
        self.assertAlmostEqual(rep_out["requests"]["by_transport"]["native_hook"]["cache_read_ratio"], 0.6)
        self.assertAlmostEqual(rep_out["requests"]["by_transport"]["native_hook"]["cache_write_ratio"], 0.1)


if __name__ == "__main__":
    unittest.main()
