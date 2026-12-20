"""Windows spellings of native hook paths, before workspace containment."""

import os
from pathlib import Path


def native_path(value):
    """Treat only ordinary extended drive paths as their DOS equivalents.

    Keep other namespaces distinct. Callers still resolve links and compare
    the resulting path with the specific host binding before using it.
    """
    path = Path(value)
    if os.name != 'nt':
        return path
    spelling = os.fspath(value).replace('/', '\\')
    if not spelling.startswith('\\\\?\\'):
        return path
    drive = spelling[4:]
    if (len(drive) < 3 or not drive[0].isascii() or not drive[0].isalpha()
            or drive[1:3] != ':\\' or any(part.endswith((' ', '.')) or ':' in part
                                           for part in drive[3:].split('\\'))):
        return path
    return Path(drive)
