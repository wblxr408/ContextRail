"""S7: Persistent bundle & receipt HMAC-SHA256 integrity + hash-chained action ledger.

Security baseline: A2ABreak v2.0 (experimental, pending project validation)
- A2AB-06: Cryptographic state/epoch/snapshot binding
- A2AB-18: Append-only tamper-evident causal audit ledger

Inspired by Agent-in-the-Middle (ACL Findings '25). Local HMAC keys are
protected via Windows DPAPI (`CryptProtectData` / `CryptUnprotectData`) when
running on Windows, with an explicit `0600` key-file fallback for non-Windows
or test environments and direct injectable key bytes for deterministic tests.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import copy
import ctypes
from ctypes import wintypes
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time

from .errors import IntegrityError, InvalidRequest
from .models import canonical

HMAC_DOMAIN = "contextrail.bundle-hmac.v1"
SIGNATURE_SCHEMA = "contextrail.bundle-signature/v1"
DPAPI_ENTROPY = b"contextrail.bundle-integrity.dpapi.v1"
GENESIS_HASH = "0" * 64
MIN_KEY_BYTES = 16


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _make_blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    return blob, buf


def dpapi_protect(plaintext: bytes, *, entropy: bytes = DPAPI_ENTROPY) -> bytes:
    """Protect bytes using Windows DPAPI (`CryptProtectData`) for the current user."""
    if os.name != "nt":
        raise OSError("Windows DPAPI is only available on Windows.")
    if not isinstance(plaintext, (bytes, bytearray)) or not plaintext:
        raise InvalidRequest("Plaintext for DPAPI protection must be nonempty bytes.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    in_blob, _in_buf = _make_blob(bytes(plaintext))
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "ContextRail Bundle HMAC Key",
        ctypes.byref(ent_blob),
        None,
        None,
        0x1,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed with WinError {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes, *, entropy: bytes = DPAPI_ENTROPY) -> bytes:
    """Unprotect bytes using Windows DPAPI (`CryptUnprotectData`) for the current user."""
    if os.name != "nt":
        raise OSError("Windows DPAPI is only available on Windows.")
    if not isinstance(ciphertext, (bytes, bytearray)) or not ciphertext:
        raise InvalidRequest("Ciphertext for DPAPI unprotection must be nonempty bytes.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    in_blob, _in_buf = _make_blob(bytes(ciphertext))
    ent_blob, _ent_buf = _make_blob(entropy)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        0x1,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise IntegrityError("DPAPI key decryption failed; key may belong to another user or be corrupted.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _validate_key(key: bytes) -> bytes:
    if not isinstance(key, (bytes, bytearray)) or len(key) < MIN_KEY_BYTES:
        raise InvalidRequest(f"HMAC key must be bytes of at least {MIN_KEY_BYTES} bytes.")
    return bytes(key)


@contextmanager
def _exclusive(path: Path):
    """Lock a stable inode across atomic replaces. The OS releases locks on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never unlink the sidecar: another waiter may already have it open.
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            deadline = time.monotonic() + 60
            delay = 0.002
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise
                    time.sleep(delay)
                    delay = min(delay * 2, 0.05)
            try:
                yield
            finally:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _write_restricted_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        tmp.unlink(missing_ok=True)


def load_or_create_hmac_key(
    key_path: str | Path | None = None,
    *,
    key: bytes | None = None,
    use_dpapi: bool | None = None,
) -> bytes:
    """Return local HMAC key bytes via injection, Windows DPAPI, or `0600` file fallback."""
    if key is not None:
        return _validate_key(key)
    if key_path is None:
        raise InvalidRequest("Provide either explicit key bytes or a local key_path.")
    path = Path(key_path).resolve()
    dpapi_enabled = (os.name == "nt") if use_dpapi is None else bool(use_dpapi)

    if path.exists():
        return _read_key(path)
    with _exclusive(path):
        return _initialize_key(path, dpapi_enabled)


def _read_key(path: Path) -> bytes:
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(envelope, dict) or envelope.get("schema") != 1:
            raise IntegrityError("Unsupported HMAC key envelope.")
        protection = envelope.get("protection")
        if protection == "windows_dpapi":
            raw_ct = base64.b64decode(envelope["ciphertext_b64"], validate=True)
            return _validate_key(dpapi_unprotect(raw_ct))
        if protection == "file_0600":
            return _validate_key(base64.b64decode(envelope["key_b64"], validate=True))
        raise IntegrityError(f"Unknown HMAC key protection mode: {protection!r}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise IntegrityError("Stored HMAC key file is unreadable or malformed.") from exc


def _initialize_key(path: Path, dpapi_enabled: bool) -> bytes:
    # Recheck under the lock, even if the fast path saw no key.
    if path.exists():
        return _read_key(path)

    fresh = secrets.token_bytes(32)
    if dpapi_enabled and os.name == "nt":
        ct = dpapi_protect(fresh)
        payload = {
            "schema": 1,
            "protection": "windows_dpapi",
            "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        }
    else:
        payload = {
            "schema": 1,
            "protection": "file_0600",
            "key_b64": base64.b64encode(fresh).decode("ascii"),
        }
    _write_restricted_file(path, (canonical(payload) + "\n").encode("utf-8"))
    return fresh


def _signing_payload(
    *,
    manifest_sha256: str,
    receipt_sha256: str | None,
    epoch: int,
    task_id: str,
    snapshot_id: str,
) -> bytes:
    body = {
        "domain": HMAC_DOMAIN,
        "bundle_manifest_sha256": manifest_sha256,
        "receipt_sha256": receipt_sha256,
        "epoch": epoch,
        "task_id": task_id,
        "snapshot_id": snapshot_id,
    }
    return canonical(body).encode("utf-8")


def sign_bundle(
    manifest_bytes: bytes,
    receipt_bytes: bytes | None = None,
    *,
    key: bytes,
    epoch: int = 0,
    task_id: str = "",
    snapshot_id: str = "",
) -> dict:
    """Sign a bundle manifest (and optional receipt) binding `(manifest_sha256, epoch, task_id, snapshot_id)`."""
    effective_key = _validate_key(key)
    if not isinstance(manifest_bytes, (bytes, bytearray)) or not manifest_bytes:
        raise InvalidRequest("manifest_bytes must be nonempty bytes.")
    if receipt_bytes is not None and not isinstance(receipt_bytes, (bytes, bytearray)):
        raise InvalidRequest("receipt_bytes must be bytes or None.")
    if type(epoch) is not int or epoch < 0:
        raise InvalidRequest("epoch must be a non-negative integer.")
    if not isinstance(task_id, str) or not isinstance(snapshot_id, str):
        raise InvalidRequest("task_id and snapshot_id must be strings.")

    manifest_sha256 = hashlib.sha256(bytes(manifest_bytes)).hexdigest()
    receipt_sha256 = hashlib.sha256(bytes(receipt_bytes)).hexdigest() if receipt_bytes is not None else None
    message = _signing_payload(
        manifest_sha256=manifest_sha256,
        receipt_sha256=receipt_sha256,
        epoch=epoch,
        task_id=task_id,
        snapshot_id=snapshot_id,
    )
    mac = hmac.new(effective_key, message, hashlib.sha256).hexdigest()
    return {
        "schema": SIGNATURE_SCHEMA,
        "algorithm": "HMAC-SHA256",
        "bundle_manifest_sha256": manifest_sha256,
        "receipt_sha256": receipt_sha256,
        "epoch": epoch,
        "task_id": task_id,
        "snapshot_id": snapshot_id,
        "hmac_sha256": mac,
    }


def verify_bundle(
    manifest_bytes: bytes,
    signature: dict,
    receipt_bytes: bytes | None = None,
    *,
    key: bytes,
    expected_epoch: int | None = None,
    expected_task_id: str | None = None,
    expected_snapshot_id: str | None = None,
    raise_on_error: bool = True,
) -> dict:
    """Verify canonical HMAC-SHA256 bundle/receipt signature; fails closed on any tamper or binding mismatch."""
    effective_key = _validate_key(key)

    def _fail(reason: str) -> dict:
        if raise_on_error:
            raise IntegrityError(reason)
        return {"verified": False, "error": reason}

    if not isinstance(signature, dict) or signature.get("schema") != SIGNATURE_SCHEMA:
        return _fail("Unsupported or missing bundle signature schema.")
    if signature.get("algorithm") != "HMAC-SHA256":
        return _fail("Unsupported bundle signature algorithm.")
    sig_mac = signature.get("hmac_sha256")
    sig_manifest = signature.get("bundle_manifest_sha256")
    sig_receipt = signature.get("receipt_sha256")
    sig_epoch = signature.get("epoch")
    sig_task = signature.get("task_id")
    sig_snap = signature.get("snapshot_id")

    if (
        not isinstance(sig_mac, str)
        or len(sig_mac) != 64
        or not sig_mac.isascii()
        or not isinstance(sig_manifest, str)
        or len(sig_manifest) != 64
        or not sig_manifest.isascii()
        or (sig_receipt is not None and (not isinstance(sig_receipt, str) or not sig_receipt.isascii()))
        or type(sig_epoch) is not int
        or sig_epoch < 0
        or not isinstance(sig_task, str)
        or not isinstance(sig_snap, str)
    ):
        return _fail("Malformed bundle signature fields.")

    if not isinstance(manifest_bytes, (bytes, bytearray)) or not manifest_bytes:
        return _fail("manifest_bytes must be nonempty bytes.")
    if receipt_bytes is not None and not isinstance(receipt_bytes, (bytes, bytearray)):
        return _fail("receipt_bytes must be bytes or None.")

    actual_manifest = hashlib.sha256(bytes(manifest_bytes)).hexdigest()
    actual_receipt = hashlib.sha256(bytes(receipt_bytes)).hexdigest() if receipt_bytes is not None else None

    if not hmac.compare_digest(actual_manifest, sig_manifest):
        return _fail("Bundle manifest SHA-256 mismatch (tampered manifest bytes).")
    if sig_receipt is None and actual_receipt is not None:
        return _fail("Unexpected receipt bytes provided for signature without receipt binding.")
    if sig_receipt is not None and (
        actual_receipt is None or not isinstance(sig_receipt, str) or not hmac.compare_digest(actual_receipt, sig_receipt)
    ):
        return _fail("Receipt SHA-256 mismatch (missing or tampered receipt bytes).")
    if expected_epoch is not None and sig_epoch != expected_epoch:
        return _fail(f"Bundle epoch mismatch: expected {expected_epoch}, signed {sig_epoch}.")
    if expected_task_id is not None and sig_task != expected_task_id:
        return _fail("Bundle task_id mismatch.")
    if expected_snapshot_id is not None and sig_snap != expected_snapshot_id:
        return _fail("Bundle snapshot_id mismatch.")

    expected_mac = hmac.new(
        effective_key,
        _signing_payload(
            manifest_sha256=actual_manifest,
            receipt_sha256=actual_receipt,
            epoch=sig_epoch,
            task_id=sig_task,
            snapshot_id=sig_snap,
        ),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_mac, sig_mac):
        return _fail("Bundle HMAC-SHA256 verification failed (invalid key or forged signature).")

    return {
        "verified": True,
        "algorithm": "HMAC-SHA256",
        "bundle_manifest_sha256": actual_manifest,
        "receipt_sha256": actual_receipt,
        "epoch": sig_epoch,
        "task_id": sig_task,
        "snapshot_id": sig_snap,
    }


def _chain_hash(prev_hash: str, entry_payload: dict) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + canonical(entry_payload).encode("utf-8")).hexdigest()


class HashChainedLedger:
    """Append-only hash-chained action ledger: `chain_hash_i = sha256(prev_hash || canonical(entry_i))`."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        entries: list[dict] | None = None,
        genesis_hash: str = GENESIS_HASH,
    ):
        self.path = Path(path).resolve() if path is not None else None
        self.genesis_hash = genesis_hash
        self._entries: list[dict] = []
        if entries is not None:
            checked = self.verify_chain(entries, genesis_hash=genesis_hash, raise_on_error=True)
            assert checked["valid"]
            self._entries = copy.deepcopy(list(entries))
        elif self.path is not None and self.path.exists():
            with _exclusive(self.path):
                self._reload()

    def _reload(self) -> None:
        """Read a committed chain while locked. Refuse forks behind our known head."""
        try:
            with self.path.open(encoding="utf-8") as stream:
                loaded = [json.loads(line) for line in stream if line.strip()]
        except FileNotFoundError:
            loaded = []
        except ValueError as exc:
            raise IntegrityError("Malformed ledger entry.") from exc
        self.verify_chain(loaded, genesis_hash=self.genesis_hash, raise_on_error=True)
        if len(loaded) < len(self._entries) or (
            self._entries and loaded[len(self._entries) - 1]["chain_hash"] != self.head_hash
        ):
            raise IntegrityError("Ledger truncated or replaced since last read.")
        self._entries = loaded

    @property
    def head_hash(self) -> str:
        return self._entries[-1]["chain_hash"] if self._entries else self.genesis_hash

    def entries(self) -> list[dict]:
        return copy.deepcopy(self._entries)

    def append(self, entry: dict) -> dict:
        if not isinstance(entry, dict) or not entry:
            raise InvalidRequest("Ledger entry must be a nonempty JSON-serializable dict.")
        normalized = json.loads(canonical(entry))
        if self.path is None:
            return self._append(normalized)
        with _exclusive(self.path):
            self._reload()
            return self._append(normalized)

    def _append(self, normalized: dict) -> dict:
        index = len(self._entries)
        prev_hash = self.head_hash
        digest_hex = _chain_hash(prev_hash, normalized)
        record = {
            "index": index,
            "prev_hash": prev_hash,
            "entry": normalized,
            "chain_hash": digest_hex,
        }
        if self.path is not None:
            with self.path.open("a+b") as stream:
                if stream.tell():
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                stream.write((canonical(record) + "\n").encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
        self._entries.append(record)
        return copy.deepcopy(record)

    @staticmethod
    def verify_chain(
        entries: list[dict],
        *,
        genesis_hash: str = GENESIS_HASH,
        expected_head: str | None = None,
        expected_length: int | None = None,
        raise_on_error: bool = False,
    ) -> dict:
        """Verify append-only hash chain, detecting insertion, deletion, reordering, or tampering."""

        def _fail(reason: str, index: int | None = None) -> dict:
            if raise_on_error:
                raise IntegrityError(reason)
            return {"valid": False, "error": reason, "failed_index": index}

        if not isinstance(entries, list):
            return _fail("Ledger entries must be a list.")

        prev_hash = genesis_hash
        for idx, record in enumerate(entries):
            if not isinstance(record, dict):
                return _fail(f"Entry {idx} is not a dict.", idx)
            if type(record.get("index")) is not int or record["index"] != idx:
                return _fail(f"Index discontinuity at {idx}: observed {record.get('index')!r}.", idx)
            if record.get("prev_hash") != prev_hash:
                return _fail(f"prev_hash mismatch at index {idx} (deletion/insertion/reordering).", idx)
            payload = record.get("entry")
            if not isinstance(payload, dict):
                return _fail(f"Entry payload at index {idx} must be a dict.", idx)
            actual_hash = _chain_hash(prev_hash, payload)
            stored_hash = record.get("chain_hash")
            if not isinstance(stored_hash, str) or not stored_hash.isascii() or not hmac.compare_digest(actual_hash, stored_hash):
                return _fail(f"chain_hash mismatch at index {idx} (field tampering detected).", idx)
            prev_hash = actual_hash

        if expected_length is not None and len(entries) != expected_length:
            return _fail(f"Chain length mismatch: expected {expected_length}, observed {len(entries)}.")
        if expected_head is not None and not hmac.compare_digest(prev_hash, expected_head):
            return _fail("Chain head_hash mismatch (truncation or fork detected).")
        return {"valid": True, "length": len(entries), "head_hash": prev_hash}
