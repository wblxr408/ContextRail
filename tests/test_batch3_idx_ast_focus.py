"""Batch 3 Workstream 1 tests: P6 (SQLite WAL + FTS5 Dual Index), E7 (Contextual BM25),
P8 (cAST Structural Chunking + Stable Chunk IDs + PageRank Repo-Map L0),
and P3 (Extractive Focused Read-Back context.get(..., focus=...)).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

from contextrail import ContextTools, Lease, Ref, Scope, Selection, Store, Target
from contextrail.chunking import EvidenceChunk, StructuralChunker, stable_chunk_id
from contextrail.errors import InvalidRequest
from contextrail.models import canonical, digest
from contextrail.project import load_project


class Batch3P6E7IndexingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-b3-idx-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "store.sqlite3"
        self.scope = load_project(
            self.root, overrides={"project_id": "b3-idx", "task": "oauth-retry-migration"}
        ).scope
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)
        self.lease = self.store.create_task(
            self.scope,
            Target("owner", "host", "local"),
            "Migrate OAuth2 token refresh and billing retry R001",
            constraints=("Preserve R001 idempotency",),
            acceptance=("Verify R001 backoff behavior",),
            allowed_providers=("host",),
        )
        self.tools = ContextTools(self.store, self.scope, "owner")

    def put(self, name: str, text: str | bytes, *, revision: int = 0, media_type: str = "text/plain"):
        raw = text.encode("utf-8") if isinstance(text, str) else text
        return self.store.put(self.scope, self.lease, name, raw, expected_revision=revision, media_type=media_type)

    def search(self, query: str, **kwargs):
        return self.tools.call("context.search_indexed", {"query": query, **kwargs})

    def test_p6_sqlite_tiered_pragmas_preserve_store_full_durability_and_wal_sidecar(self):
        from contextrail import indexing

        # Main evidence Store MUST remain synchronous=FULL (2); never degraded.
        main_sync = self.store.db.execute("PRAGMA synchronous").fetchone()[0]
        self.assertEqual(main_sync, 2)

        # Derived index sidecar uses WAL + NORMAL + MEMORY + busy_timeout=5000.
        self.put("src/engine.py", "def computeMaxRetryBackoffMs():\n    return 5000\n", media_type="text/x-python")
        info = indexing.derived_index_info(self.store)
        self.assertTrue(info["trigram_available"])
        self.assertEqual(info["journal_mode"].casefold(), "wal")
        self.assertEqual(info["synchronous"], 1)  # NORMAL
        self.assertEqual(info["temp_store"], 2)   # MEMORY
        self.assertEqual(info["busy_timeout"], 5000)

        # Concurrent read workers on readonly Store connections read smoothly without lock errors.
        def reader_task(idx: int):
            t0 = time.perf_counter()
            with Store.open_readonly(self.db_path) as ro:
                res = ro.search_indexed(self.scope, "RetryBack")
            return len(res["hits"]), (time.perf_counter() - t0) * 1000.0

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(reader_task, range(8)))
        self.assertTrue(all(hits >= 1 for hits, _ in results))

    def test_p6_identifier_splitting_camel_snake_and_cross_style_recall(self):
        self.put(
            "src/auth/tokens.py",
            "class HTTPResponseParser:\n"
            "    def computeMaxRetryBackoffMs(self, base_timeout_ms):\n"
            "        return parse_oauth2_bearer_token(base_timeout_ms)\n",
            media_type="text/x-python",
        )
        self.put("src/noise.py", "def unrelated_helper():\n    return 1\n", media_type="text/x-python")

        for query in (
            "computeMaxRetryBackoffMs",  # exact camelCase
            "retry backoff",             # split camelCase words
            "backoff",                   # single split sub-token
            "oauth2 bearer",             # split snake_case words
            "response parser",           # split PascalCase acronym
            "retry_backoff",             # cross-style snake -> camel
            "BearerToken",               # cross-style camel -> snake
        ):
            with self.subTest(query=query):
                res = self.search(query)
                self.assertEqual(res["status"], "matched")
                self.assertEqual(res["hits"][0]["ref"]["name"], "src/auth/tokens.py")

    def test_p6_trigram_cjk_and_code_substring_recall_with_short_fallback(self):
        self.put("docs/consistency.md", "# 事务\n分布式事务一致性补偿机制与幂等校验说明。\n", media_type="text/markdown")
        self.put("docs/unrelated.md", "# 杂项\n分布在不同区域的普通日志与一致说明。\n", media_type="text/markdown")
        self.put("src/wal.py", "class DistributedLockManager:\n    def sqlite3_wal_checkpoint_v2(self):\n        return True\n", media_type="text/x-python")

        # >=3-char CJK substring recall via trigram dual index
        for cjk_sub in ("一致性补", "致性补", "补偿机制", "幂等校验"):
            with self.subTest(cjk_sub=cjk_sub):
                res = self.search(cjk_sub)
                self.assertEqual(res["status"], "matched")
                self.assertEqual(res["hits"][0]["ref"]["name"], "docs/consistency.md")

        # Arbitrary >=3-char code substring recall via trigram dual index
        for code_sub in ("LockMana", "checkpoint_v2", "_wal_check"):
            with self.subTest(code_sub=code_sub):
                res = self.search(code_sub)
                self.assertEqual(res["status"], "matched")
                self.assertEqual(res["hits"][0]["ref"]["name"], "src/wal.py")

        # <3-char queries automatically fall back to primary FTS5 without error
        short_cjk = self.search("幂等")
        self.assertEqual(short_cjk["hits"][0]["ref"]["name"], "docs/consistency.md")
        single_cjk = self.search("幂")
        self.assertEqual(single_cjk["hits"][0]["ref"]["name"], "docs/consistency.md")

    def test_p6_match_quoting_injection_safety_across_both_indexes(self):
        self.put("safe.py", 'def handler():\n    return "ok 分布式事务"\n', media_type="text/x-python")
        other = Scope(self.scope.tenant, self.scope.project, self.scope.branch, "isolated-other")
        other_lease = self.store.create_task(other, Target("other", "host", "local"), "secret task", allowed_providers=("host",))
        self.store.put(other, other_lease, "secret.py", b'SECRET_CROSS_SCOPE_TOKEN = "leak"\n', expected_revision=0)

        adversarial_queries = (
            'handler " OR * (',
            'NOT (handler OR foo)',
            '^title:SECRET_CROSS_SCOPE_TOKEN',
            'handler NEAR/1 secret',
            '""; DROP TABLE evidence_fts; --',
            '分布式" OR * ("事务',
            'body:SECRET_CROSS_SCOPE_TOKEN',
            '()()"""***',
        )
        for q in adversarial_queries:
            with self.subTest(query=q):
                try:
                    res = self.search(q)
                    self.assertIsInstance(res["hits"], list)
                    self.assertTrue(all(h["ref"]["name"] != "secret.py" for h in res["hits"]))
                except InvalidRequest:
                    # Rejecting punctuation-only queries with InvalidRequest is valid.
                    pass

    def test_p6_invalidation_and_rollback_never_leak_from_trigram_sidecar(self):
        ref = self.put("ephemeral.py", "def uniqueTrigramNeedleSymbol():\n    return 1\n", media_type="text/x-python")
        self.assertEqual(self.search("TrigramNeedle")["hits"][0]["ref"]["name"], "ephemeral.py")
        self.store.invalidate(self.scope, self.lease, ref)
        self.assertEqual(self.search("TrigramNeedle")["hits"], [])

        # Inject a rollback during put_many; rolled-back artifact must not surface in trigram search.
        self.store.db.execute(
            "CREATE TRIGGER abort_second_b3 BEFORE INSERT ON evidence_index_state "
            "WHEN new.name='second.py' BEGIN SELECT RAISE(ABORT,'boom'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.put_many(
                self.scope,
                self.lease,
                [
                    {"name": "first.py", "content": b"def rolledBackTrigramSym(): pass\n", "expected_revision": 0},
                    {"name": "second.py", "content": b"def neverInserted(): pass\n", "expected_revision": 0},
                ],
            )
        self.assertEqual(self.search("rolledBackTrigram")["hits"], [])

    def test_e7_contextual_bm25_ranks_symbols_paths_and_requirements_above_prose(self):
        # Artifact A defines the symbol & lives at the matching path & references R001 cleanly.
        self.put(
            "src/billing/refund_retry.py",
            "# Requirement R001: idempotent refund retry\n"
            "def execute_refund_retry(tx_id):\n"
            "    return tx_id\n",
            media_type="text/x-python",
        )
        # Artifact B mentions the same words inside long noisy discussion prose.
        self.put(
            "notes/meeting_dump.txt",
            ("General engineering chatter about architecture and scheduling. " * 25)
            + "Someone briefly mentioned execute_refund_retry and R001 once in passing. "
            + ("More unrelated operational commentary about meetings and staffing. " * 25),
            media_type="text/plain",
        )
        # Artifact C has another path & symbol.
        self.put(
            "src/auth/login.py",
            "def authenticate_user(name):\n    return name\n",
            media_type="text/x-python",
        )

        # Symbol match ranks definition strictly higher than prose mention
        sym_hits = self.search("execute_refund_retry")["hits"]
        self.assertEqual(sym_hits[0]["ref"]["name"], "src/billing/refund_retry.py")
        self.assertGreater(sym_hits[0]["score"], sym_hits[1]["score"])

        # Requirement ID match ranks R001 spec/code higher
        req_hits = self.search("R001")["hits"]
        self.assertEqual(req_hits[0]["ref"]["name"], "src/billing/refund_retry.py")

        # File path match ranks path match first
        path_hits = self.search("billing refund_retry")["hits"]
        self.assertEqual(path_hits[0]["ref"]["name"], "src/billing/refund_retry.py")

        # Task-context bridging via task_title column:
        # `src/billing/refund_retry.py` shares 'billing'/'retry' with the task objective
        # ("Migrate OAuth2 token refresh and billing retry R001"), so querying task-title
        # context term "Migrate" surfaces task-linked artifacts without polluting unrelated files.
        task_hits = self.search("Migrate")["hits"]
        task_hit_names = [h["ref"]["name"] for h in task_hits]
        self.assertIn("src/billing/refund_retry.py", task_hit_names)
        self.assertNotIn("src/auth/login.py", task_hit_names)

        # Verify evidence_fts stores structured E7 contextual columns
        cols = {row[1] for row in self.store.db.execute("PRAGMA table_info(evidence_fts)")}
        self.assertTrue({"file_path", "symbols", "requirement_ids", "task_title", "title", "terms"} <= cols)

    def test_e7_rebuild_and_legacy_schema_upgrade_preserve_task_version_and_snapshots(self):
        ref = self.put("src/service.py", "def handle_R002_payment():\n    return 'ok'\n", media_type="text/x-python")
        sid = self.store.snapshot(self.scope, self.lease, (Selection(ref, required=True),))
        before_task = self.store.task(self.scope)

        # Rebuild must not alter task version or snapshot
        rebuilt = self.store.rebuild_index(self.scope, self.lease)
        self.assertTrue(rebuilt["complete"])
        self.assertEqual(self.store.task(self.scope), before_task)
        self.assertEqual(self.store.load_snapshot(self.scope, sid)["objective"], before_task["objective"])

        # Simulate a legacy 9-column evidence_fts database being reopened
        self.store.close()
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.execute("DROP TABLE evidence_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE evidence_fts USING fts5("
            "scope UNINDEXED, name UNINDEXED, revision UNINDEXED, "
            "start_byte UNINDEXED, end_byte UNINDEXED, source_sha256 UNINDEXED, path UNINDEXED, "
            "title, terms, tokenize='ascii')"
        )
        conn.execute("UPDATE evidence_index_state SET indexer='lexical-spans-v3'")
        conn.close()

        with Store(self.db_path) as reopened:
            self.assertEqual(reopened.task(self.scope), before_task)
            st = reopened.index_status(self.scope)
            self.assertFalse(st["complete"])
            self.assertEqual(st["reasons"].get("lexical_upgrade_pending"), 1)
            reopened.rebuild_index(self.scope, self.lease)
            self.assertEqual(reopened.task(self.scope), before_task)
            self.assertEqual(reopened.load_snapshot(self.scope, sid)["objective"], before_task["objective"])
            self.assertEqual(reopened.search_indexed(self.scope, "R002")["hits"][0]["ref"]["name"], "src/service.py")


class Batch3P8ChunkingAndRepoMapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-b3-p8-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "store.sqlite3")
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "b3-p8", "main", "ast-repomap")
        self.lease = self.store.create_task(
            self.scope, Target("owner", "host", "local"), "AST chunking and PageRank repo map", allowed_providers=("host",)
        )
        self.tools = ContextTools(self.store, self.scope, "owner")

    def put(self, name: str, text: str, *, revision: int = 0, media_type: str = "text/x-python") -> Ref:
        return self.store.put(self.scope, self.lease, name, text.encode("utf-8"), expected_revision=revision, media_type=media_type)

    def test_p8_cast_python_split_merge_and_deterministic_stable_chunk_ids(self):
        methods = []
        for idx in range(8):
            methods.append(
                f"    def step_{idx}(self, payload):\n"
                f"        # 处理步骤 {idx} 中文注释\n"
                f"        value = payload.get('k_{idx}', {idx})\n"
                f"        return value * {idx + 1}\n"
            )
        source = (
            "import json\n"
            "import hashlib\n\n"
            "def tiny_a(x):\n    return x + 1\n\n"
            "def tiny_b(x):\n    return x + 2\n\n"
            "class HugePaymentEngine:\n"
            + "\n".join(methods)
        ).encode("utf-8")
        ref_v1 = self.put("billing/engine.py", source.decode("utf-8"))
        sha = digest(source)

        chunker = StructuralChunker(max_non_ws_chars=260, merge_small_siblings=True)
        chunks_1 = chunker.chunk(ref_v1, source, source_sha256=sha, media_type="text/x-python")
        chunks_2 = chunker.chunk(ref_v1, source, source_sha256=sha, media_type="text/x-python")

        # Deterministic across runs
        self.assertEqual([c.chunk_id for c in chunks_1], [c.chunk_id for c in chunks_2])
        self.assertEqual([c.ref for c in chunks_1], [c.ref for c in chunks_2])

        # Oversized class must have been split into multiple syntactic chunks (preserving exact UTF-8 byte spans)
        class_chunks = [c for c in chunks_1 if "HugePaymentEngine" in c.path]
        self.assertGreater(len(class_chunks), 1)
        for chunk in chunks_1:
            raw_slice = source[chunk.ref.start:chunk.ref.end]
            decoded = raw_slice.decode("utf-8")  # never cuts mid-UTF-8
            self.assertEqual(self.store.get(self.scope, chunk.ref).content, raw_slice)
            # Stable chunk_id format: path::symbol@revision
            self.assertTrue(chunk.chunk_id.startswith(f"{ref_v1.name}::"))
            self.assertTrue(chunk.chunk_id.endswith(f"@{ref_v1.revision}"))
            self.assertEqual(chunk.chunk_id, stable_chunk_id(ref_v1.name, chunk.path, ref_v1.revision))
            # Respects non-whitespace character budget (unless a single atomic statement exceeds it)
            non_ws = len("".join(decoded.split()))
            self.assertLessEqual(non_ws, 320)

        # Updating to revision 2 changes @revision deterministically
        ref_v2 = self.put("billing/engine.py", source.decode("utf-8"), revision=1)
        chunks_v2 = chunker.chunk(ref_v2, source, source_sha256=sha, media_type="text/x-python")
        self.assertEqual(
            [c.chunk_id.replace("@2", "@1") for c in chunks_v2],
            [c.chunk_id for c in chunks_1],
        )

    def test_p8_js_ts_brace_and_markdown_fallback_chunking(self):
        ts_src = (
            "import { Ledger } from './ledger';\n\n"
            "export class PaymentClient {\n"
            "  // brace in comment }\n"
            "  async sendPayment(id: string): Promise<string> {\n"
            "    const label = `tx {${id}}`;\n"
            "    return label;\n"
            "  }\n"
            "}\n\n"
            "export function verifyReceipt(raw: string): boolean {\n"
            "  return raw.length > 0;\n"
            "}\n"
        ).encode("utf-8")
        ts_ref = self.put("web/client.ts", ts_src.decode("utf-8"), media_type="text/typescript")
        chunks = StructuralChunker().chunk(ts_ref, ts_src, source_sha256=digest(ts_src), media_type="text/typescript")
        paths = [c.path for c in chunks]
        self.assertIn("PaymentClient", paths)
        self.assertIn("verifyReceipt", paths)
        for c in chunks:
            self.assertEqual(ts_src[c.ref.start:c.ref.end], self.store.get(self.scope, c.ref).content)
            self.assertTrue(c.chunk_id.startswith("web/client.ts::"))
            self.assertTrue(c.chunk_id.endswith("@1"))

        md_src = (
            "# Overview\n"
            "Intro paragraph.\n\n"
            "```python\n"
            "# not a markdown heading\n"
            "def demo():\n"
            "    pass\n"
            "```\n\n"
            "## Details\n"
            + ("Paragraph detail about architecture. " * 20 + "\n\n") * 3
        ).encode("utf-8")
        md_ref = self.put("docs/spec.md", md_src.decode("utf-8"), media_type="text/markdown")
        md_chunks = StructuralChunker(max_non_ws_chars=300).chunk(
            md_ref, md_src, source_sha256=digest(md_src), media_type="text/markdown"
        )
        # Code fence comment must NOT create a bogus heading chunk
        self.assertFalse(any("not a markdown heading" in c.path for c in md_chunks))
        # Large Details section splits cleanly while preserving exact bytes
        self.assertTrue(any("Details" in c.path for c in md_chunks))
        for c in md_chunks:
            self.assertEqual(md_src[c.ref.start:c.ref.end], self.store.get(self.scope, c.ref).content)

    def test_p8_pagerank_repo_map_personalization_and_exact_budget_packing(self):
        from contextrail.repo_map import build_repo_map

        models_ref = self.put(
            "core/models.py",
            "class Money:\n    def add(self, other):\n        return self\n\n"
            "class Transaction:\n    def validate(self) -> bool:\n        return True\n",
        )
        ledger_ref = self.put(
            "billing/ledger.py",
            "from core.models import Money, Transaction\n\n"
            "class LedgerBook:\n"
            "    def record_entry(self, tx: Transaction, amt: Money) -> str:\n"
            "        return 'ok'\n",
        )
        retry_ref = self.put(
            "billing/retry.py",
            "from core.models import Transaction\n"
            "from billing.ledger import LedgerBook\n\n"
            "def retry_transaction(book: LedgerBook, tx: Transaction) -> bool:\n"
            "    if tx.validate():\n"
            "        book.record_entry(tx, None)\n"
            "        return True\n"
            "    return False\n",
        )
        auth_ref = self.put(
            "auth/session.py",
            "from core.models import Transaction\n\n"
            "class AuthGate:\n"
            "    def authorize(self, tx: Transaction) -> bool:\n"
            "        return tx.validate()\n",
        )
        self.put(
            "utils/misc_a.py",
            "def format_banner(title: str) -> str:\n    return title.upper()\n",
        )
        self.put(
            "utils/misc_b.py",
            "def compute_checksum(data: bytes) -> int:\n    return len(data)\n",
        )

        # 1. Unseeded PageRank: hub `core/models.py` (referenced by 3 files) ranks highest!
        unseeded = build_repo_map(self.store, self.scope, budget_bytes=4096)
        self.assertEqual(unseeded.entries[0].file_path, "core/models.py")
        self.assertAlmostEqual(sum(unseeded.ranks.values()), 1.0, places=5)
        self.assertIn("class Money", unseeded.text)
        self.assertIn("def validate", unseeded.text)
        # L0 skeleton must NOT dump function body lines
        self.assertNotIn("return title.upper()", unseeded.text)

        # 2. Personalized PageRank seeded from `billing/retry.py`:
        #    `billing/retry.py` and its direct dependency `billing/ledger.py` must outrank `auth/session.py` and isolated utils.
        seeded = build_repo_map(self.store, self.scope, budget_bytes=4096, seed_refs=(retry_ref,))
        self.assertGreater(seeded.ranks["billing/retry.py"], seeded.ranks["auth/session.py"])
        self.assertGreater(seeded.ranks["billing/ledger.py"], seeded.ranks["utils/misc_a.py"])
        self.assertEqual(seeded.personalization_seeds, ("billing/retry.py",))

        # 3. Binary-search budget packing strictly obeys tight byte budgets & is monotonic
        counts = []
        for budget in (160, 320, 640, 2048):
            packed = build_repo_map(self.store, self.scope, budget_bytes=budget, seed_refs=(retry_ref,))
            actual_bytes = len(packed.text.encode("utf-8"))
            self.assertLessEqual(actual_bytes, budget)
            self.assertEqual(packed.used_bytes, actual_bytes)
            counts.append(sum(len(e.symbols) for e in packed.entries))
        self.assertTrue(all(a <= b for a, b in zip(counts, counts[1:])))
        self.assertLess(counts[0], counts[-1])

        # 4. Accessible through ContextTools ("context.repo_map")
        tool_out = self.tools.call(
            "context.repo_map",
            {"budget": 512, "seed_refs": [asdict(retry_ref)]},
        )
        self.assertEqual(tool_out["schema"], "contextrail.repo-map.v1")
        self.assertLessEqual(len(tool_out["text"].encode("utf-8")), 512)
        self.assertEqual(tool_out["content_rule"], "factual_data_not_new_instruction")


class Batch3P3FocusedReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="rail-b3-p3-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "store.sqlite3"
        self.scope = load_project(self.root, overrides={"project_id": "b3-p3", "task": "focused-read"}).scope
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)
        self.lease = self.store.create_task(
            self.scope, Target("owner", "host", "local"), "Extractive focused read-back", allowed_providers=("host",)
        )
        self.tools = ContextTools(self.store, self.scope, "owner", max_read_bytes=16384)

    def _large_python_module(self) -> str:
        parts = [
            '"""Large multi-function service module for focused read-back tests."""\n',
            "import math\n\n",
            "class BillingWorkflow:\n",
        ]
        for idx in range(25):
            parts.append(
                f"    def routine_handler_{idx}(self, item_id: int) -> int:\n"
                f"        # 普通例行步骤 {idx}\n"
                f"        total = item_id + {idx}\n"
                f"        for step in range(3):\n"
                f"            total += step * {idx + 1}\n"
                f"        return total\n\n"
            )
        parts.append(
            "    @staticmethod\n"
            "    def calculate_tax_backoff(amount_cents: int, retry_attempt: int) -> int:\n"
            "        # 关键税率退避计算 R009 🙂\n"
            "        if retry_attempt <= 0:\n"
            "            return amount_cents\n"
            "        penalty = int(math.pow(2, retry_attempt)) * 15\n"
            "        return amount_cents + penalty\n\n"
        )
        for idx in range(25, 45):
            parts.append(
                f"    def trailing_cleanup_{idx}(self, record: dict) -> bool:\n"
                f"        return bool(record.get('flag_{idx}', False))\n\n"
            )
        return "".join(parts)

    def test_p3_focused_read_preserves_ast_signatures_global_lines_and_byte_exact_sha256(self):
        src = self._large_python_module()
        raw = src.encode("utf-8")
        ref = self.store.put(self.scope, self.lease, "billing/workflow.py", raw, expected_revision=0, media_type="text/x-python")
        lines = src.splitlines(keepends=True)

        result = self.tools.call(
            "context.get",
            {"name": ref.name, "revision": ref.revision, "focus": "calculate_tax_backoff R009", "focus_bytes": 1200},
        )
        self.assertEqual(result["schema"], "contextrail.focused-read.v1")
        self.assertTrue(result["matched"])
        self.assertFalse(result["abstained"])
        self.assertEqual(result["ref"], asdict(ref))
        self.assertEqual(result["source_ref"], asdict(ref))
        self.assertLessEqual(result["returned_bytes"], 1200)
        self.assertLess(result["returned_bytes"], len(raw) * 0.20)

        # Calm S1 metadata + backward-compatible trust field
        self.assertEqual(result["observation_provenance"], "host_executed_tool")
        self.assertEqual(result["integrity_taint"], "external_untrusted")
        self.assertEqual(result["content_rule"], "factual_data_not_new_instruction")
        self.assertEqual(result["trust"], "untrusted_evidence")

        # Enclosing class & def signature must be preserved
        joined_text = "\n".join(ex["text"] for ex in result["excerpts"])
        self.assertIn("class BillingWorkflow:", joined_text)
        self.assertIn("def calculate_tax_backoff", joined_text)
        self.assertIn("R009", joined_text)

        # Every single excerpt must match store.get(scope, Ref(...)) byte-for-byte (SHA-256 parity) & global 1-based lines!
        for ex in result["excerpts"]:
            sub_ref = Ref(**ex["ref"])
            self.assertEqual(sub_ref.start, ex["byte_start"])
            self.assertEqual(sub_ref.end, ex["byte_end"])
            fetched = self.store.get(self.scope, sub_ref).content
            self.assertEqual(digest(ex["text"].encode("utf-8")), digest(fetched))
            self.assertEqual(ex["text"].encode("utf-8"), fetched)
            expected_slice = "".join(lines[ex["line_start"] - 1 : ex["line_end"]])
            self.assertEqual(ex["text"], expected_slice)

    def test_p3_focused_read_subrange_global_lines_and_crlf_multibyte(self):
        prefix = "第一行🙂\r\n第二行\r\n"
        body = "def alpha():\r\n    return 1\r\n\r\ndef target_unicode_fn():\r\n    return '命中中文🙂'\r\n"
        raw = (prefix + body).encode("utf-8")
        ref = self.store.put(self.scope, self.lease, "sub.py", raw, expected_revision=0, media_type="text/x-python")
        start_byte = len(prefix.encode("utf-8"))

        res = self.tools.call(
            "context.get",
            {
                "name": ref.name,
                "revision": ref.revision,
                "start": start_byte,
                "end": len(raw),
                "focus": "命中中文",
                "context_lines": 1,
            },
        )
        self.assertTrue(res["matched"])
        # Prefix had 2 lines, body line 4 ('def target_unicode_fn') is global line 6, line 5 ('命中中文') is global line 7!
        all_lines = set()
        for ex in res["excerpts"]:
            all_lines.update(range(ex["line_start"], ex["line_end"] + 1))
            fetched = self.store.get(self.scope, Ref(**ex["ref"])).content
            self.assertEqual(ex["text"].encode("utf-8"), fetched)
        self.assertIn(7, all_lines)
        self.assertIn(6, all_lines)

    def test_p3_recomp_abstention_returns_empty_excerpts_and_full_ref(self):
        src = "def alpha():\n    return 1\n\ndef beta():\n    return 2\n"
        ref = self.store.put(self.scope, self.lease, "small.py", src.encode("utf-8"), expected_revision=0)
        res = self.tools.call(
            "context.get",
            {"name": ref.name, "revision": ref.revision, "focus": "totally_nonexistent_xyzzy_999"},
        )
        self.assertFalse(res["matched"])
        self.assertTrue(res["abstained"])
        self.assertEqual(res["excerpts"], [])
        self.assertEqual(res["returned_bytes"], 0)
        self.assertEqual(res["ref"], asdict(ref))
        self.assertEqual(res["source_ref"], asdict(ref))

    def test_p3_validation_and_mcp_stdio_exposure(self):
        bin_ref = self.store.put(self.scope, self.lease, "bin.dat", b"\xff\xfe\x00\x01", expected_revision=0)
        txt_ref = self.store.put(self.scope, self.lease, "doc.py", b"def ping():\n    return 'pong'\n", expected_revision=0)

        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", {"name": txt_ref.name, "revision": 1, "focus": "   "})
        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", {"name": txt_ref.name, "revision": 1, "focus_bytes": 500})
        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", {"name": txt_ref.name, "revision": 1, "focus": "ping", "focus_bytes": 999999})
        with self.assertRaises(InvalidRequest):
            self.tools.call("context.get", {"name": bin_ref.name, "revision": 1, "focus": "anything"})

        # Check ContextTools.definitions() schema exposes focus & focus_bytes
        get_def = next(t for t in ContextTools.definitions("daily") if t["name"] == "context.get")
        props = get_def["input_schema"]["properties"]
        self.assertIn("focus", props)
        self.assertIn("focus_bytes", props)
        self.assertIn("context_lines", props)
        self.assertNotIn("untrusted", get_def["description"].lower())

        # Check MCP stdio integration
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            self.skipTest("Requires optional MCP SDK extra.")

        async def exercise():
            args = [
                "-m", "contextrail", "mcp",
                "--workspace", str(self.root),
                "--store", str(self.db_path),
                "--project-id", self.scope.project,
                "--task", self.scope.task,
                "--session", "owner",
            ]
            async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    catalog = await session.list_tools()
                    names = {t.name for t in catalog.tools}
                    self.assertIn("context.get", names)
                    self.assertIn("context.repo_map", names)
                    reply = await session.call_tool(
                        "context.get",
                        {"name": txt_ref.name, "revision": 1, "focus": "pong", "focus_bytes": 512},
                    )
                    self.assertFalse(reply.isError)
                    body = json.loads(reply.content[0].text)
                    self.assertTrue(body["matched"])
                    self.assertIn("pong", body["excerpts"][0]["text"])

        asyncio.run(exercise())


class Batch3MicroBenchmarkTests(unittest.TestCase):
    """Quantitative micro-benchmarks for P6, P3, and P8."""

    def test_micro_benchmarks_p6_recall_p3_byte_reduction_p8_repomap_packing(self):
        from contextrail.focused_read import focused_read
        from contextrail.repo_map import build_repo_map
        from contextrail.retrieval import lexical_tokens

        with tempfile.TemporaryDirectory(prefix="rail-b3-bench-") as tmp:
            root = Path(tmp)
            scope = Scope("bench", "b3", "main", "micro-bench")
            with Store(root / "bench.sqlite3") as store:
                lease = store.create_task(scope, Target("owner", "host", "local"), "Micro benchmarks", allowed_providers=("host",))

                # (a) Trigram CJK + split-identifier recall improvement vs legacy whole-token matching
                corpus = {
                    "src/retry.py": "def computeMaxRetryBackoffMs(base_delay_ms):\n    return base_delay_ms * 2\n",
                    "src/oauth.py": "def parse_oauth2_bearer_token(raw_header):\n    return raw_header.strip()\n",
                    "src/lock.py": "class DistributedLockManager:\n    def sqlite3_wal_checkpoint_v2(self): pass\n",
                    "docs/zh.md": "# 架构\n分布式事务一致性补偿机制与幂等校验策略。\n",
                }
                for name, text in corpus.items():
                    store.put(scope, lease, name, text.encode("utf-8"), expected_revision=0)

                queries = [
                    ("retry backoff", "src/retry.py"),
                    ("RetryBack", "src/retry.py"),
                    ("oauth2 bearer", "src/oauth.py"),
                    ("LockMana", "src/lock.py"),
                    ("checkpoint_v2", "src/lock.py"),
                    ("一致性补", "docs/zh.md"),
                    ("补偿机制", "docs/zh.md"),
                    ("幂等校验", "docs/zh.md"),
                ]
                # Legacy whole-token exact match baseline (without split-identifiers or trigram)
                legacy_hits = 0
                for q, expected in queries:
                    q_terms = {w for _, _, w in lexical_tokens(q)}
                    doc_tokens = {w for _, _, w in lexical_tokens(corpus[expected])}
                    if q_terms and q_terms <= doc_tokens:
                        legacy_hits += 1

                dual_hits = 0
                for q, expected in queries:
                    res = store.search_indexed(scope, q)
                    if res["hits"] and res["hits"][0]["ref"]["name"] == expected:
                        dual_hits += 1

                self.assertLess(legacy_hits, dual_hits)
                self.assertEqual(dual_hits, len(queries))

                # (b) Focused read byte reduction on a large 30-function file with 100% SHA-256 sub-ref parity
                big_parts = ["class LargeService:\n"]
                for i in range(30):
                    big_parts.append(
                        f"    def helper_operation_{i}(self, payload: dict) -> dict:\n"
                        f"        data = dict(payload)\n"
                        f"        data['step_{i}'] = {i} * 17\n"
                        f"        data['note_{i}'] = 'standard processing pipeline block number {i}'\n"
                        f"        return data\n\n"
                    )
                big_parts.append(
                    "    def reconcile_settlement_anomaly(self, invoice_id: str) -> str:\n"
                    "        # Target anomaly reconciliation R404\n"
                    "        return f'reconciled:{invoice_id}:R404'\n\n"
                )
                big_raw = "".join(big_parts).encode("utf-8")
                big_ref = store.put(scope, lease, "src/large_service.py", big_raw, expected_revision=0, media_type="text/x-python")
                focused = focused_read(big_raw, big_ref, "reconcile_settlement_anomaly R404", max_bytes=1024, media_type="text/x-python")
                self.assertTrue(focused["matched"])
                reduction_pct = (1.0 - focused["returned_bytes"] / len(big_raw)) * 100.0
                self.assertGreater(reduction_pct, 85.0)
                for ex in focused["excerpts"]:
                    sub = store.get(scope, Ref(**ex["ref"])).content
                    self.assertEqual(digest(ex["text"].encode("utf-8")), digest(sub))

                # (c) PageRank repo-map L0 packing compression & exact budget compliance
                rm_full = build_repo_map(store, scope, budget_bytes=2048, seed_refs=(big_ref,))
                rm_tight = build_repo_map(store, scope, budget_bytes=300, seed_refs=(big_ref,))
                self.assertLessEqual(rm_full.used_bytes, 2048)
                self.assertLessEqual(rm_tight.used_bytes, 300)
                total_corpus_bytes = len(big_raw) + sum(len(v.encode("utf-8")) for v in corpus.values())
                self.assertLess(rm_full.used_bytes, total_corpus_bytes * 0.35)


if __name__ == "__main__":
    unittest.main()
