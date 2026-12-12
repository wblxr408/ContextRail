"""The legacy capture overlay may not take ownership from the runtime manager."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from integrations.engineering_memory.deploy import deploy


class MemoryOverlayOwnership(TestCase):
    def attempt(self, journal, record, *, locked=False):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            app = home / 'app'
            app.mkdir()
            (app / 'listener.py').write_text('managed_listener = True\n', encoding='utf-8')
            (home / 'stop').write_text('paused', encoding='utf-8')
            (home / journal).write_text(json.dumps(record), encoding='utf-8')
            # Stop at the first attempted takeover even when exercising the old implementation.
            def copying(*args, **kwargs):
                self.fail('The unmanaged overlay attempted to replace a managed service.')
            with patch('integrations.engineering_memory.deploy.shutil.copy2', copying):
                if locked:
                    import msvcrt
                    with (home / 'listener.lock').open('a+b') as owner:
                        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
                        with self.assertRaises(PermissionError):
                            deploy(home)
                else:
                    with self.assertRaises(PermissionError):
                        deploy(home)

    def test_paused_managed_service_must_keep_its_selected_runtime(self):
        self.attempt('runtime-deployment.json', dict(id='active', receipt='backups/active/receipt.json'))

    def test_recovery_intent_blocks_legacy_replacement_before_selection(self):
        self.attempt('schedule-recovery.json', dict(pending_id='staged', pending_receipt='backups/staged/receipt.json'))

    @skipUnless(os.name == 'nt', 'The managed listener uses a Windows byte lock.')
    def test_active_owner_precedes_the_first_selection_receipt(self):
        self.attempt('runtime-deployment.json', None, locked=True)
