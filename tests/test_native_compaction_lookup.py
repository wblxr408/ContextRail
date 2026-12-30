"""Compaction recovery against current and legacy listener databases."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contextrail.event_stream import SCHEMA
from contextrail.native_assistance import compaction
from contextrail.query_sources import QueryBinding
from contextrail.source_events import workspace_key


class CompactionLookupTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.query = QueryBinding(str(home / "work"), "task", home, (("codex", "main"), ("claude", "main")))
        self.workspace = workspace_key(self.query.workspace)
        self.db = self.enterContext(closing(sqlite3.connect(home / "state.sqlite")))
        self.db.executescript(SCHEMA)
        self.db.executemany(
            """INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata)
               VALUES(?,?,?,?,'lifecycle','context.compacted','{}')""",
            [("first", self.workspace, "codex", "main"),
             ("latest", self.workspace, "codex", "main"),
             ("other-session", self.workspace, "codex", "other"),
             ("other-project", self.workspace + "-other", "codex", "main"),
             ("claude", self.workspace, "claude", "main")],
        )
        self.db.commit()

    def test_legacy_listener_without_partial_index(self):
        self.assertEqual(compaction(self.query, "codex", "main"), ("latest", 2))
        self.assertIsNone(compaction(self.query, "codex", "missing"))

    def test_indexed_listener_skips_long_tool_history_and_preserves_scope(self):
        # The original listener adds this index. Rail only opens its database read-only.
        self.db.execute("""CREATE INDEX normalized_codex_compactions
                         ON normalized_events(workspace,native_session,sequence)
                         WHERE client='codex' AND event_type='context.compacted'""")
        self.db.executemany(
            """INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata)
               VALUES(?,?,'codex',?,'tool','tool.result','{}')""",
            ((str(i), self.workspace, "main" if i % 2 else "no-compaction") for i in range(20_000)),
        )
        self.db.commit()
        self.assertEqual(compaction(self.query, "claude", "main"), ("claude", 5))

        # Count work on the actual SQLite connection, independent of machine speed.
        connect = sqlite3.connect
        ticks = []

        def measured_connect(*args, **kwargs):
            reader = connect(*args, **kwargs)
            reader.set_progress_handler(lambda: ticks.append(100), 100)
            return reader

        with patch.object(sqlite3, "connect", measured_connect):
            for session, expected in (("main", ("latest", 2)), ("no-compaction", None)):
                with self.subTest(session=session):
                    ticks.clear()
                    self.assertEqual(compaction(self.query, "codex", session), expected)
                    self.assertLess(sum(ticks), 2_000)
