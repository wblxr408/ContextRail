"""Resident implementation of the single-file, read-only Codex timeline.

See _vendor/claude_mem/{codex-file-context,file-context,file-context-dedupe}.
All observations describe one read of this file, so specificity scores tie.
"""
from datetime import datetime
from pathlib import Path
import os
import re


GATE = {
    'ddl': '''CREATE TABLE IF NOT EXISTS file_context_injections (
        session_id TEXT NOT NULL, file_path TEXT NOT NULL,
        observation_epoch INTEGER NOT NULL, injected_at_epoch INTEGER NOT NULL,
        PRIMARY KEY (session_id, file_path))''',
    'claim': '''INSERT INTO file_context_injections
        (session_id, file_path, observation_epoch, injected_at_epoch) VALUES (?, ?, ?, ?)
        ON CONFLICT(session_id, file_path) DO UPDATE SET
            observation_epoch = excluded.observation_epoch, injected_at_epoch = excluded.injected_at_epoch
        WHERE excluded.observation_epoch > file_context_injections.observation_epoch RETURNING 1 AS claimed''',
}


def query_paths(absolute, relative):
    name = absolute.as_posix()
    home = Path.home().as_posix() + '/'
    return [name, relative] + (['~/' + name[len(home):]] if name.startswith(home) else [])


def mcp_paths(args, cwd):
    candidates = args.get('paths')
    paths = {}
    for candidate in [args.get('path'), *(candidates if isinstance(candidates, list) else ())]:
        if not isinstance(candidate, str) or not candidate or len(candidate) > 4096:
            continue
        if candidate == '~' or candidate.startswith('~/'):
            candidate = os.path.normpath(str(Path.home()) + candidate[1:])
        try:
            if (Path(cwd) / candidate).is_file():
                paths[candidate] = None
                if len(paths) == 10:
                    break
        except (OSError, ValueError):
            continue
    return list(paths)


def clock(value):
    return f"{value.hour % 12 or 12}:{value.minute:02d}{'a' if value.hour < 12 else 'p'}"


def render(observations):
    now = datetime.now().astimezone()
    offset = now.strftime('%z')
    zone = 'UTC' if offset == '+0000' else 'GMT' + offset[:3] + ':' + offset[3:]
    lines = [f'Current: {now.date()} {clock(now)}m {zone}',
             'Historical observations for this file; tool permissions and current file contents remain native.',
             'Use context.history_details with the exact source refs in this envelope.']
    by_session = {}
    for row in observations:
        by_session.setdefault(row['memory_session_id'], row)
    last_day = None
    for row in sorted(by_session.values(), key=lambda item: item['created_at_epoch'] or 0):
        day, timestamp = 'Time unknown', '?'
        if row['created_at_epoch'] is not None:
            try:
                value = datetime.fromtimestamp(row['created_at_epoch'] / 1000)
                month = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()[value.month - 1]
                day, timestamp = f'{month} {value.day}, {value.year}', clock(value)
            except (OSError, OverflowError, ValueError):
                pass
        if day != last_day:
            lines.append('### ' + day)
            last_day = day
        title = re.sub(r'\s+', ' ', row['title'] or 'Untitled').strip()
        title = title.encode('utf-16-le')[:320].decode('utf-16-le', errors='ignore')
        lines.append(f"{row['id']} {timestamp} 🔵 {title}")
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': '\n'.join(lines)},
            'gate': GATE}
