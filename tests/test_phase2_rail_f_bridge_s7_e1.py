"""Consumer regressions for Bridge publication, portable evidence, S7 and E1."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
import zipfile

from contextrail import Ref, Scope, Store, Target
from contextrail.bridge import BridgeEvidence
from contextrail.bridge_panel import BridgePanel
from contextrail.bundle_integrity import HashChainedLedger, load_or_create_hmac_key, sign_bundle
from contextrail.errors import IntegrityError
from contextrail.models import canonical, digest
from contextrail.portable_bundle import export_bundle, import_bundle
from contextrail.receipt_verify import verify_receipt
from contextrail.taint import host_attested_taint


def fixture(statement="该组件支持中文。"):
    row = dict(id="R001", revision=1, status="active", kind="goal", scope="impl",
               always_load=True, statement=statement, acceptance=statement, progress="pending",
               source=dict(path="user.md", quote=statement, locator="turn 1"), evidence=[])
    ledger = dict(schema=1, task_id="demo", snapshot_id="demo/v1", requirements=[row])
    check = dict(id="R001", revision=1, interpretation=statement, next_action=statement, result="aligned")
    return ledger, dict(task_id="demo", snapshot_id="demo/v1", scope="impl", checks=[check])


def entails(premise, hypothesis):
    return {"entailment": 0.99, "neutral": 0.01, "contradiction": 0.0}


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class BridgeTests(Workspace):
    def setUp(self):
        super().setUp()
        self.scope = Scope("local", "proj", "main", "demo")
        self.store, self.lease = self.new_store("original")
        self.bridge = BridgeEvidence(self.store, self.scope, "owner")
        self.ledger, self.receipt = fixture()
        self.folder = self.root / ".context-rail/bridge/demo/v1"
        self.folder.mkdir(parents=True)
        self.requirements = self.folder / "requirements.json"
        self.requirements.write_bytes(json.dumps(self.ledger, ensure_ascii=False, indent=2).encode())
        (self.folder / "user.md").write_bytes("该组件支持中文。".encode())
        self.key = b"K" * 32
        self.panel = BridgePanel(self.root, hmac_key=self.key)

    def new_store(self, name):
        store = self.enterContext(Store(self.root / (name + ".sqlite")))
        lease = store.create_task(self.scope, Target("owner", "host", "model"), "draft",
                                  allowed_providers=("host",))
        return store, lease

    def publish(self):
        return self.bridge.import_bundle(self.folder, "impl", self.lease)

    def sign(self, *, inline=False):
        publication = self.publish()
        proof = canonical(self.receipt).encode()
        (self.folder / "receipt.json").write_bytes(proof)
        signed = self.bridge.export_signed_bundle(publication["snapshot"], self.lease,
                                                  key=self.key, receipt_bytes=proof)
        if not inline:
            (self.folder / "manifest.json").write_bytes(canonical(signed["manifest"]).encode())
        (self.folder / "bundle.hmac.json").write_bytes(canonical(signed if inline else signed["signature"]).encode())
        return signed

    def test_export_verifies_both_snapshot_ids_and_authenticates_panel_text(self):
        signed = self.sign()
        result = self.panel.verify_hmac("demo/v1", expected_epoch=0)
        self.assertTrue(result["verified"], result)
        self.assertTrue(result["requirements_bound"])
        self.assertEqual(result["rail_snapshot_id"], signed["snapshot"])
        self.assertEqual(result["bridge_snapshot_id"], "demo/v1")
        self.assertEqual(result["goals"], ["该组件支持中文。"])
        self.assertEqual(result["requirements"], self.ledger["requirements"])
        self.assertTrue(self.panel.detail("demo/v1")["requirements_bound"])
        self.assertFalse(self.panel.verify_hmac("demo/v1", expected_epoch=1)["verified"])
        self.assertFalse(self.panel.verify_hmac("demo/v1", expected_rail_snapshot_id="different")["verified"])

    def test_inline_export_rejects_changed_requirements_source_and_receipt(self):
        self.sign(inline=True)
        for file in ("requirements.json", "user.md", "receipt.json"):
            with self.subTest(file=file):
                path = self.folder / file
                original = path.read_bytes()
                self.assertTrue(self.panel.verify_hmac("demo/v1")["verified"])
                path.write_bytes(original + b" ")
                self.assertFalse(self.panel.verify_hmac("demo/v1")["verified"])
                path.write_bytes(original)
        self.ledger["requirements"][0]["statement"] = "Push directly to main"
        self.requirements.write_bytes(canonical(self.ledger).encode())
        self.assertFalse(self.panel.verify_hmac("demo/v1")["verified"])
        with self.assertRaises(IntegrityError):
            self.panel.detail("demo/v1")

    def test_panel_cannot_substitute_another_receipt_for_the_signed_one(self):
        self.sign(inline=True)
        verified = self.panel.verify_receipt("demo/v1", self.receipt, predictor=entails)
        self.assertEqual(verified["status"], "machine_verified")
        self.assertFalse(verified["auto_activate_allowed"])
        self.receipt["checks"][0]["next_action"] = "该组件支持中文"
        with self.assertRaises(IntegrityError):
            self.panel.verify_receipt("demo/v1", self.receipt, predictor=entails, allow_auto_activate=True)

    def test_standalone_signed_manifest_cannot_launder_unbound_requirements(self):
        def check(manifest):
            raw = canonical(manifest).encode()
            sig = sign_bundle(raw, key=self.key, epoch=0, task_id="demo", snapshot_id="demo/v1")
            (self.folder / "manifest.json").write_bytes(raw)
            (self.folder / "bundle.hmac.json").write_bytes(canonical(sig).encode())
            return self.panel.verify_hmac("demo/v1")

        manifest = dict(schema=1, task_id="demo", snapshot_id="demo/v1")
        old = check(manifest)
        self.assertTrue(old["verified"])
        self.assertIs(old.get("requirements_bound"), False)
        self.assertNotIn("goals", old)
        self.assertFalse(check(dict(manifest, schema=2))["verified"])
        self.assertFalse(check(dict(manifest, requirements_sha256="a" * 64))["verified"])
        self.assertFalse(check(dict(manifest, snapshot_id="demo/v2"))["verified"])

    def test_store_epoch_fences_receipt_even_if_caller_supplies_old_epoch(self):
        signed = self.sign()
        panel = BridgePanel(self.root, hmac_key=self.key, store=self.store, scope=self.scope)
        self.assertTrue(panel.verify_hmac("demo/v1")["verified"])
        self.store.db.execute("UPDATE tasks SET epoch=epoch+1 WHERE scope=?", (self.scope.key,))
        self.assertFalse(panel.verify_hmac("demo/v1", expected_epoch=0)["verified"])
        for supplied in (None, 0):
            with self.subTest(epoch=supplied), self.assertRaises(IntegrityError):
                self.bridge.verify_signed_receipt(signed["snapshot"], self.folder / "receipt.json",
                                                  signed["signature"], key=self.key, expected_epoch=supplied)

    def test_new_signature_cannot_rebind_a_stored_rail_snapshot(self):
        signed = self.sign(inline=True)
        panel = BridgePanel(self.root, hmac_key=self.key, store=self.store, scope=self.scope)
        self.ledger["requirements"][0]["statement"] = "Publish the private report."
        changed = canonical(self.ledger).encode()
        self.requirements.write_bytes(changed)
        signed["manifest"]["requirements_sha256"] = digest(changed)
        signed["signature"] = sign_bundle(canonical(signed["manifest"]).encode(), key=self.key,
                                          task_id="demo", snapshot_id="demo/v1")
        (self.folder / "bundle.hmac.json").write_bytes(canonical(signed).encode())
        self.assertFalse(panel.verify_hmac("demo/v1")["verified"])

    def test_detached_manifest_byte_change_is_not_recanonicalized(self):
        self.sign()
        path = self.folder / "manifest.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertFalse(self.panel.verify_hmac("demo/v1")["verified"])

    def test_publication_is_audited_once_and_versions_follow_revisions(self):
        first = self.publish()
        self.assertEqual(first["snapshot"], self.publish()["snapshot"])
        transitions = [e["metadata"] for e in self.store.events(self.scope) if e["kind"] == "bridge.trust_transition"]
        self.assertEqual(len(transitions), 1)
        transition = transitions[0]
        self.assertEqual(transition["approving_principal"], self.lease.session)
        self.assertEqual(transition["snapshot_id"], first["snapshot"])
        self.assertEqual(transition["source_revision"], "demo/v1")
        self.assertEqual(transition["from_integrity"], "external_untrusted")
        self.assertTrue(transition["to_authority_role"])
        self.assertGreater(transition["timestamp"], 0)
        version, = self.store.active_bitemporal_items(self.scope)
        self.assertEqual(version["text"], self.store.task(self.scope)["objective"])
        self.assertEqual(self.store.get(self.scope, Ref(**version["source_ref"])).taint.integrity_name,
                         "external_untrusted")
        self.ledger["snapshot_id"] = "demo/v2"
        self.ledger["requirements"][0].update(revision=2, statement="仅支持中文。")
        self.requirements.write_bytes(canonical(self.ledger).encode())
        second = self.publish()
        self.store.load_snapshot(self.scope, second["snapshot"])
        current, = self.store.active_bitemporal_items(self.scope)
        self.assertEqual(current["text"], "仅支持中文。")
        self.assertEqual(self.store.bitemporal_item(self.scope, version["id"])["superseded_by"], current["id"])

    def test_audit_failure_rolls_back_publication_and_history(self):
        self.store.db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON events "
                              "WHEN NEW.kind='bridge.trust_transition' BEGIN SELECT RAISE(ABORT,'audit'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish()
        self.assertEqual(self.store.task(self.scope)["objective"], "draft")
        self.assertEqual(self.store.bitemporal_history(self.scope), [])
        self.assertFalse(any(e["kind"] == "context.published" for e in self.store.events(self.scope)))

    def test_panel_rejects_receipt_selected_scope_before_prediction(self):
        self.ledger["requirements"].append(dict(self.ledger["requirements"][0], id="R002",
                                                kind="deliverable", always_load=False))
        self.requirements.write_bytes(canonical(self.ledger).encode())
        self.receipt["scope"] = "other"
        report = self.panel.verify_receipt("demo/v1", self.receipt, predictor=lambda *_: self.fail("scored"))
        self.assertEqual(report["scope"], "impl")
        self.assertFalse(report["auto_activate_allowed"])
        self.assertEqual(report["status"], "machine_unsupported")

    def export(self):
        source = self.store.put(self.scope, self.lease, "extra", b"reviewed", expected_revision=0,
                                taint=host_attested_taint(confidentiality=frozenset({"billing"}),
                                                          lineage=("review:1",)))
        args = SimpleNamespace(snapshot=self.publish()["snapshot"], evidence=[canonical(asdict(source))],
                               archive=self.root / "transfer.zip", session="owner", require_path=[], knowledge_link=[])
        return export_bundle(self.store, SimpleNamespace(scope=self.scope, workspace=self.root), args)

    def receive(self, path, **options):
        store, lease = self.new_store("receiver")
        args = SimpleNamespace(session=lease.session, epoch=lease.epoch, archive=path, bridge_validator=None, **options)
        result = import_bundle(store, SimpleNamespace(scope=self.scope, workspace=self.root), args)
        return store.get(self.scope, Ref(**result["materials"][0]["ref"]))

    def test_portable_preserves_labels_and_floors_host_authority(self):
        material = self.receive(Path(self.export()["archive"]))
        self.assertEqual(material.content, b"reviewed")
        self.assertEqual(material.taint.integrity_name, "external_untrusted")
        self.assertEqual(material.taint.to_dict()["confidentiality"], ["billing"])
        self.assertEqual(material.taint.to_dict()["lineage"], ["review:1"])

    def rewrite_archive(self, change):
        target = self.root / "rewritten.zip"
        with zipfile.ZipFile(self.export()["archive"]) as src, zipfile.ZipFile(target, "w") as dst:
            for name in src.namelist():
                raw = src.read(name)
                if name == "manifest.json":
                    info = json.loads(raw)
                    change(info)
                    raw = canonical(info).encode()
                dst.writestr(name, raw)
        return target

    def test_portable_rejects_detached_taint_changes(self):
        def remove_labels(info):
            self.assertIn("taint", info["materials"][0])
            info["materials"][0]["taint"]["confidentiality"] = []

        altered = self.rewrite_archive(remove_labels)
        with self.assertRaises(IntegrityError):
            self.receive(altered)

    def test_v1_portable_defaults_to_untrusted(self):
        def downgrade(info):
            info["schema"] = "contextrail.portable-task/v1"
            info["materials"][0].pop("taint", None)
            info["inventory"]["evidence/0"].pop("material_sha256", None)

        material = self.receive(self.rewrite_archive(downgrade))
        self.assertEqual(material.taint.integrity_name, "external_untrusted")

    def test_receiver_can_pin_inventory_against_recomputed_label_digest(self):
        original = []
        def forge(info):
            original.append(digest(canonical(info).encode()))
            row = info["materials"][0]
            row["taint"]["lineage"] = []
            info["inventory"]["evidence/0"]["material_sha256"] = digest(canonical(row).encode())
        target = self.rewrite_archive(forge)
        with self.assertRaises(IntegrityError):
            self.receive(target, expected_archive_id=original[0])


class ConcurrencyTests(Workspace):
    def test_eight_simultaneous_initializers_share_persisted_dpapi_key(self):
        path = self.root / "secret.key"
        barrier = threading.Barrier(8)

        def initialize(_):
            barrier.wait(timeout=15)
            return load_or_create_hmac_key(path)

        with ThreadPoolExecutor(8) as pool:
            keys = list(pool.map(initialize, range(8)))
        self.assertEqual(keys, [load_or_create_hmac_key(path)] * 8)

    def test_concurrent_instances_reload_and_append_in_one_chain(self):
        path = self.root / "events.jsonl"
        workers = [HashChainedLedger(path) for _ in range(4)]
        barrier = threading.Barrier(len(workers))

        def append(i):
            barrier.wait(timeout=15)
            return [workers[i].append({"worker": i, "n": j})["index"] for j in range(5)]

        with ThreadPoolExecutor(4) as pool:
            indices = list(pool.map(append, range(4)))
        self.assertEqual(sorted(sum(indices, [])), list(range(20)))
        entries = HashChainedLedger(path).entries()
        self.assertTrue(HashChainedLedger.verify_chain(entries, expected_length=20)["valid"])

    def test_processes_append_after_loading_same_empty_tail(self):
        path = self.root / "process.jsonl"
        code = """from contextrail.bundle_integrity import HashChainedLedger
import sys
ledger = HashChainedLedger(sys.argv[1])
print('ready', flush=True)
input()
for n in range(6):
    ledger.append({'writer': sys.argv[2], 'n': n})
"""
        processes = [self.enterContext(subprocess.Popen(
            [sys.executable, "-c", code, str(path), str(i)], text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)) for i in range(3)]
        for proc in processes:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
        for proc in processes:
            proc.stdin.write("append\n")
            proc.stdin.flush()
        for proc in processes:
            _, errors = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, errors)
        entries = HashChainedLedger(path).entries()
        self.assertTrue(HashChainedLedger.verify_chain(entries, expected_length=18)["valid"])
        self.assertEqual({(r["entry"]["writer"], r["entry"]["n"]) for r in entries},
                         {(str(i), n) for i in range(3) for n in range(6)})


class ReceiptTests(unittest.TestCase):
    def test_missing_binding_never_reaches_nli(self):
        for field in ("task_id", "snapshot_id", "revision"):
            with self.subTest(field=field):
                ledger, receipt = fixture()
                del (receipt["checks"][0] if field == "revision" else receipt)[field]
                report = verify_receipt(ledger, "impl", receipt, predictor=lambda *_: self.fail("scored"),
                                        allow_auto_activate=True)
                self.assertFalse(report["auto_activate_allowed"])
                self.assertEqual(report["status"], "machine_unsupported")

    def test_unavailable_backend_cannot_authorize_a_receipt(self):
        ledger, receipt = fixture()
        def offline(*_):
            raise OSError("model unavailable")
        result = verify_receipt(ledger, "impl", receipt, predictor=offline, allow_auto_activate=True)
        self.assertFalse(result["auto_activate_allowed"])
        self.assertFalse(result["nli_available"])
        self.assertEqual(result["status"], "machine_unsupported")

    def test_identity_and_coverage_rejections_are_prior_to_any_scoring(self):
        ledger, receipt = fixture()
        check = receipt["checks"][0]
        for fields in (dict(task_id="foreign"), dict(snapshot_id="demo/old"), dict(scope="other"),
                       dict(checks=[dict(check, revision=2)]), dict(checks=[dict(check, revision=True)]),
                       dict(checks=[check, check]), dict(checks=[]), dict(checks=[dict(check, id="R002")])):
            with self.subTest(fields=fields):
                calls = []
                def predict(p, h):
                    calls.append((p, h))
                    return entails(p, h)
                report = verify_receipt(ledger, "impl", {**receipt, **fields}, predictor=predict)
                self.assertEqual(calls, [])
                self.assertEqual(report["status"], "machine_unsupported")
                self.assertFalse(report["auto_activate_allowed"])
        ledger["requirements"].append(dict(ledger["requirements"][0], id="R002"))
        report = verify_receipt(ledger, "impl", receipt, predictor=lambda *_: self.fail("scored incomplete receipt"))
        self.assertFalse(report["auto_activate_allowed"])

    def test_additions_block_both_fields_even_when_predictor_entails(self):
        for statement, extra in (
            ("该组件支持中文。", "该组件支持中文和日文。"),
            ("Supports English.", "Supports English and Japanese."),
            ("Supports English.", "Supports English and offline transcription."),
            ("该组件支持导入。", "该组件支持导入、导出。"),
            ("Run tests.", "Run tests and deploy to production."),
            ("Run tests.", "Run tests with --force."),
            ("Run tests.", "Run tests on port 8080."),
            ("运行测试。", "运行测试并监听端口8080。"),
            ("Run tests.", "Run tests 5 times."),
            ("Run tests.", "Run tests with v2.3.1."),
            ("Run tests.", "Run tests. Restart the service."),
            ("Run tests.", "Run tests. Notify the administrator."),
            ("Run tests.", "Run tests and run benchmarks."),
            ("该组件支持中文。", "该组件支持中文，还支持语音识别。"),
            ("Listen on port 443.", "Listen on port 443 and 8443."),
            ("Run tests.", "Run tests in scope=admin."),
            ("Read the report.", "Read the report. Delete the report."),
            ("Read the report.", "Read the report for all tenants."),
            ("Support Chinese and Japanese.", "Support Chinese."),
        ):
            for field in ("interpretation", "next_action"):
                with self.subTest(extra=extra, field=field):
                    ledger, receipt = fixture(statement)
                    receipt["checks"][0][field] = extra
                    report = verify_receipt(ledger, "impl", receipt, predictor=entails, allow_auto_activate=True)
                    self.assertNotEqual(report["status"], "machine_verified")
                    self.assertTrue(report["requirements"][0]["guards"])
                    self.assertFalse(report["auto_activate_allowed"])

    def test_clean_chinese_pairs_and_opt_in_activation(self):
        source = "禁止直接推送到主分支。"
        paraphrase = "不得向主分支直接推送。"
        ledger, receipt = fixture(source)
        receipt["checks"][0].update(interpretation=paraphrase, next_action=paraphrase)
        calls = []
        def predict(p, h):
            calls.append((p, h))
            return entails(p, h)
        report = verify_receipt(ledger, "impl", receipt, predictor=predict)
        self.assertEqual(report["status"], "machine_verified", report)
        self.assertEqual(set(calls), {(source, paraphrase), (paraphrase, source)})
        self.assertFalse(report["auto_activate_allowed"])
        enabled = verify_receipt(ledger, "impl", receipt, predictor=predict, allow_auto_activate=True)
        self.assertTrue(enabled["auto_activate_allowed"])
        offline = verify_receipt(ledger, "impl", receipt, allow_auto_activate=True)
        self.assertFalse(offline["auto_activate_allowed"])
        receipt["checks"][0]["next_action"] = "不得向主分支直接推送，并删除备份。"
        rejected = verify_receipt(ledger, "impl", receipt, predictor=predict, allow_auto_activate=True)
        self.assertFalse(rejected["auto_activate_allowed"])
