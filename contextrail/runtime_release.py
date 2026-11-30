"""Host-owned activation of staged local runtime releases."""

import json
from contextlib import closing
from pathlib import Path
import sqlite3
from uuid import uuid4

from .client_config import encoded, locked, read, target
from .claude_mem import replace_files
from .errors import AccessDenied, Conflict, InvalidRequest
from .models import integer


ENTRY = b'''"""Managed ContextRail runtime entry; workspace source remains preserved."""
import importlib.util as _runtime_import
import json as _runtime_json
from pathlib import Path as _RuntimePath
import sys as _runtime_sys
_runtime_root = _RuntimePath(__file__).resolve().parents[1]
_runtime_manifest = _runtime_json.loads((_runtime_root / '.context-rail/runtime.json').read_bytes())
_runtime_id = _runtime_manifest['release_id']
if (_runtime_manifest.get('schema') != 1 or _RuntimePath(_runtime_manifest['workspace']).resolve() != _runtime_root
        or not isinstance(_runtime_id, str) or not _runtime_id
        or any(not (c.isascii() and (c.isalnum() or c in '-_')) for c in _runtime_id)):
    raise ImportError('Invalid ContextRail runtime selection')
_runtime_base = (_runtime_root / '.context-rail/releases').resolve()
_runtime_package = (_runtime_base / _runtime_id / 'contextrail').resolve()
_runtime_entry = (_runtime_package / '__init__.py').resolve()
if (not _runtime_base.is_relative_to(_runtime_root) or not _runtime_package.is_relative_to(_runtime_base)
        or not _runtime_entry.is_relative_to(_runtime_package)):
    raise ImportError('ContextRail runtime escaped its release directory')
_runtime_spec = _runtime_import.spec_from_file_location(__name__, _runtime_entry,
    submodule_search_locations=[str(_runtime_package)])
_runtime_module = _runtime_sys.modules[__name__]
_runtime_module.__file__ = _runtime_spec.origin
_runtime_module.__path__ = list(_runtime_spec.submodule_search_locations)
_runtime_module.__spec__ = _runtime_spec
_runtime_module.__loader__ = _runtime_spec.loader
_runtime_module.__cached__ = _runtime_spec.cached
_runtime_spec.loader.exec_module(_runtime_module)
'''


def _metadata(root, release_id):
    if (not isinstance(release_id, str) or not 1 <= len(release_id) <= 128
            or any(not (char.isascii() and (char.isalnum() or char in '-_')) for char in release_id)):
        raise AccessDenied('Release must be a name inside the owned release directory.')
    release = target(root, '.context-rail/releases/' + release_id)
    try:
        value = json.loads(read(target(root, str(release.relative_to(root) / 'runtime-release.json'))))
    except (OSError, TypeError, ValueError):
        raise InvalidRequest('The staged release has no readable host provenance.') from None
    if (not isinstance(value, dict) or value.get('schema') != 1 or value.get('release_id') != release_id
            or Path(value.get('workspace', '')).resolve() != root):
        raise AccessDenied('The staged runtime belongs to a different workspace or release.')
    integer(value.get('store_schema'), 1)
    # Resolve the code entry too, before changing any default caller.
    if read(target(root, str(release.relative_to(root) / 'contextrail/__init__.py'))) is None:
        raise InvalidRequest('The staged runtime has no package entry.')
    return release, value


def activate(workspace, release_id, *, expected_entry=None, expected_generation=0):
    """Atomically route existing Python/CLI/MCP/UI imports to a staged runtime.

    Staging and database backup/migration remain explicit host operations. A
    compatible rollback selects an older release; it never restores an old DB
    over business data written since activation. No server is killed here.
    """
    root = Path(workspace).resolve()
    integer(expected_generation)
    with locked(root):
        release, metadata = _metadata(root, release_id)
        entry_path = target(root, 'contextrail/__init__.py')
        entry = read(entry_path)
        if entry != ENTRY and (expected_entry is None or entry != expected_entry):
            raise Conflict('The package entry differs from the host-reviewed source; preserve it.')
        pointer = target(root, '.context-rail/runtime.json')
        prior = read(pointer)
        try:
            current = json.loads(prior) if prior is not None else None
        except (TypeError, ValueError):
            raise Conflict('Preserve the unreadable existing runtime selection.') from None
        if current is not None and (not isinstance(current, dict) or current.get('schema') != 1
                                    or Path(current.get('workspace', '')).resolve() != root):
            raise Conflict('Preserve the existing runtime selection until its workspace is reconciled.')
        generation = current.get('generation', 0) if isinstance(current, dict) else 0
        integer(generation)
        if generation != expected_generation:
            raise Conflict('Runtime selection changed after this activation was prepared.')
        database = target(root, '.context-rail/state.sqlite3')
        schema = None
        if database.exists():
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
                schema = db.execute('PRAGMA user_version').fetchone()[0]
            if schema > metadata['store_schema']:
                raise Conflict('The selected runtime cannot read the current database; no data was restored or dropped.')
        backup = target(root, '.context-rail/runtime-backups/' + uuid4().hex)
        backup.mkdir(parents=True)
        (backup / 'package-entry.py').write_bytes(entry)
        if prior is not None:
            (backup / 'runtime.json').write_bytes(prior)
        value = {'schema': 1, 'workspace': str(root), 'release_id': release_id,
                 'release_root': str(release), 'revision': metadata.get('revision'),
                 'previous_release': current.get('release_id') if isinstance(current, dict) else None,
                 'generation': generation + 1, 'store_schema_observed': schema,
                 'backup_dir': str(backup), 'activation': 'new_python_processes',
                 'existing_processes': 'require_owned_restart'}
        plans = [(pointer, prior, encoded(value))]
        if entry != ENTRY:
            plans.append((entry_path, entry, ENTRY))
        replace_files(root, plans)
        return value
