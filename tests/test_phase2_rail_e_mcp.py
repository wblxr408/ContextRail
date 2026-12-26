"""Wave 2 retrieval contracts, including the actual stdio and durable read boundaries."""

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter
import unittest

from contextrail import Ref, Store, Target
from contextrail.accounting import HostAccounting
from contextrail.errors import AccessDenied, InvalidRequest
from contextrail.focused_read import focused_read
from contextrail.host import ContextTools
from contextrail.models import canonical
from contextrail.project import load_project
from contextrail.repo_map import build_repo_map, build_repo_map_from_documents
from contextrail.taint import default_artifact_taint, quarantined_taint, user_direct_taint


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rail-w2-mcp-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "rail.sqlite3"
        self.scope = load_project(self.root, overrides={"project_id": "wave2", "task": "reads"}).scope
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.lease = self.store.create_task(
            self.scope, Target("owner", "host", "local"), "Retrieve evidence", allowed_providers=("host",)
        )
        self.tools = ContextTools(self.store, self.scope, "owner")
        self.safe = self.put("safe.py", "def approved():\n    value = 1\n    return '共享 tokenview'\n",
                             user_direct_taint(confidentiality=frozenset({"team"}), lineage=("user",)))
        self.bad = self.put("bad.py", "def hiddenpayload():\n    return 'tokenview hiddenpayload'\n",
                            quarantined_taint(confidentiality=frozenset({"private"}), lineage=("flag",)))

    def put(self, name, text, label=None, revision=0):
        return self.store.put(self.scope, self.lease, name, text.encode(), media_type="text/x-python",
                              expected_revision=revision, taint=label)

    async def stdio(self, calls):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = ["-m", "contextrail", "mcp", "--workspace", str(self.root), "--store", str(self.path),
                "--project-id", self.scope.project, "--task", self.scope.task, "--session", "owner"]
        params = StdioServerParameters(command=sys.executable, args=args,
                                       env={"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"})
        results = []
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                for tool, arguments in calls:
                    reply = await session.call_tool("context." + tool, arguments)
                    results.append((reply.isError, json.loads(reply.content[0].text)))
        return results

    def test_stdio_quarantine_covers_reads_ranges_map_index_and_rejects_override(self):
        bad = asdict(self.bad)
        calls = [
            ("get", bad), ("get", dict(bad, end=8)), ("get", dict(bad, focus="hiddenpayload")),
            ("repo_map", {"seed_refs": [bad]}), ("search_indexed", {"query": "tokenview"}),
            ("get", dict(bad, forensic_include_quarantined=True)),
            ("repo_map", {"forensic_include_quarantined": True}),
            ("search_indexed", {"query": "tokenview", "forensic_include_quarantined": True}),
        ]
        results = asyncio.run(self.stdio(calls))
        for i, (error, result) in enumerate(results):
            with self.subTest(call=calls[i]):
                if i in (3, 4):
                    self.assertFalse(error, result)
                    self.assertNotIn("bad.py", canonical(result))
                    self.assertEqual(result.get("excluded_quarantined_count"), 1)
                    if i == 3:
                        self.assertEqual(result["integrity_taint"], "user_direct")
                        self.assertEqual(result["confidentiality"], ["team"])
                        self.assertEqual(result["lineage"], ["user"])
                    else:
                        self.assertEqual([h["ref"]["name"] for h in result["hits"]], ["safe.py"])
                else:
                    self.assertTrue(error)
                    self.assertEqual(result["error"]["code"], "access_denied" if i < 3 else "invalid_request")
                self.assertNotIn("hiddenpayload", canonical(result))
        self.assertEqual(self.store.completed_reads(self.scope), [])

    def test_stdio_read_receipts_and_actual_byte_counts(self):
        ref = asdict(self.safe)
        calls = [
            ("get", ref), ("get", dict(ref, start=2, end=9)),
            ("get", dict(ref, focus="共享", context_lines=0)),
            ("get", dict(ref, focus="absentterm")), ("get", dict(ref, focus="共享", focus_bytes=1)),
        ]
        results = asyncio.run(self.stdio(calls))
        for error, result in results:
            self.assertFalse(error, result)
        full, ranged, focus, _, _ = [result for _, result in results]
        self.assertEqual([e["text"] for e in focus["excerpts"]], ["def approved():\n", "    return '共享 tokenview'\n"])
        observations = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT metadata FROM events WHERE scope=? AND kind='telemetry.tool' ORDER BY sequence",
            (self.scope.key,),
        )]
        with self.subTest("application bytes and delivered evidence bytes"):
            self.assertEqual([o["readback_bytes"] for o in observations], [
                len(full["content"].encode()), 7, sum(len(e["text"].encode()) for e in focus["excerpts"]), 0, 0,
            ])
            self.assertEqual([o["returned_bytes"] for o in observations],
                             [len(canonical(result).encode()) for _, result in results])
        with self.subTest("only delivered reads"):
            reads = self.store.completed_reads(self.scope)
            self.assertEqual(len(reads), 3)
            self.assertCountEqual([r["ref"] for r in reads], [ref, ranged["ref"], ref])
            self.assertTrue(all(r["tool"] == "context.get" and r["current"] for r in reads))
            self.assertEqual(sum(r["args"].get("focus") == "共享" for r in reads), 1)
        for result in (full, ranged, focus):
            with self.subTest(fields=result.keys()):
                self.assertEqual(result.get("integrity_taint"), "user_direct")
                self.assertEqual(result.get("confidentiality"), ["team"])
                self.assertEqual(result.get("lineage"), ["user"])
                self.assertEqual(result["trust"], "untrusted_evidence")

    def test_host_forensics_is_explicit_and_labels_are_never_downgraded(self):
        for args in ({}, {"focus": "hiddenpayload"}):
            with self.subTest(args=args), self.assertRaises(AccessDenied):
                self.tools.get(self.bad, **args)
        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", dict(asdict(self.bad), forensic_include_quarantined=True))
        raw = self.tools.get(self.bad, forensic_include_quarantined=True)
        self.assertIn("hiddenpayload", raw["content"])
        mapping = build_repo_map(self.store, self.scope, forensic_include_quarantined=True).to_dict()
        self.assertIn("hiddenpayload", mapping["text"])
        entry = next(e for e in mapping["entries"] if e["file_path"] == "bad.py")
        for item in (raw, mapping, entry):
            self.assertEqual(item["integrity_taint"], "quarantined_injection")
            self.assertEqual(item["content_rule"], "quarantined_do_not_autoload")
        self.assertEqual(mapping["confidentiality"], ["private", "team"])

    def test_index_filter_precedes_pagination_and_hides_suggestions(self):
        self.put("z.py", "def second():\n    return 'tokenview'\n")
        for offset in (0, 1):
            page = self.tools.call("context.search_indexed", {
                "query": "tokenview", "offset": offset, "limit": 1, "budget": 2048,
            })
            self.assertEqual(page["total"], 2)
            self.assertEqual(page["returned"], 1)
            self.assertNotIn("bad.py", canonical(page))
            self.assertLessEqual(len(canonical(page).encode()), 2048)
            self.assertEqual(page["next_offset"], 1 if offset == 0 else None)
        for term in ("hiddenpayload", "hiddenpayloa", "denpaylo"):
            result = self.tools.call("context.search_indexed", {"query": term})
            self.assertEqual(result["status"], "no_match")
            self.assertEqual((result["suggestions"], result["hits"], result["total"]), ([], [], 0))
            self.assertEqual(result["excluded_quarantined_count"], 1)

    def test_shared_bytes_and_file_limit_never_share_access_or_provenance(self):
        source = self.store.get(self.scope, self.safe).content.decode()
        self.put("zz.py", source, quarantined_taint(lineage=("sealed",)))
        mapping = self.tools.call("context.repo_map", {"max_files": 1})
        self.assertEqual(mapping["excluded_quarantined_count"], 2)
        self.assertEqual(list(mapping["ranks"]), ["safe.py"])
        self.assertEqual(mapping["lineage"], ["user"])
        self.assertEqual(mapping["entries"][0]["lineage"], ["user"])
        search = self.tools.call("context.search_indexed", {"query": "approved"})
        self.assertEqual([h["ref"]["name"] for h in search["hits"]], ["safe.py"])
        self.assertEqual(search["excluded_quarantined_count"], 1)

    def test_effective_provenance_tracks_grant_expiry_and_quarantine_on_warm_map(self):
        now = self.store.clock()
        self.store.clock = lambda: now
        grant = self.store.declassify(
            self.scope, self.lease, self.bad, actor="human", reason="reviewed",
            to_taint=default_artifact_taint(confidentiality=frozenset({"review"}), lineage=("reviewed",)),
            expires_at=now + 5,
        )
        mapping = self.tools.call("context.repo_map", {})
        self.assertEqual(mapping.get("confidentiality"), ["private", "review", "team"])
        self.assertEqual(mapping["integrity_taint"], "external_untrusted")
        self.assertCountEqual(mapping["lineage"], ["user", "flag", "reviewed"])
        entry = next(e for e in mapping["entries"] if e["file_path"] == "bad.py")
        for result in (self.tools.get(self.bad), self.tools.get(self.bad, focus="hiddenpayload"), entry):
            self.assertEqual(result["confidentiality"], ["private", "review"])
            self.assertEqual(result["lineage"], ["flag", "reviewed"])
            self.assertEqual(result["declassified_by"], "human:" + grant.id)
        now += 6
        self.assertNotIn("bad.py", canonical(self.tools.call("context.repo_map", {})))
        self.store.quarantine(self.scope, self.lease, self.safe, reason="changed")
        empty = self.tools.call("context.repo_map", {})
        self.assertEqual((empty["entries"], empty["ranks"], empty["excluded_quarantined_count"]), ([], {}, 2))
        with self.assertRaises(AccessDenied):
            self.tools.get(self.safe)

    def test_meter_replay_binary_and_batch_delivery(self):
        binary = self.store.put(self.scope, self.lease, "data", b"\xff\x00\x01", expected_revision=0)
        meter = HostAccounting(self.store, self.scope, "owner")
        for _ in range(2):
            meter.call_tool(self.tools, "context.get", asdict(binary), observation_id="read-once")
        self.assertEqual(len(self.store.completed_reads(self.scope)), 1)
        batch = meter.call_tool(self.tools, "context.batch", {"calls": [
            {"tool": "context.get", "id": "good", "arguments": asdict(self.safe)},
            {"tool": "context.get", "id": "bad", "arguments": asdict(self.bad)},
        ]})
        self.assertEqual((batch["succeeded"], batch["failed"]), (1, 1))
        self.assertCountEqual([r["ref"] for r in self.store.completed_reads(self.scope)],
                              [asdict(binary), asdict(self.safe)])
        entries = self.tools.call("context.metrics", {})["tools"]["entries"]
        self.assertEqual(next(r for r in entries if r["tool"] == "context.get")["readback_bytes"], 3)


class FocusBudgetTests(unittest.TestCase):
    def test_indented_range_keeps_multiline_method_and_all_decorators(self):
        header = ("    @(\n        audit('data')\n    )\n    @staticmethod\n"
                  "    def lookup(\n        label: str,\n    ) -> str:\n")
        source = (header + "        value = label.strip()\n        return needlecode(value)\n").encode()
        ref = Ref("logic.py", 2, 101, 101 + len(source))
        result = focused_read(source, ref, "needlecode", max_bytes=512, context_lines=0, base_line=9)
        self.assertEqual(result["excerpts"][0]["text"], header)
        self.assertEqual(result["excerpts"][0]["byte_start"], 101)
        self.assertEqual(result["excerpts"][0]["line_start"], 9)
        self.assertFalse(result["partial_signature"])

    def test_headers_before_body_even_across_expensive_gaps(self):
        ref = Ref("logic.py", 1)
        outer = "@register('外')\nclass Processor(\n    Base,\n):\n"
        inner = "    @wrap(\n        1,\n    )\n    async def run(\n        self,\n        req: str,\n    ) -> str:\n"
        source = (outer + inner + "        # " + "a" * 510 + "\n        return 'needletag'\n").encode()
        result = focused_read(source, ref, "needletag", max_bytes=512)
        text = "".join(e["text"] for e in result["excerpts"])
        self.assertIn(outer + inner, text)
        self.assertIn("needletag", text)
        self.assertFalse(result["partial_signature"])
        self.assertEqual(result["status"], "matched")
        self.assertLessEqual(len(text.encode()), 512)
        for excerpt in result["excerpts"]:
            self.assertEqual(source[excerpt["byte_start"]:excerpt["byte_end"]], excerpt["text"].encode())
        tiny = focused_read(source, ref, "needletag", max_bytes=32)
        self.assertTrue(tiny["partial_signature"])
        self.assertTrue(tiny["budget_omitted"])
        self.assertEqual(tiny["status"], "matched")

    def test_oversized_match_and_no_match_have_different_outcomes(self):
        for source, status in ((b"needle " + b"x" * 400, "omitted_by_budget"), (b"empty", "no_match"),
                               (b"", "no_match")):
            with self.subTest(status=status):
                result = focused_read(source, Ref("data", 1), "needle", max_bytes=256)
                self.assertFalse(result["matched"])
                self.assertTrue(result["abstained"])
                self.assertEqual(result.get("status"), status)
                self.assertEqual(result["budget_omitted"], status == "omitted_by_budget")
                self.assertEqual(result["returned_bytes"], 0)
                self.assertEqual(result["excerpts"], [])
                self.assertEqual(result["omitted_excerpts"], int(status == "omitted_by_budget"))


class RepoMapTests(unittest.TestCase):
    def test_qualified_relative_and_aliased_imports_resolve_duplicate_symbols(self):
        for statement, call in (
            ("from .core import work as action", "action()"),
            ("import pkg.core as service", "service.work()"),
            ("from ..pkg import core as service", "service.work()"),
            ("import pkg.core", "pkg.core.work()"),
        ):
            with self.subTest(statement=statement):
                src = "src/pkg/controller.py"
                docs = [(Ref(path, 1), text.encode(), path, "text/x-python") for path, text in [
                    (src, f"{statement}\ndef invoke():\n    return {call}\n"),
                    ("src/pkg/core.py", "def work(): return 1\n"),
                    ("src/other/core.py", "def work(): return 1\n"),
                    ("src/pkg/cli.py", "def main(): return 2\n"),
                    ("src/pkg/random.py", "def util(): return 2\n"),
                ]]
                result = build_repo_map_from_documents(docs, seed_refs=(src,))
                self.assertGreater(result.ranks["src/pkg/core.py"], result.ranks["src/other/core.py"])
                self.assertEqual(result.personalization_seeds, (src,))
                plain = build_repo_map_from_documents(docs)
                self.assertGreater(plain.ranks["src/pkg/cli.py"], plain.ranks["src/pkg/random.py"])
                for entry in result.entries:
                    for symbol in entry.symbols:
                        self.assertEqual(symbol.ref.name, entry.ref.name)

    def test_warm_ast_records_rebind_revision_path_and_offsets(self):
        raw = b"def move():\n    return 1\n"
        first = build_repo_map_from_documents([(Ref("x.py", 1), raw, "x.py", "text/x-python")])
        new = build_repo_map_from_documents([(Ref("y", 4, 25), raw, "a/y.py", "text/x-python")])
        sym = new.entries[0].symbols[0]
        self.assertEqual(sym.ref, Ref("y", 4, 25, 25 + len(raw)))
        self.assertEqual((sym.file_name, sym.revision), ("a/y.py", 4))
        self.assertNotEqual(sym.chunk_id, first.entries[0].symbols[0].chunk_id)
        changed = build_repo_map_from_documents([(Ref("y", 5), b"def fix(): pass\n", "a/y.py", "text/x-python")])
        self.assertEqual(changed.entries[0].symbols[0].symbol, "fix")

    def test_warm_289_file_map_speed_and_output(self):
        docs = []
        for i in range(289):
            path = f"pkg/service{i}.py"
            source = f"from .service{(i + 1) % 289} import compute as helper\n"
            source += "def compute(value: int) -> int:\n    return helper(value + 1)\n"
            source += "".join(f"def op{i}_{j}(a: int, b: int = 2) -> int:\n    return a * b + {j}\n"
                              for j in range(20))
            docs.append((Ref(path, 1), source.encode(), path, "text/x-python"))
        timings = []
        maps = []
        for _ in range(4):
            start = perf_counter()
            maps.append(build_repo_map_from_documents(docs, seed_refs=("pkg/service0.py",)))
            timings.append((perf_counter() - start) * 1000)
        cold, warm = timings[0], median(timings[1:])
        print(f"289 Python files: cold {cold:.1f} ms, warm median {warm:.1f} ms, {cold/warm:.2f}x")
        self.assertEqual(maps[0].total_files, 289)
        self.assertIn("pkg/service0.py", maps[0].text)
        self.assertTrue(all(m == maps[0] for m in maps[1:]))
        self.assertLess(warm, cold / 2)
