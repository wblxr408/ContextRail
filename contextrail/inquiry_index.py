"""Version-bound semantic keys over the task's immutable source ranges."""

from __future__ import annotations

import json
import time

from .federation import run_query
from .inquiry_runtime import InquiryRun
from .indexing import _encoded, _term
from .retrieval import lexical_tokens
from .models import Ref


def prepare(store):
    store.db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS inquiry_keys USING fts5(
        scope UNINDEXED, name UNINDEXED, revision UNINDEXED, lo UNINDEXED, hi UNINDEXED,
        shape UNINDEXED, event_time UNINDEXED, terms, tokenize='ascii')""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS inquiry_progress (
        scope TEXT, name TEXT, revision INTEGER, next_byte INTEGER,
        PRIMARY KEY(scope,name))""")


def units(raw, pos, maximum=8192):
    """One bounded passage, preserving full UTF-8 characters and JSONL turn boundaries."""
    end = min(pos + maximum, len(raw))
    while end < len(raw) and raw[end] & 0xC0 == 0x80:
        end -= 1
    line = raw.find(b"\n", pos, end)
    return line + 1 if line >= pos else end


def build(tools, model, limit):
    # Dedicated CLI index batches historically allow two expansions per step.
    run = InquiryRun(tools, model, deadline=time.monotonic()+60*limit, limit=2*limit)
    return run_query(build_steps(tools, run, limit))


def build_steps(tools, run, limit):
    store, scope = tools.store, tools.scope
    with run.database():
        prepare(store)
    for step in range(limit + 1):
        with run.database():
            run.remaining()
            row = store.db.execute(
                """SELECT h.name,h.revision,coalesce(p.next_byte,0) AS pos
                FROM heads h JOIN artifacts a USING(scope,name,revision)
                LEFT JOIN inquiry_progress p ON p.scope=h.scope AND p.name=h.name AND p.revision=h.revision
                WHERE h.scope=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)
                AND (p.next_byte IS NULL OR p.next_byte>=0)
                ORDER BY h.name LIMIT 1""",
                (scope.key, store.clock()),
            ).fetchone()
            if row is None:
                return {"complete": True, "processed": step}
            if step == limit:
                break
            name, revision, pos = row
            raw = store.get(scope, Ref(name, revision)).content
        end = units(raw, pos)
        try:
            text = raw[pos:end].decode("utf8")
        except UnicodeDecodeError:
            text, end = "", len(raw)
        records = []
        if text.strip():
            records += yield from expanded(run, "turn", text, pos, end)
        if text.strip() and (end == len(raw) or end // 24576 > pos // 24576):
            # Overlapping windows retain session context on long records.
            start = max(0, end - 32768)
            while start < end and raw[start] & 0xC0 == 0x80:
                start += 1
            if start != pos:
                whole = raw[start:end].decode("utf8", errors="replace")
                records += yield from expanded(run, "session", whole, start, end)
        run.remaining()
        with run.database(), store.transaction():
            run.remaining()
            # An overlapping writer may have published a newer head during inference.
            head = store.db.execute(
                """SELECT revision FROM heads JOIN artifacts USING(scope,name,revision)
                   WHERE scope=? AND name=? AND invalidated=0 AND (expires IS NULL OR expires>?)""",
                (scope.key, name, store.clock())
            ).fetchone()
            if head is None or head[0] != revision:
                continue
            now = store.db.execute(
                "SELECT revision,next_byte FROM inquiry_progress WHERE scope=? AND name=?",
                (scope.key, name),
            ).fetchone()
            if now and now[0] == revision and now[1] != pos:
                continue
            if not pos:
                store.db.execute(
                    "DELETE FROM inquiry_keys WHERE scope=? AND name=?",
                    (scope.key, name),
                )
            store.db.executemany(
                "INSERT INTO inquiry_keys VALUES(?,?,?,?,?,?,?,?)",
                [(scope.key, name, revision, *record) for record in records],
            )
            store.db.execute(
                "INSERT OR REPLACE INTO inquiry_progress VALUES(?,?,?,?)",
                (scope.key, name, revision, -1 if end == len(raw) else end),
            )
            run.remaining()
    return {"complete": False, "processed": limit}


def expanded(run, shape, text, lo, hi):
    fields = yield from run.model("expand", {"shape": shape, "text": text})
    summary = fields.get("summary", "")
    terms = [summary]
    for key in ("facts", "phrases"):
        terms.extend(fields.get(key, [])[:64])
    rows = [(lo, hi, shape, None, _encoded(" ".join(terms)[:16000]))]
    for event in fields.get("events", [])[:32]:
        if isinstance(event, dict) and isinstance(event.get("description"), str):
            rows.append(
                (
                    lo,
                    hi,
                    shape,
                    event.get("date") if isinstance(event.get("date"), str) and len(event["date"]) <= 64 else None,
                    _encoded(event["description"][:2000]),
                )
            )
    return rows


def lookup(tools, query, since, until, model):
    run = InquiryRun(tools, model, deadline=time.monotonic()+24)
    return run_query(lookup_steps(tools, query, since, until, run))


def lookup_steps(tools, query, since, until, run):
    run.remaining()
    expr = " OR ".join(
        dict.fromkeys(_term(word) for _, _, word in lexical_tokens(query) if len(word.encode()) <= 512)
    )
    if not expr:
        return []
    params = [expr, tools.scope.key, tools.store.clock()]
    condition = ""
    for operator, bound in ((">=", since), ("<", until)):
        if bound:
            condition += f" AND julianday(k.event_time) {operator} julianday(?)"
            params.append(bound)
    with run.database():
        rows = tools.store.db.execute(
            """SELECT k.name,k.revision,k.lo,k.hi,
               json_group_array(DISTINCT json_object('shape', k.shape, 'date',
                   CASE WHEN julianday(k.event_time) IS NOT NULL THEN k.event_time END))
            FROM inquiry_keys k JOIN heads h USING(scope,name,revision) JOIN artifacts a USING(scope,name,revision)
            WHERE inquiry_keys MATCH ? AND k.scope=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)
            """
            + condition
            + """ GROUP BY k.name,k.revision,k.lo,k.hi
                  ORDER BY min(rank),k.name,k.revision,k.lo,k.hi LIMIT 12""",
            params,
        ).fetchall()
    hits = []
    for name, rev, lo, hi, events_json in rows:
        run.remaining()
        by_shape = {}
        for event in json.loads(events_json):
            observed = by_shape.setdefault(event["shape"], set())
            if event["date"] is not None:
                observed.add(event["date"])
        dates = sorted(set().union(*by_shape.values()))
        windows = [{"start":lo, "end":hi, "shape":shape, "dates":sorted(items)}
                   for shape, items in sorted(by_shape.items())]
        with run.database():
            raw = tools.store.get(tools.scope, Ref(name, rev, lo, hi)).content
        if len(raw) > 1600:
            # A run owns a single host-selected model. Time filters select
            # event rows but do not change the passage sent to that model.
            key = (tools.scope.key, name, rev, lo, hi, query)
            if key not in run.excerpts:
                if run.calls >= run.limit - 2:
                    continue  # Leave a reflection and a verdict for this round.
                selection = yield from run.model("excerpt", {"query": query, "source": raw.decode("utf8")})
                run.excerpts[key] = selection.get("quote")
            quote = run.excerpts[key]
            if not isinstance(quote, str) or not quote.strip():
                continue
            exact = quote.encode("utf8")
            offset = raw.find(exact)
            if offset < 0 or len(exact) > 1600:
                continue
            lo += offset
            preview = quote
        else:
            preview = raw.decode("utf8")
        hits.append(
            {
                "origin": "task",
                "ref": {
                    "reader": "context.get",
                    "scope_key": tools.scope.key,
                    "name": name,
                    "revision": rev,
                    "start": lo,
                    "end": lo + len(preview.encode()),
                },
                "preview": preview,
                "source_windows": windows,
                "time": {
                    "basis": "model_extracted",
                    "state": "extracted" if dates else "missing",
                    "dates": dates,
                    "occurred_at": dates[0] if len(dates)==1 else None,
                },
            }
        )
    return hits
