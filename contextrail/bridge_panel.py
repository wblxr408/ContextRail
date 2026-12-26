"""Read-only browsing of original workspace Bridge bundles; no task takeover."""
from hashlib import sha256
import json
import os
from pathlib import Path

from .bridge import BridgeEvidence, CapturedBundle, SIGNED_SCHEMA, _inside, _read, _json, MAX_LEDGER
from .errors import AccessDenied, IntegrityError, InvalidRequest, RailError, Unavailable
from .models import Ref, canonical
from .sanitization import sanitize_capture, CaptureError


_SIGNATURE_CANDIDATES = ("bundle.hmac.json", "manifest.hmac.json", "signature.hmac.json")


class BridgePanel:
    def __init__(self, workspace, *, hmac_key=None, hmac_key_path=None, store=None, scope=None):
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / '.context-rail/bridge'
        self.hmac_key = hmac_key
        self.hmac_key_path = Path(hmac_key_path).resolve() if hmac_key_path is not None else None
        if (store is None) != (scope is None):
            raise InvalidRequest('Bridge host verification requires both store and scope.')
        self.store, self.scope = store, scope
        if not self.root.resolve().is_relative_to(self.workspace):
            raise AccessDenied('Bridge library must stay inside its workspace.')

    def bundle(self, selected):
        root, value, _ = self._capture(selected)
        return root, value

    def _capture(self, selected):
        root = _inside(self.root, selected)
        if not root.is_dir():
            raise Unavailable('Selected Bridge version is no longer available.')
        raw = _read(_inside(root, 'requirements.json'), MAX_LEDGER)
        value = _json(raw)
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
        return root, value, raw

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
        root, value, raw = self._capture(selected)
        verification = self._verify(selected, root, value, raw)
        if verification['status'] == 'verification_failed':
            raise IntegrityError(verification['error'])
        rows = value['requirements']
        active = [r for r in rows if r.get('status') == 'active']
        files = {'requirements.json'}
        for row in rows:
            files.update(n for n in (row['source'].get('path'), *row['evidence']) if isinstance(n, str))
        for name in ('START.md', 'STATE.md', 'state.md', 'todo.md'):
            if (root / name).is_file():
                files.add(name)
        sig_rel = verification['signature_file']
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
            'requirements_bound': verification['requirements_bound'],
            'manifest_verified': verification['verified'],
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

    def verify_receipt(self, selected, receipt_payload, *, scope=None, predictor=None, allow_auto_activate=False):
        """Run E1 machine receipt verification against the selected bundle's ledger."""
        from .receipt_verify import verify_receipt as run_e1_verify

        root, ledger, raw = self._capture(selected)
        if not isinstance(receipt_payload, dict):
            raise InvalidRequest('Receipt payload must be a JSON object.')
        verification = self._verify(selected, root, ledger, raw, submitted_receipt=receipt_payload)
        if verification['status'] == 'verification_failed':
            raise IntegrityError(verification['error'])
        if verification['signed'] and not verification['requirements_bound']:
            raise IntegrityError('Cannot verify a receipt against unauthenticated signed-bundle requirements.')
        bound_scope = verification.get('bridge_scope')
        if scope is not None:
            if not isinstance(scope, str) or not scope.strip() or len(scope) > 128:
                raise InvalidRequest('Receipt verification scope must be a short nonempty string.')
            effective_scope = scope.strip()
            if bound_scope and effective_scope != bound_scope:
                raise InvalidRequest('Selected scope differs from the signed publication.')
        elif bound_scope:
            effective_scope = bound_scope
        else:
            active_rows = [r for r in ledger['requirements'] if r.get('status') == 'active']
            scopes = {r['scope'] for r in active_rows if isinstance(r.get('scope'), str) and r['scope'].strip()}
            specific = {r['scope'] for r in active_rows if not r.get('always_load') and r.get('scope') in scopes}
            choices = specific or scopes
            if len(choices) != 1:
                raise InvalidRequest('Select a host scope for this multi-scope ledger.')
            effective_scope = next(iter(choices))

        # E1 uses the selected ledger and its exact source quotes. Do not reopen
        # external inputs after checking the signed source digests.
        report = run_e1_verify(
            ledger,
            effective_scope,
            receipt_payload,
            predictor=predictor,
            allow_auto_activate=allow_auto_activate,
        )
        return {
            **report,
            'bundle': selected,
            'authority': 'machine_verification_distinct_from_receiver_attested',
        }

    def verify_hmac(self, selected, *, expected_epoch=None, expected_rail_snapshot_id=None,
                    expected_bridge_snapshot_id=None):
        """Verify the captured display bytes and optionally pin a trusted host identity."""
        if expected_epoch is not None and (type(expected_epoch) is not int or expected_epoch < 0):
            raise InvalidRequest('expected_epoch must be a non-negative integer.')
        return self._verify(selected, *self._capture(selected), expected_epoch=expected_epoch,
                            rail_id=expected_rail_snapshot_id, bridge_id=expected_bridge_snapshot_id)

    def _verify(self, selected, root, ledger, raw, *, expected_epoch=None, rail_id=None, bridge_id=None,
                submitted_receipt=None):
        from .bundle_integrity import _read_key, verify_bundle

        name, path = self._signature_location(root)
        base = dict(bundle=selected, task_id=ledger['task_id'], snapshot_id=ledger['snapshot_id'],
                    signed=path is not None, signature_file=name, verified=False, requirements_bound=False)
        if path is None:
            return {**base, 'verified': None, 'status': 'unsigned_legacy_bundle',
                    'reason': 'No HMAC signature file found.'}

        try:
            key = self.hmac_key
            if key is None:
                # Verification must never provision a key, even if it disappears mid-read.
                key = _read_key(self.hmac_key_path or _inside(self.workspace, '.context-rail/bundle-hmac.key'))
        except (RailError, OSError) as exc:
            return {**base, 'status': 'key_unavailable', 'error': str(exc)}

        try:
            doc = _json(_read(path, MAX_LEDGER))
            if not isinstance(doc, dict) or not isinstance(doc.get('signature', doc), dict):
                raise IntegrityError('Malformed bundle signature.')
            signature = doc.get('signature', doc)
            if 'manifest_file' in doc:
                manifest_bytes = _read(_inside(root, doc['manifest_file']), MAX_LEDGER)
            elif 'manifest' in doc and 'signature' in doc:
                # Embedded exports sign canonical JSON. Detached files sign exact bytes.
                manifest_bytes = canonical(doc['manifest']).encode('utf-8')
            elif signature.get('bundle_manifest_sha256') == sha256(raw).hexdigest():
                manifest_bytes = raw
            elif name != 'manifest.json' and _inside(root, 'manifest.json').is_file():
                manifest_bytes = _read(_inside(root, 'manifest.json'), MAX_LEDGER)
            else:
                manifest_bytes = raw

            proof = None
            if signature.get('receipt_sha256') is not None:
                proof = _read(_inside(root, doc.get('receipt_file', 'receipt.json')), MAX_LEDGER)
            checked = verify_bundle(manifest_bytes, signature, receipt_bytes=proof, key=key,
                                    expected_epoch=expected_epoch, expected_task_id=ledger['task_id'],
                                    expected_snapshot_id=ledger['snapshot_id'])
            if proof is not None and submitted_receipt is not None:
                if canonical(_json(proof)) != canonical(submitted_receipt):
                    raise IntegrityError('Submitted receipt differs from the signed receipt.')
            manifest = _json(manifest_bytes)
            if not isinstance(manifest, dict):
                raise IntegrityError('Malformed signed manifest.')
            for field in ('task_id', 'snapshot_id', 'epoch'):
                if field in manifest and (type(manifest[field]) is not type(checked[field])
                                          or manifest[field] != checked[field]):
                    raise IntegrityError(f'Signed manifest {field} mismatch.')
            if bridge_id is not None and bridge_id != ledger['snapshot_id']:
                raise IntegrityError('Host Bridge snapshot_id mismatch.')
            if manifest.get('bridge_snapshot_id', ledger['snapshot_id']) != ledger['snapshot_id']:
                raise IntegrityError('Signed Bridge snapshot_id mismatch.')
            if rail_id is not None and rail_id != manifest.get('rail_snapshot_id'):
                raise IntegrityError('Host Rail snapshot_id mismatch.')
            if self.store is not None:
                task = self.store.task(self.scope)
                if self.scope.task != ledger['task_id'] or task['epoch'] != checked['epoch']:
                    raise IntegrityError('Host task or epoch mismatch.')

            direct = manifest_bytes == raw
            schema = manifest.get('schema')
            legacy = (type(schema) is int and schema == 1) or (isinstance(schema, str) and schema.endswith('/v1'))
            bound = direct or 'requirements_sha256' in manifest
            if 'requirements_sha256' in manifest and manifest['requirements_sha256'] != sha256(raw).hexdigest():
                raise IntegrityError('Signed requirements SHA-256 mismatch.')
            if not bound and not legacy:
                raise IntegrityError('Signed manifest lacks requirements_sha256.')
            if schema == SIGNED_SCHEMA:
                sid = manifest.get('rail_snapshot_id')
                if not isinstance(sid, str) or not sid.strip() or 'epoch' not in manifest:
                    raise IntegrityError('Missing Rail snapshot or epoch.')
                captured = CapturedBundle.capture(root, raw=raw)
                if any(manifest.get(k) != v for k, v in captured.bindings().items()):
                    raise IntegrityError('Signed Bridge identity or source digest mismatch.')
                if self.store is not None:
                    self._check_store(sid, checked['epoch'], manifest_bytes)
            elif 'rail_snapshot_id' in manifest or rail_id is not None:
                raise IntegrityError('Unsupported Rail signature schema.')
            elif 'source_digests' in manifest:
                if manifest['source_digests'] != CapturedBundle.capture(root, raw=raw).bindings()['source_digests']:
                    raise IntegrityError('Signed source digest mismatch.')

            # Wrapper fields are convenience aliases, never authority for the signed bytes.
            for alias, expected in (('snapshot', manifest.get('rail_snapshot_id')),
                                    ('rail_snapshot_id', manifest.get('rail_snapshot_id')),
                                    ('bridge_snapshot', ledger['snapshot_id']),
                                    ('bridge_snapshot_id', ledger['snapshot_id']),
                                    ('task_id', checked['task_id']), ('epoch', checked['epoch'])):
                if alias in doc and doc[alias] != expected:
                    raise IntegrityError(f'Bundle {alias} mismatch.')
            result = {**base, **checked, 'status': 'verified', 'error': None, 'requirements_bound': bound,
                      'bridge_snapshot_id': ledger['snapshot_id'], 'rail_snapshot_id': manifest.get('rail_snapshot_id'),
                      'legacy_manifest_only': not bound}
            if bound:
                rows = ledger['requirements']
                display = {'requirements': rows, 'goals': [r['statement'] for r in rows
                                                          if r.get('status') == 'active' and r.get('kind') == 'goal']}
                result.update(sanitize_capture(display, 'evidence').value)
                result['bridge_scope'] = manifest.get('bridge_scope')
            return result
        except (RailError, OSError, ValueError, CaptureError) as exc:
            return {**base, 'status': 'verification_failed', 'error': str(exc)}

    def _check_store(self, sid, epoch, manifest_bytes):
        """Resolve the signed Rail ID back to the exact host publication, including portable labels."""
        with self.store.read_transaction():
            state = self.store.load_snapshot(self.scope, sid, require_current=False)
            if self.store.task(self.scope)['epoch'] != epoch:
                raise IntegrityError('Stale host epoch.')
            for selection in state['evidence']:
                ref = Ref(**selection['ref'])
                if ref.name.startswith('bridge/') and ref.name.endswith('/manifest'):
                    publication = _json(self.store.get(self.scope, ref).content)
                    if not isinstance(publication, dict) or publication.get('schema') != 'contextrail.bridge/v1':
                        continue
                    frozen = CapturedBundle.from_store(self.store, self.scope, publication)
                    expected = BridgeEvidence._signed_manifest(publication, frozen, sid, epoch)
                    if canonical(expected).encode('utf-8') == manifest_bytes:
                        return
            raise IntegrityError('Signed manifest differs from the selected Rail publication.')
