"""Exact packet budgets across bounded indices, custom counters and atomic dependencies."""
from pathlib import Path
import tempfile
import unittest

from contextrail import Compiler, Scope, Store, Target, Selection
from contextrail.models import IndexPolicy, CacheLayout, SelectionGroup, canonical
from contextrail.errors import BudgetExceeded
from contextrail.host import ContextTools


class PacketBudgetContract(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "rail.sqlite")
        self.addCleanup(self.store.close)
        self.scope = Scope("t", "p", "b", "packet")
        lease = self.store.create_task(self.scope, Target("s","p","m"), "Keep the complete rule",
                                       constraints=("Preserve the signed rule",), allowed_providers=("p",))
        refs = []
        for i in range(124):
            body = ('源"\\🙂\n' * (72 + i % 11)).encode()
            refs.append(self.store.put(self.scope, lease, f"evidence-{i:03}", body, expected_revision=0))
        entries = tuple(Selection(ref, required=(i == 0), cache_stable=(i == 0),
                                  priority=130-i) for i, ref in enumerate(refs))
        groups = tuple(SelectionGroup(f"pair-{i}", tuple(refs[i:i+2]), priority=130-i)
                       for i in range(2,124,2))
        self.grouped = self.store.snapshot(self.scope, lease, entries, groups=groups)
        self.ungrouped = self.store.snapshot(self.scope, lease, entries)

    def compile(self, compiler, snapshot, budget, **kwargs):
        return compiler.compile(self.scope, snapshot, "s", budget=budget, **kwargs)

    def test_exact_fit_and_cold_navigation_with_multibyte_groups(self):
        reference = Compiler(self.store, measure=lambda body:len(body.encode("utf-8")))
        optimized = Compiler(self.store)
        for sid in (self.grouped, self.ungrouped):
            for options in ({}, {"index":IndexPolicy(10)}, {"layout":CacheLayout("prefix")},
                            {"layout":CacheLayout("prefix"),"index":IndexPolicy(1)}):
                reference_packet = self.compile(reference, sid, 50000, **options)
                for budget in (reference_packet.units, reference_packet.units - 1):
                    expected = self.compile(reference, sid, budget, **options)
                    actual = self.compile(optimized, sid, budget, **options)
                    self.assertEqual((actual.body, actual.included, actual.omitted),
                                     (expected.body, expected.included, expected.omitted))
                    self.assertLessEqual(len(actual.body.encode()), budget)
        with self.assertRaises(BudgetExceeded):
            self.compile(optimized, self.grouped, 50)

    def test_daily_schema_budget_and_exact_reader(self):
        full = ContextTools.definitions()
        daily = ContextTools.definitions(profile="daily")
        self.assertLess(len(canonical(daily).encode()), len(canonical(full).encode()) // 2)
        offered = {tool["name"] for tool in daily}
        self.assertTrue({"context.query","context.get","context.list","context.material_get"} <= offered)
        tools = ContextTools(self.store, self.scope, "s")
        packet = self.compile(Compiler(self.store),self.ungrouped,2600,index=IndexPolicy(1))
        from dataclasses import asdict
        ref = packet.omitted[0]
        self.assertEqual(tools.call("context.get", asdict(ref))["content"].encode(),
                         self.store.get(self.scope, ref).content)

    def test_stdio_daily_and_full_offer_original_evidence_at_same_revision(self):
        import asyncio
        from dataclasses import asdict
        import json
        import sys
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from contextrail.project import load_project

        with tempfile.TemporaryDirectory() as root:
            config = load_project(Path(root))
            config.store.parent.mkdir(exist_ok=True)
            with Store(config.store) as store:
                lease = store.create_task(config.scope,Target("s","p","m"),"Read the exact rule",allowed_providers=("p",))
                ref = store.put(config.scope,lease,"rule","限制".encode(),expected_revision=0)

            async def read(profile):
                args = ["-m","contextrail","mcp","--workspace",root,"--session","s","--tool-profile",profile]
                async with stdio_client(StdioServerParameters(command=sys.executable,args=args)) as (reader,writer):
                    async with ClientSession(reader,writer) as session:
                        await session.initialize()
                        catalog = await session.list_tools()
                        evidence = await session.call_tool("context.get",asdict(ref))
                        self.assertEqual(json.loads(evidence.content[0].text)["content"], "限制")
                        return {item.name for item in catalog.tools}
            daily = asyncio.run(read("daily"))
            full = asyncio.run(read("full"))
            self.assertTrue(daily < full)
            self.assertTrue({"context.packet","context.capabilities","context.query","context.get"} <= daily)
