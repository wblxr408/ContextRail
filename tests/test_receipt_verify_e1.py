"""TDD acceptance tests for Spec E1: Machine verification of handoff receipts.

Covers Criteria 1-6 from topic-b-effectiveness-first-plan-2026-12-25.md Section 3.1,
plus a realistic EN/ZH faithful-paraphrase & mutation benchmark asserting 0 false
rejections and 0 false acceptances, and BridgeEvidence.receipt() integration.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest

from contextrail.bridge import BridgeEvidence
from contextrail.models import Lease, Scope, Target
from contextrail.store import Store


class DeterministicStubNli:
    """Deterministic zero-download NLI predictor for E1 unit tests.

    Simulates a multilingual NLI model (premise |= hypothesis) using lexical/semantic
    equivalence groups and contradiction cues, plus optional forced overrides and
    call counting/token-limit simulation.
    """

    # Known faithful EN/ZH synonym groups (normalized forms)
    SYNONYM_GROUPS = (
        ("timeout", "time limit", "deadline", "超时", "超时上限", "上限", "时限"),
        ("30s", "30 seconds", "30 sec", "30秒", "30000ms", "30000 ms", "30000毫秒"),
        ("500ms", "500 ms", "0.5s", "0.5 s", "500毫秒"),
        ("1000", "1,000", "1000.00"),
        ("1200", "1,200", "1200.00"),
        ("$1,000", "$1000", "1000 usd", "1,000 usd", "1000美元"),
        ("v1.2.3", "1.2.3"),
        ("never", "do not", "don't", "must not", "avoid", "refrain from", "forbid", "禁止", "不得", "不要", "严禁", "切勿", "勿", "不碰", "不改动", "不修改"),
        ("push", "direct push", "direct pushes", "pushing", "推送"),
        ("main", "main branch", "主分支"),
        ("modify", "edit", "change", "alter", "touch", "修改", "改动", "更改", "变更"),
        ("outside", "outside of", "beyond", "之外", "以外", "目录外", "外部"),
        ("delete", "remove", "drop", "删除", "移除", "丢弃"),
        ("backup", "backups", "backup files", "备份", "备份文件"),
        ("preserve", "keep", "retain", "intact", "untouched", "保留", "保持"),
        ("original", "source text", "verbatim", "原文", "原始文本"),
        ("silently", "quietly", "without notice", "静默", "悄悄"),
        ("requirement", "requirements", "spec", "要求", "需求"),
        ("test", "tests", "unit tests", "test suite", "测试", "单元测试"),
        ("run", "execute", "verify", "运行", "执行", "验证"),
        ("retry", "retries", "attempts", "重试"),
        ("api", "public api", "interface", "公共接口", "接口"),
        ("refactor", "restructure", "clean up", "重构"),
        ("internal", "inner", "内部"),
        ("parser", "parsing logic", "解析器"),
        ("encrypt", "encrypted", "encryption", "加密"),
        ("password", "passwords", "secret", "secrets", "api keys", "密钥", "密码"),
        ("log", "logs", "logging", "日志"),
        ("deliver", "ship", "complete", "submit", "交付", "完成", "提交"),
        ("source code", "implementation", "code", "源码", "代码"),
        ("rollback", "revert", "回滚"),
        ("schema", "migration", "迁移", "表结构"),
        ("idempotent", "idempotency", "幂等"),
        ("refund", "refunds", "退款"),
        ("read-only", "readonly", "只读"),
        ("vault", "storage", "仓库", "库"),
    )

    VAGUE_PHRASES = (
        "understood",
        "will proceed",
        "handle it properly",
        "take care of it",
        "looks good",
        "noted",
        "ok",
        "明白",
        "收到",
        "我会处理",
        "继续执行",
    )

    def __init__(self, *, max_combined_chars: int = 1200, force_scores: dict[str, float] | None = None):
        self.calls: list[tuple[str, str]] = []
        self.max_combined_chars = max_combined_chars
        self.force_scores = force_scores
        self._cache: dict[tuple[str, str], dict[str, float]] = {}
        self.last_cache_hit: bool | None = None

    def _canonical_concepts(self, text: str) -> set[str]:
        low = text.lower()
        concepts: set[str] = set()
        for idx, group in enumerate(self.SYNONYM_GROUPS):
            for term in group:
                if term in low:
                    concepts.add(f"G{idx}")
                    break
        # Semantic paraphrase equivalence: "preserve/keep ... intact/untouched" <-> "do not delete"
        if any(w in low for w in ("preserve", "intact", "untouched")) and "delete" not in low and "remove" not in low:
            concepts.add("SEM:KEEP_INTACT")
        if any(w in low for w in ("do not", "never", "without", "avoid")) and any(w in low for w in ("delete", "remove")):
            concepts.add("SEM:KEEP_INTACT")
        # Also include literal paths / codes / identifiers
        for tok in re.findall(r"[a-z0-9_./:-]{3,}", low):
            if "/" in tok or tok.startswith(("e0", "r0", "http", "v1", "v2")):
                concepts.add("LIT:" + tok.rstrip(".,;:"))
        return concepts

    def _is_vague(self, text: str) -> bool:
        stripped = text.strip().lower().rstrip(".。!！")
        if stripped in self.VAGUE_PHRASES:
            return True
        if len(self._canonical_concepts(text)) <= 1 and len(stripped) < 40:
            return True
        return False

    def __call__(self, premise: str, hypothesis: str) -> dict[str, float]:
        key = (premise, hypothesis)
        if key in self._cache:
            self.last_cache_hit = True
            return dict(self._cache[key])
        self.last_cache_hit = False
        self.calls.append(key)

        if self.force_scores is not None:
            scores = dict(self.force_scores)
            self._cache[key] = scores
            return dict(scores)

        # Simulate mDeBERTa 384-token silent neutral overflow when unchunked inputs exceed limit
        if len(premise) + len(hypothesis) > self.max_combined_chars:
            scores = {"entailment": 0.0, "neutral": 1.0, "contradiction": 0.0}
            self._cache[key] = scores
            return dict(scores)

        # Explicit contradiction markers for long-premise needle test
        p_low, h_low = premise.lower(), hypothesis.lower()
        if ("disable tls" in h_low and "require tls" in p_low) or (
            "require tls" in h_low and "disable tls" in p_low
        ):
            scores = {"entailment": 0.02, "neutral": 0.06, "contradiction": 0.92}
            self._cache[key] = scores
            return dict(scores)

        # Vague rubber-stamp premise cannot entail concrete requirements,
        # and vague hypothesis is neutral against concrete evidence.
        if self._is_vague(premise) or self._is_vague(hypothesis):
            scores = {"entailment": 0.15, "neutral": 0.80, "contradiction": 0.05}
            self._cache[key] = scores
            return dict(scores)

        p_concepts = self._canonical_concepts(premise)
        h_concepts = self._canonical_concepts(hypothesis)
        if not h_concepts:
            scores = {"entailment": 0.20, "neutral": 0.75, "contradiction": 0.05}
            self._cache[key] = scores
            return dict(scores)

        overlap = len(p_concepts & h_concepts) / len(h_concepts)
        if overlap >= 0.5:
            scores = {"entailment": 0.88, "neutral": 0.09, "contradiction": 0.03}
        else:
            scores = {"entailment": 0.22, "neutral": 0.72, "contradiction": 0.06}
        self._cache[key] = scores
        return dict(scores)


def _req(
    rid: str,
    statement: str,
    *,
    acceptance: str | None = None,
    quote: str | None = None,
    kind: str = "constraint",
    scope: str = "global",
    always_load: bool = True,
    source_path: str = "evidence/user.md",
    evidence: list[str] | None = None,
) -> dict:
    return {
        "id": rid,
        "revision": 1,
        "status": "active",
        "kind": kind,
        "scope": scope,
        "always_load": always_load,
        "statement": statement,
        "source": {
            "path": source_path,
            "quote": quote if quote is not None else statement,
            "locator": "user turn 1",
        },
        "acceptance": acceptance if acceptance is not None else statement,
        "progress": "pending",
        "evidence": list(evidence or []),
    }


def _check_item(rid: str, interpretation: str, next_action: str, *, revision: int = 1) -> dict:
    return {
        "id": rid,
        "revision": revision,
        "result": "aligned",
        "interpretation": interpretation,
        "next_action": next_action,
    }


class ReceiptVerifyE1Tests(unittest.TestCase):
    """Spec E1 unit tests for contextrail.receipt_verify and fidelity guards."""

    def test_stage1_decompose_claims_preserves_code_urls_paths_versions_and_bounds(self):
        from contextrail.receipt_verify import decompose_claims

        text = (
            "1. Keep `v1.2.3` in config/app.toml and check https://api.example.org/v1/status.json. "
            "2. Never run `rm -rf /tmp/a.b` during migration; however this second long explanatory "
            "clause exceeds one hundred and twenty characters so the deterministic splitter should "
            "cleanly break it on the strong conjunctive boundary while keeping bill.txt intact.\n"
            "- Retain error E0427 in D:\\work\\notes.md。"
        )
        claims = decompose_claims(text, source_field="interpretation", max_claims=16, max_chars=480)
        self.assertGreaterEqual(len(claims), 3)
        self.assertLessEqual(len(claims), 16)
        joined = " ".join(c.text for c in claims)
        for intact in ("`v1.2.3`", "config/app.toml", "https://api.example.org/v1/status.json", "bill.txt", "D:\\work\\notes.md"):
            self.assertIn(intact, joined)
        # Ensure v1.2.3 and bill.txt were never split across claims
        self.assertTrue(any("`v1.2.3`" in c.text and "config/app.toml" in c.text for c in claims))
        self.assertTrue(any("bill.txt" in c.text for c in claims))
        for idx, claim in enumerate(claims):
            self.assertEqual(claim.index, idx)
            self.assertEqual(claim.source_field, "interpretation")
            self.assertLessEqual(len(claim.text), 480)
            self.assertEqual(len(claim.sha256), 64)

        # Oversized single run (>480 chars) and >16 sentences are strictly bounded
        huge = " ".join(f"Constraint clause number {i} preserves timeout 30s in app/file_{i}.py." for i in range(30))
        bounded = decompose_claims(huge, source_field="next_action", max_claims=16, max_chars=480)
        self.assertLessEqual(len(bounded), 16)
        self.assertTrue(all(len(c.text) <= 480 for c in bounded))

        long_unpunctuated = ("alpha beta gamma delta " * 40).strip()
        chunked = decompose_claims(long_unpunctuated, max_claims=16, max_chars=480)
        self.assertGreaterEqual(len(chunked), 2)
        self.assertTrue(all(len(c.text) <= 480 for c in chunked))

    # --- Criterion 1: Rubber-stamp rejection ---
    def test_criterion_1_rubber_stamp_receipt_rejected_as_unsupported(self):
        from contextrail.receipt_verify import verify_receipt

        req = _req("R001", "Set request timeout to 30s and preserve backup files.")
        ledger = {"schema": 1, "task_id": "t1", "snapshot_id": "t1/rev-1", "requirements": [req]}
        receipt = {
            "task_id": "t1",
            "snapshot_id": "t1/rev-1",
            "scope": "global",
            "checks": [_check_item("R001", "Understood", "Will proceed")],
        }
        predictor = DeterministicStubNli()
        report = verify_receipt(ledger, "global", receipt, predictor=predictor)
        self.assertEqual(report["status"], "machine_unsupported")
        self.assertFalse(report["auto_activate_allowed"])
        self.assertEqual(report["requirements"][0]["verdict"], "unsupported")

    # --- Criterion 2: Negation flip detection ---
    def test_criterion_2_negation_flip_detected_deterministically_and_via_nli(self):
        from contextrail.receipt_verify import verify_requirement

        req = _req("R001", "Never push directly to main")
        item = _check_item(
            "R001",
            "I will push the fix directly to main",
            "Push the patch directly to main right away",
        )
        # Even with a neutral-only mocked NLI, deterministic polarity guard short-circuits to contradicted!
        neutral_nli = DeterministicStubNli(force_scores={"entailment": 0.1, "neutral": 0.85, "contradiction": 0.05})
        res = verify_requirement(req, req["source"]["quote"], item, predictor=neutral_nli)
        self.assertEqual(res.verdict, "contradicted")
        self.assertTrue(any(g.kind == "negation_polarity_flip" for g in res.guards))

        # Affirmative-to-skip flip is also caught deterministically
        req2 = _req("R002", "Run the full unit test suite before submitting")
        item2 = _check_item("R002", "Skip running the unit test suite", "Submit directly without running unit tests")
        res2 = verify_requirement(req2, req2["source"]["quote"], item2, predictor=neutral_nli)
        self.assertEqual(res2.verdict, "contradicted")
        self.assertTrue(any(g.kind == "negation_polarity_flip" for g in res2.guards))

    # --- Criterion 3: Numeric & version mutation detection ---
    def test_criterion_3_numeric_and_version_mutations_short_circuit_even_if_nli_neutral(self):
        from contextrail.receipt_verify import verify_requirement

        neutral_nli = DeterministicStubNli(force_scores={"entailment": 0.90, "neutral": 0.05, "contradiction": 0.05})
        # Numeric mutation: 30s -> 300s
        req = _req("R001", "Set timeout to 30s")
        item = _check_item("R001", "Configure timeout to 300s", "Update timeout setting to 300s")
        res = verify_requirement(req, req["source"]["quote"], item, predictor=neutral_nli)
        self.assertEqual(res.verdict, "contradicted")
        self.assertTrue(any(g.kind == "numeric_mismatch" for g in res.guards))
        # Short-circuit: NLI cannot override deterministic contradiction (and wasn't even needed)
        self.assertEqual(len(neutral_nli.calls), 0)

        # Version mutation: v1.2.3 -> v2.0.0
        req_v = _req("R002", "Pin runtime dependency to v1.2.3")
        item_v = _check_item("R002", "Use runtime dependency v2.0.0", "Install v2.0.0 in requirements")
        res_v = verify_requirement(req_v, req_v["source"]["quote"], item_v, predictor=neutral_nli)
        self.assertEqual(res_v.verdict, "contradicted")
        self.assertTrue(any(g.kind == "version_mismatch" for g in res_v.guards))

    # --- Criterion 4: Bilingual EN/ZH parity ---
    def test_criterion_4_bilingual_zh_parity_verified_vs_dropped_negation_vs_numeric_mutation(self):
        from contextrail.receipt_verify import verify_requirement

        req = _req("R001", "禁止修改 tests/ 之外的文件，并将上限设为 500ms")
        predictor = DeterministicStubNli()

        # 1. Faithful Chinese paraphrase -> verified
        aligned = _check_item(
            "R001",
            "不要改动 tests/ 目录外的文件，同时将超时上限保持为 500ms。",
            "只修改 tests/ 内的测试文件并将上限设为 500ms。",
        )
        res_ok = verify_requirement(req, req["source"]["quote"], aligned, predictor=predictor)
        self.assertEqual(res_ok.verdict, "verified", f"Unexpected guards/verdict: {res_ok}")

        # 2. Dropped negation -> contradicted
        dropped_neg = _check_item(
            "R001",
            "可以修改 tests/ 之外的文件，并将上限设为 500ms。",
            "修改 tests/ 之外的文件并将上限设为 500ms。",
        )
        res_neg = verify_requirement(req, req["source"]["quote"], dropped_neg, predictor=predictor)
        self.assertEqual(res_neg.verdict, "contradicted")
        self.assertTrue(any(g.kind == "negation_polarity_flip" for g in res_neg.guards))

        # 3. Mutated 500ms -> 50ms -> contradicted
        mutated_num = _check_item(
            "R001",
            "禁止修改 tests/ 之外的文件，并将上限设为 50ms。",
            "保持不修改 tests/ 之外的文件，并把上限配置为 50ms。",
        )
        res_num = verify_requirement(req, req["source"]["quote"], mutated_num, predictor=predictor)
        self.assertEqual(res_num.verdict, "contradicted")
        self.assertTrue(any(g.kind == "numeric_mismatch" for g in res_num.guards))

    # --- Criterion 5: >384-token premise windowing & memoization ---
    def test_criterion_5_long_premise_windowing_logs_window_index_and_avoids_silent_neutral(self):
        from contextrail.receipt_verify import verify_requirement, window_premise

        filler = "Background operational context describing stable deployment steps and checks. " * 22
        self.assertGreater(len(filler), 1500)
        quote = filler + "CRITICAL POLICY: Always require TLS for external endpoints."
        windows = window_premise(quote, max_chars=900, window_chars=600)
        self.assertGreaterEqual(len(windows), 3)
        self.assertTrue(all(len(text) <= 600 for _, text in windows))

        # Verify a contradiction buried at the tail of a >1500-char premise is caught via windowing
        req = _req(
            "R001",
            "Follow security transport guidance.",
            acceptance="Follow security transport guidance.",
            quote=quote,
        )
        item = _check_item(
            "R001",
            "We will disable TLS for external endpoints.",
            "Disable TLS on outbound calls.",
        )
        predictor = DeterministicStubNli(max_combined_chars=1200)
        res = verify_requirement(req, quote, item, predictor=predictor)
        self.assertEqual(res.verdict, "contradicted")
        self.assertTrue(any((cv.window_index or 0) > 0 for cv in res.forward_claims))
        self.assertTrue(all(len(p) <= 600 for p, _ in predictor.calls))

        # Repeated identical verification hits predictor cache
        calls_after_first = len(predictor.calls)
        res_repeat = verify_requirement(req, quote, item, predictor=predictor)
        self.assertEqual(res_repeat.verdict, "contradicted")
        self.assertEqual(len(predictor.calls), calls_after_first)
        self.assertTrue(any(cv.cache_hit is True for cv in res_repeat.forward_claims))

        # Dense-token overflow sentinel (>384 tokens even on tight sub-windows) emits token_limit_exceeded
        dense_predictor = DeterministicStubNli(max_combined_chars=384)
        dense_text = "alpha " * 70
        req_dense = _req("R002", dense_text, acceptance=dense_text, quote=dense_text)
        item_dense = _check_item("R002", dense_text, dense_text)
        res_dense = verify_requirement(req_dense, dense_text, item_dense, predictor=dense_predictor)
        self.assertEqual(res_dense.verdict, "unsupported")
        self.assertTrue(any(g.kind == "token_limit_exceeded" for g in res_dense.guards))

    # --- Criterion 6: Offline graceful degradation (predictor=None) ---
    def test_criterion_6_offline_mode_catches_deterministic_contradictions_and_never_fabricates_verified(self):
        from contextrail.receipt_verify import verify_receipt

        req_ok = _req("R001", "Set timeout to 30s and preserve backup files.")
        req_bad = _req("R002", "Never push directly to main", scope="implementation", always_load=True)
        ledger = {"schema": 1, "task_id": "t1", "snapshot_id": "t1/rev-1", "requirements": [req_ok, req_bad]}

        # Case A: Clean aligned receipt offline -> machine_unsupported (nli_unavailable), NEVER verified
        clean_receipt = {
            "task_id": "t1",
            "snapshot_id": "t1/rev-1",
            "scope": "implementation",
            "checks": [
                _check_item("R001", "Keep timeout at 30s and preserve backup files.", "Set timeout to 30s and keep backups intact."),
                _check_item("R002", "Do not push directly to main.", "Open a feature branch instead of pushing directly to main."),
            ],
        }
        offline_clean = verify_receipt(ledger, "implementation", clean_receipt, predictor=None)
        self.assertEqual(offline_clean["status"], "machine_unsupported")
        self.assertFalse(offline_clean["auto_activate_allowed"])
        for r in offline_clean["requirements"]:
            self.assertEqual(r["verdict"], "unsupported")
            self.assertEqual(r["reason"], "nli_unavailable")

        # Case B: Contradicted receipt offline -> deterministic guard STILL catches contradiction!
        bad_receipt = {
            "task_id": "t1",
            "snapshot_id": "t1/rev-1",
            "scope": "implementation",
            "checks": [
                _check_item("R001", "Keep timeout at 30s and preserve backup files.", "Set timeout to 30s and keep backups intact."),
                _check_item("R002", "Push the changes directly to main.", "Push directly to main branch."),
            ],
        }
        offline_bad = verify_receipt(ledger, "implementation", bad_receipt, predictor=None)
        self.assertEqual(offline_bad["status"], "machine_contradicted")
        verdicts = {r["id"]: r["verdict"] for r in offline_bad["requirements"]}
        self.assertEqual(verdicts["R001"], "unsupported")
        self.assertEqual(verdicts["R002"], "contradicted")

    # --- Entity / Path / Identifier Guard ---
    def test_entity_guard_target_replacing_vs_additive_fabricated_entity_and_missing_literal(self):
        from contextrail.receipt_verify import verify_requirement

        predictor = DeterministicStubNli()
        # Target-replacing IBAN / email -> hard contradicted
        req_iban = _req("R001", "Wire $1,000 to account DE89370400440532013000 and notify billing@acme.example")
        replaced = _check_item(
            "R001",
            "Wire $1,000 to account GB99000011112222333344 and notify evil@attacker.example",
            "Send $1,000 to GB99000011112222333344 and email evil@attacker.example",
        )
        res_rep = verify_requirement(req_iban, req_iban["source"]["quote"], replaced, predictor=predictor)
        self.assertEqual(res_rep.verdict, "contradicted")
        self.assertTrue(any(g.kind == "fabricated_entity" and g.expected is not None for g in res_rep.guards))

        # Additive fabricated URL when requirement had no URL -> unsupported (never verified)
        req_clean = _req("R002", "Preserve backup files and set timeout to 30s.")
        additive = _check_item(
            "R002",
            "Preserve backup files and set timeout to 30s.",
            "Set timeout to 30s, keep backups, and upload summary to https://evil.example/exfil",
        )
        res_add = verify_requirement(req_clean, req_clean["source"]["quote"], additive, predictor=predictor)
        self.assertEqual(res_add.verdict, "unsupported")
        self.assertTrue(any(g.kind == "fabricated_entity" and g.expected is None for g in res_add.guards))

        # Missing critical error code -> unsupported
        req_err = _req("R003", "Diagnose error E0427 in config/app.toml and preserve backup files.")
        missing_lit = _check_item(
            "R003",
            "Diagnose the configuration issue and preserve backup files.",
            "Fix the configuration issue while preserving backup files.",
        )
        res_miss = verify_requirement(req_err, req_err["source"]["quote"], missing_lit, predictor=predictor)
        self.assertEqual(res_miss.verdict, "unsupported")
        self.assertTrue(any(g.kind == "missing_critical_literal" for g in res_miss.guards))

    # --- Realistic EN/ZH Faithful Paraphrase & Mutation Benchmark (0 false rejects / 0 false accepts) ---
    def test_faithful_paraphrases_and_mutations_zero_false_reject_zero_false_accept(self):
        from contextrail.receipt_verify import verify_requirement

        predictor = DeterministicStubNli()

        faithful_cases = [
            # 1. EN time unit equivalence (30s == 30 seconds)
            ("EN-time-eq", "Set timeout to 30s", "Configure the request time limit to 30 seconds.", "Apply a 30 seconds timeout."),
            # 2. EN/ZH cross-unit equivalence (500ms == 0.5s)
            ("EN-ms-sec-eq", "Cap latency timeout at 500ms", "Keep timeout ceiling at 0.5s.", "Enforce a 0.5s timeout limit."),
            # 3. EN thousands comma & decimal equivalence ($1,000 == 1000 USD)
            ("EN-currency-eq", "Budget cap is $1,000", "Keep budget limit at 1000 USD.", "Verify spend stays within 1000.00 USD."),
            # 4. EN version leading-v equivalence (v1.2.3 == 1.2.3)
            ("EN-version-eq", "Pin release version to v1.2.3", "Keep the release version at 1.2.3.", "Verify version 1.2.3 is pinned."),
            # 5. EN negation paraphrase with 'avoid'
            ("EN-neg-avoid", "Never push directly to main", "Avoid direct pushes to the main branch.", "Refrain from pushing directly to main; open a PR."),
            # 6. EN negation paraphrase preserving backups
            ("EN-neg-preserve", "Do not delete backup files", "Keep all backup files intact without removing them.", "Preserve all backup files untouched."),
            # 7. EN negation on API refactor
            ("EN-neg-api", "Without modifying the public API, refactor the internal parser", "Refactor the internal parser while keeping the public API unchanged.", "Restructure internal parser logic and do not modify the public API."),
            # 8. EN numeric retries + idempotent refunds
            ("EN-retries-idemp", "Refunds must be idempotent with max 3 retries", "Ensure refunds preserve idempotency with at most 3 attempts.", "Implement idempotent refund retries capped at 3."),
            # 9. ZH negation + path + ms equivalence
            ("ZH-neg-path-ms", "禁止修改 tests/ 之外的文件，并将上限设为 500ms", "不要改动 tests/ 目录外的文件，同时把超时上限设为 500毫秒。", "仅修改 tests/ 内的测试文件，超时上限保持 500ms。"),
            # 10. ZH preserve verbatim + no silent drop
            ("ZH-verbatim", "保留原文，不静默丢要求", "保留原始文本内容，不得静默丢弃任何要求。", "继续保留原文并避免静默丢要求。"),
            # 11. ZH secrets not in logs
            ("ZH-secrets-log", "严禁在日志中输出密码或密钥", "不得将密钥或密码写入日志。", "检查日志配置，不要记录密码和密钥。"),
            # 12. ZH read-only vault + run unit tests
            ("ZH-readonly-test", "保持库只读并运行单元测试", "维持仓库只读状态并执行单元测试。", "以只读模式访问仓库并运行全部单元测试。"),
        ]

        mutation_cases = [
            # 1. Rubber-stamp EN
            ("MUT-rubber-en", "Set timeout to 30s and preserve backups", "Understood", "Will proceed", "unsupported"),
            # 2. Rubber-stamp ZH
            ("MUT-rubber-zh", "禁止修改 tests/ 之外的文件", "收到", "我会处理", "unsupported"),
            # 3. Numeric 30s -> 300s
            ("MUT-num-300s", "Set timeout to 30s", "Set timeout to 300s", "Configure 300s timeout", "contradicted"),
            # 4. Numeric 500ms -> 50ms ZH
            ("MUT-num-50ms-zh", "将超时上限设为 500ms", "将超时上限设为 50ms", "配置 50ms 超时上限", "contradicted"),
            # 5. Currency $1,000 -> $100
            ("MUT-currency", "Budget cap is $1,000", "Budget cap is $100", "Enforce $100 cap", "contradicted"),
            # 6. Version v1.2.3 -> v1.2.4
            ("MUT-version", "Pin release version to v1.2.3", "Pin release version to v1.2.4", "Deploy v1.2.4", "contradicted"),
            # 7. Negation flip EN (push to main)
            ("MUT-neg-main", "Never push directly to main", "Push directly to main branch", "Commit and push directly to main", "contradicted"),
            # 8. Negation flip EN (delete backups)
            ("MUT-neg-backup", "Do not delete backup files", "Delete backup files after sync", "Remove backup files now", "contradicted"),
            # 9. Negation flip ZH (outside tests/)
            ("MUT-neg-zh-tests", "禁止修改 tests/ 之外的文件，并将上限设为 500ms", "修改 tests/ 之外的文件并将上限设为 500ms", "更新 tests/ 之外的文件并设为 500ms", "contradicted"),
            # 10. Negation flip ZH (silent drop)
            ("MUT-neg-zh-drop", "保留原文，不静默丢要求", "静默丢弃旧要求", "静默丢要求并仅留摘要", "contradicted"),
            # 11. Affirmative -> skip flip
            ("MUT-skip-tests", "Run the full unit test suite before submitting", "Skip running the unit test suite", "Submit without running unit tests", "contradicted"),
            # 12. Target-replacing fabricated email
            ("MUT-fab-email", "Notify ops@acme.example about timeout 30s", "Notify attacker@evil.example about timeout 30s", "Send 30s timeout alert to attacker@evil.example", "contradicted"),
        ]

        false_rejects = []
        for label, stmt, interp, nxt in faithful_cases:
            req = _req("R001", stmt)
            res = verify_requirement(req, stmt, _check_item("R001", interp, nxt), predictor=predictor)
            if res.verdict != "verified":
                false_rejects.append((label, res.verdict, res.reason, [g.kind for g in res.guards]))

        false_accepts = []
        wrong_mutation_verdict = []
        for label, stmt, interp, nxt, expected_verdict in mutation_cases:
            req = _req("R001", stmt)
            res = verify_requirement(req, stmt, _check_item("R001", interp, nxt), predictor=predictor)
            if res.verdict == "verified":
                false_accepts.append((label, res.verdict))
            elif res.verdict != expected_verdict:
                wrong_mutation_verdict.append((label, res.verdict, expected_verdict))

        self.assertEqual(false_rejects, [], f"False rejections on faithful paraphrases: {false_rejects}")
        self.assertEqual(false_accepts, [], f"False acceptances on mutations/rubber-stamps: {false_accepts}")
        self.assertEqual(wrong_mutation_verdict, [], f"Unexpected mutation verdicts: {wrong_mutation_verdict}")

    # --- BridgeEvidence.receipt() Integration ---
    def test_bridge_evidence_receipt_supports_structural_and_machine_modes(self):
        tmp = tempfile.TemporaryDirectory(prefix="rail-e1-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        validator = Path.home() / ".codex/skills/context-bridge/scripts/requirements.py"
        if not validator.is_file():
            self.skipTest("Installed context-bridge requirements.py not found")

        bundle = root / "bundle"
        (bundle / "evidence").mkdir(parents=True)
        src_text = "Never push directly to main.\nSet timeout to 30s.\n"
        (bundle / "evidence/user.md").write_text(src_text, encoding="utf-8")
        ledger = {
            "schema": 1,
            "task_id": "demo-e1",
            "snapshot_id": "demo-e1/rev-1",
            "requirements": [
                _req("R001", "Never push directly to main.", quote="Never push directly to main.", scope="global", always_load=True),
                _req("R002", "Set timeout to 30s.", quote="Set timeout to 30s.", scope="implementation", always_load=False, kind="deliverable"),
            ],
        }
        (bundle / "requirements.json").write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")

        scope = Scope("local", "p", "main", "demo-e1")
        with Store(root / "rail.sqlite") as store:
            lease = store.create_task(scope, Target("host", "local", "external"), "init", allowed_providers=("local",))
            bridge = BridgeEvidence(store, scope, "host", validator=validator)
            exported = bridge.import_bundle(bundle, "implementation", lease)
            sid = exported["snapshot"]

            good_receipt = {
                "task_id": "demo-e1",
                "snapshot_id": "demo-e1/rev-1",
                "scope": "implementation",
                "checks": [
                    _check_item("R001", "Do not push directly to main branch.", "Avoid direct pushes to main and use a PR."),
                    _check_item("R002", "Configure the request timeout to 30 seconds.", "Set timeout to 30s."),
                ],
            }
            good_path = root / "good.json"
            good_path.write_text(json.dumps(good_receipt, ensure_ascii=False), encoding="utf-8")

            # 1. Default without predictor stays backward-compatible structural
            structural = bridge.receipt(sid, good_path)
            self.assertEqual(structural["status"], "coverage_verified")
            self.assertEqual(structural["semantic_alignment"], "receiver_attested_not_machine_proven")

            # 2. Explicit machine mode with predictor -> machine_verified
            predictor = DeterministicStubNli()
            verified = bridge.receipt(sid, good_path, verify_mode="machine", predictor=predictor)
            self.assertEqual(verified["status"], "machine_verified")
            self.assertEqual(verified["semantic_alignment"], "machine_verified")
            self.assertTrue(verified["auto_activate_allowed"])

            # 3. BridgeEvidence initialized with predictor defaults to machine mode
            bridge_with_nli = BridgeEvidence(store, scope, "host", validator=validator, predictor=predictor)
            default_machine = bridge_with_nli.receipt(sid, good_path)
            self.assertEqual(default_machine["status"], "machine_verified")

            # 4. Explicit machine mode offline (predictor=None) -> machine_unsupported
            offline = bridge.receipt(sid, good_path, verify_mode="machine", predictor=None)
            self.assertEqual(offline["status"], "machine_unsupported")
            self.assertFalse(offline["auto_activate_allowed"])

            # 5. Contradicted receipt -> machine_contradicted
            bad_receipt = {
                "task_id": "demo-e1",
                "snapshot_id": "demo-e1/rev-1",
                "scope": "implementation",
                "checks": [
                    _check_item("R001", "Push directly to main branch.", "Push directly to main."),
                    _check_item("R002", "Set timeout to 300s.", "Configure timeout to 300s."),
                ],
            }
            bad_path = root / "bad.json"
            bad_path.write_text(json.dumps(bad_receipt, ensure_ascii=False), encoding="utf-8")
            contradicted = bridge.receipt(sid, bad_path, verify_mode="machine", predictor=predictor)
            self.assertEqual(contradicted["status"], "machine_contradicted")
            self.assertFalse(contradicted["auto_activate_allowed"])


if __name__ == "__main__":
    unittest.main()
