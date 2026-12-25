"""Read-only browsing of original workspace Bridge bundles; no task takeover."""
from hashlib import sha256
import json
import os
from pathlib import Path

from .bridge import _inside, _read, _json, MAX_LEDGER
from .errors import AccessDenied, IntegrityError, InvalidRequest, Unavailable
from .sanitization import sanitize_capture, CaptureError


_SIGNATURE_CANDIDATES = ("bundle.hmac.json", "manifest.hmac.json", "signature.hmac.json")


class BridgePanel:
    def __init__(self, workspace, *, hmac_key=None, hmac_key_path=None):
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / '.context-rail/bridge'
        self.hmac_key = hmac_key
        self.hmac_key_path = Path(hmac_key_path).resolve() if hmac_key_path is not None else None
        if not self.root.resolve().is_relative_to(self.workspace):
            raise AccessDenied('Bridge library must stay inside its workspace.')

    def bundle(self, selected):
        root = _inside(self.root, selected)
        if not root.is_dir():
            raise Unavailable('Selected Bridge version is no longer available.')
        value = _json(_read(_inside(root, 'requirements.json'), MAX_LEDGER))
        if (not isinstance(value, dict) or value.get('schema') != 1
                or not isinstance(value.get('requirements'), list)
                or not all(isinstance(value.get(k), str) for k in ('task_id', 'snapshot_id'))):
            raise InvalidRequest('This file is not a supported Bridge requirement ledger.')
        rows = value['requirements']
        if (len(rows) > 1000
                or any(not isinstance(r, dict) or not isinstance(r.get('source'), dict)
                       or not isinstance(r.get('statement'), str) or not isinstance(r.get('evidence'), list)
                       for r in rows)):
            raise InvalidRequest('Bridge requirement rows exceed the viewing bound or are invalid.')
        return root, value

    def _signature_location(self, root: Path):
        for candidate in _SIGNATURE_CANDIDATES:
            try:
                path = _inside(root, candidate)
            except (AccessDenied, InvalidRequest):
                continue
            if path.is_file():
                return candidate, path
        try:
            manifest_path = _inside(root, 'manifest.json')
            if manifest_path.is_file():
                doc = _json(_read(manifest_path, MAX_LEDGER))
                if isinstance(doc, dict) and isinstance(doc.get('signature'), dict):
                    return 'manifest.json', manifest_path
        except (OSError, AccessDenied, InvalidRequest):
            pass
        return None, None

    def detail(self, selected):
        root, value = self.bundle(selected)
        rows = value['requirements']
        active = [r for r in rows if r.get('status') == 'active']
        files = {'requirements.json'}
        for row in rows:
            files.update(n for n in (row['source'].get('path'), *row['evidence']) if isinstance(n, str))
        for name in ('START.md', 'STATE.md', 'state.md', 'todo.md'):
            if (root / name).is_file():
                files.add(name)
        sig_rel, _ = self._signature_location(root)
        result = {
            'id': selected,
            'task_id': value['task_id'],
            'snapshot_id': value['snapshot_id'],
            'goals': [r['statement'] for r in active if r.get('kind') == 'goal'],
            'active_count': len(active),
            'superseded_count': len(rows) - len(active),
            'requirements': rows,
            'files': sorted(files),
            'bundle_path': str(root),
            'workspace': str(self.workspace),
            'authority': 'saved_history_not_current_instructions',
            'validation': 'not_run_read_only_view',
            'resume_intent': value.get('resume_intent'),
            'hmac_signed': sig_rel is not None,
            'signature_file': sig_rel,
        }
        try:
            return sanitize_capture(result, 'evidence').value
        except CaptureError:
            raise InvalidRequest('Selected Bridge view exceeds the processed-text limit.') from None

    def listing(self):
        items = []
        errors = []
        visited = 0
        truncated = False
        for directory, dirs, files in os.walk(self.root, followlinks=False):
            visited += 1
            dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink())
            if visited > 3000 or len(items) + len(errors) >= 500:
                truncated = True
                break
            if 'requirements.json' not in files:
                continue
            selected = Path(directory).relative_to(self.root).as_posix()
            try:
                _, value = self.bundle(selected)
                active = [r for r in value['requirements'] if r.get('status') == 'active']
                item = {
                    'id': selected,
                    'task_id': value['task_id'],
                    'snapshot_id': value['snapshot_id'],
                    'active_count': len(active),
                    'requirement_count': len(value['requirements']),
                    'goal': '\n'.join(r['statement'] for r in active if r.get('kind') == 'goal')[:600],
                }
                items.append(sanitize_capture(item, 'evidence').value)
            except (OSError, ValueError, InvalidRequest, AccessDenied, Unavailable):
                errors.append({'id': selected, 'reason': '交接账本当前不可读或格式不支持'})
        return {
            'items': items,
            'errors': errors,
            'truncated': truncated,
            'workspace': str(self.workspace),
            'library': str(self.root),
            'scope': 'workspace_bridge_bundles_only',
            'authority': 'saved_history_not_current_instructions',
        }

    def source(self, selected, name):
        root, _ = self.bundle(selected)
        detail = self.detail(selected)
        if not isinstance(name, str) or name not in detail['files']:
            raise AccessDenied('Read only files declared by this Bridge version.')
        path = _inside(root, name)
        with path.open('rb') as stream:
            raw = stream.read(65537)
        text = raw[:65536].decode('utf-8', 'replace')
        try:
            text = sanitize_capture(text, 'document').value
        except CaptureError:
            raise InvalidRequest('Source cannot be displayed within the processed-text limit.') from None
        return {
            'bundle': selected,
            'file': name,
            'text': text,
            'truncated': len(raw) > 65536,
            'limit_bytes': 65536,
            'projection': 'redacted_visible_text',
            'authority': 'saved_history_not_current_instructions',
        }

    def verify_receipt(self, selected, receipt_payload, *, scope=None, predictor=None):
        """Run E1 machine receipt verification against the selected bundle's ledger."""
        from .receipt_verify import verify_receipt as run_e1_verify

        root, ledger = self.bundle(selected)
        if not isinstance(receipt_payload, dict):
            raise InvalidRequest('Receipt payload must be a JSON object.')
        if scope is not None:
            if not isinstance(scope, str) or not scope.strip() or len(scope) > 128:
                raise InvalidRequest('Receipt verification scope must be a short nonempty string.')
            effective_scope = scope.strip()
        elif isinstance(receipt_payload.get('scope'), str) and receipt_payload['scope'].strip():
            effective_scope = receipt_payload['scope'].strip()
        else:
            active_rows = [r for r in ledger['requirements'] if r.get('status') == 'active']
            if any(r.get('always_load') or r.get('scope') == 'global' for r in active_rows):
                effective_scope = 'global'
            else:
                distinct_scopes = [
                    r['scope'] for r in active_rows
                    if isinstance(r.get('scope'), str) and r['scope'].strip()
                ]
                effective_scope = distinct_scopes[0] if len(set(distinct_scopes)) == 1 else 'global'

        sources = {}
        seen_paths = set()
        for row in ledger['requirements']:
            if row.get('status') != 'active':
                continue
            src_name = (row.get('source') or {}).get('path')
            if not isinstance(src_name, str) or src_name in seen_paths:
                continue
            seen_paths.add(src_name)
            try:
                src_path = _inside(root, src_name)
                if not src_path.is_file():
                    continue
                raw = _read(src_path, min(MAX_LEDGER, 262144))
                text = raw.decode('utf-8', 'replace')
                sources[src_name] = sanitize_capture(text, 'document').value
            except (OSError, AccessDenied, InvalidRequest, CaptureError):
                continue

        report = run_e1_verify(
            ledger,
            effective_scope,
            receipt_payload,
            sources=sources,
            predictor=predictor,
        )
        return {
            **report,
            'bundle': selected,
            'authority': 'machine_verification_distinct_from_receiver_attested',
        }

    def verify_hmac(self, selected, *, expected_epoch=None):
        """Check and verify S7 HMAC-SHA256 bundle signature; fail closed on tamper or missing key."""
        from .bundle_integrity import SIGNATURE_SCHEMA, load_or_create_hmac_key, verify_bundle

        root, ledger = self.bundle(selected)
        if expected_epoch is not None and (type(expected_epoch) is not int or expected_epoch < 0):
            raise InvalidRequest('expected_epoch must be a non-negative integer.')

        sig_rel, sig_path = self._signature_location(root)
        if sig_path is None:
            return {
                'bundle': selected,
                'task_id': ledger['task_id'],
                'snapshot_id': ledger['snapshot_id'],
                'signed': False,
                'verified': None,
                'status': 'unsigned_legacy_bundle',
                'reason': 'No HMAC signature file (bundle.hmac.json) found; legacy unsigned bundle.',
                'signature_file': None,
            }

        try:
            sig_doc = _json(_read(sig_path, MAX_LEDGER))
        except (OSError, InvalidRequest):
            return {
                'bundle': selected,
                'task_id': ledger['task_id'],
                'snapshot_id': ledger['snapshot_id'],
                'signed': True,
                'verified': False,
                'status': 'verification_failed',
                'signature_file': sig_rel,
                'error': 'Malformed or unreadable bundle signature file.',
            }

        if isinstance(sig_doc, dict) and sig_doc.get('schema') == SIGNATURE_SCHEMA:
            signature = sig_doc
        elif isinstance(sig_doc, dict) and isinstance(sig_doc.get('signature'), dict):
            signature = sig_doc['signature']
        else:
            return {
                'bundle': selected,
                'task_id': ledger['task_id'],
                'snapshot_id': ledger['snapshot_id'],
                'signed': True,
                'verified': False,
                'status': 'verification_failed',
                'signature_file': sig_rel,
                'error': 'Unsupported or malformed bundle signature payload.',
            }

        try:
            manifest_file = sig_doc.get('manifest_file') if isinstance(sig_doc, dict) else None
            if isinstance(manifest_file, str):
                manifest_bytes = _read(_inside(root, manifest_file), MAX_LEDGER)
            else:
                req_bytes = _read(_inside(root, 'requirements.json'), MAX_LEDGER)
                manifest_candidate = root / 'manifest.json'
                if (manifest_candidate.is_file()
                        and sha256(req_bytes).hexdigest() != signature.get('bundle_manifest_sha256')
                        and sig_rel != 'manifest.json'):
                    manifest_bytes = _read(_inside(root, 'manifest.json'), MAX_LEDGER)
                else:
                    manifest_bytes = req_bytes
        except (OSError, AccessDenied, InvalidRequest) as exc:
            return {
                'bundle': selected,
                'task_id': ledger['task_id'],
                'snapshot_id': ledger['snapshot_id'],
                'signed': True,
                'verified': False,
                'status': 'verification_failed',
                'signature_file': sig_rel,
                'error': str(exc),
            }

        receipt_bytes = None
        if signature.get('receipt_sha256') is not None:
            receipt_name = sig_doc.get('receipt_file') if isinstance(sig_doc, dict) and isinstance(sig_doc.get('receipt_file'), str) else 'receipt.json'
            try:
                receipt_path = _inside(root, receipt_name)
                if receipt_path.is_file():
                    receipt_bytes = _read(receipt_path, MAX_LEDGER)
            except (OSError, AccessDenied, InvalidRequest):
                receipt_bytes = None

        if self.hmac_key is not None:
            key_bytes = self.hmac_key
        else:
            candidate = self.hmac_key_path or (self.workspace / '.context-rail' / 'bundle-hmac.key').resolve()
            if not candidate.is_file():
                return {
                    'bundle': selected,
                    'task_id': ledger['task_id'],
                    'snapshot_id': ledger['snapshot_id'],
                    'signed': True,
                    'verified': False,
                    'status': 'key_unavailable',
                    'signature_file': sig_rel,
                    'error': 'Bundle contains an HMAC signature, but no local HMAC key was found to verify it.',
                }
            try:
                key_bytes = load_or_create_hmac_key(key_path=candidate)
            except (IntegrityError, InvalidRequest, OSError) as exc:
                return {
                    'bundle': selected,
                    'task_id': ledger['task_id'],
                    'snapshot_id': ledger['snapshot_id'],
                    'signed': True,
                    'verified': False,
                    'status': 'key_unavailable',
                    'signature_file': sig_rel,
                    'error': str(exc),
                }

        result = verify_bundle(
            manifest_bytes,
            signature,
            receipt_bytes=receipt_bytes,
            key=key_bytes,
            expected_epoch=expected_epoch,
            expected_task_id=ledger['task_id'],
            expected_snapshot_id=ledger['snapshot_id'],
            raise_on_error=False,
        )
        ok = bool(result.get('verified'))
        return {
            'bundle': selected,
            'task_id': ledger['task_id'],
            'snapshot_id': ledger['snapshot_id'],
            'signed': True,
            'verified': ok,
            'status': 'verified' if ok else 'verification_failed',
            'signature_file': sig_rel,
            'algorithm': result.get('algorithm') or signature.get('algorithm'),
            'epoch': result.get('epoch') if ok else signature.get('epoch'),
            'bundle_manifest_sha256': result.get('bundle_manifest_sha256'),
            'receipt_sha256': result.get('receipt_sha256'),
            'error': result.get('error'),
        }
