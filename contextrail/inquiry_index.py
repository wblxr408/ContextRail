"""Version-bound semantic keys over the task's immutable source ranges."""

from __future__ import annotations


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
    store, scope = tools.store, tools.scope
    prepare(store)
    for step in range(limit + 1):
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
            records += expanded(model, "turn", text, pos, end)
        if text.strip() and (end == len(raw) or end // 24576 > pos // 24576):
            # Overlapping windows retain session context on long records.
            start = max(0, end - 32768)
            while start < end and raw[start] & 0xC0 == 0x80:
                start += 1
            if start != pos:
                whole = raw[start:end].decode("utf8", errors="replace")
                records += expanded(model, "session", whole, start, end)
        with store.transaction():
            # An overlapping writer may have published a newer head during inference.
            head = store.db.execute(
                "SELECT revision FROM heads WHERE scope=? AND name=?", (scope.key, name)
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
    return {"complete": False, "processed": limit}


def expanded(model, shape, text, lo, hi):
    fields = model("expand", {"shape": shape, "text": text})
    summary = fields.get("summary", "")
    if not isinstance(summary, str):
        raise ValueError("Invalid semantic summary")
    terms = [summary]
    for key in ("facts", "phrases"):
        values = fields.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(item, str) for item in values
        ):
            raise ValueError("Invalid semantic keys")
        terms.extend(values[:64])
    rows = [(lo, hi, shape, None, _encoded(" ".join(terms)[:16000]))]
    for event in fields.get("events", [])[:32]:
        if isinstance(event, dict) and isinstance(event.get("description"), str):
            rows.append(
                (
                    lo,
                    hi,
                    shape,
                    event.get("date") if isinstance(event.get("date"), str) else None,
                    _encoded(event["description"][:2000]),
                )
            )
    return rows


def lookup(tools, query, since, until, model):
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
    rows = tools.store.db.execute(
        """SELECT k.name,k.revision,k.lo,k.hi,k.event_time
        FROM inquiry_keys k JOIN heads h USING(scope,name,revision) JOIN artifacts a USING(scope,name,revision)
        WHERE inquiry_keys MATCH ? AND k.scope=? AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)
        """
        + condition
        + " ORDER BY rank LIMIT 12",
        params,
    )
    hits = []
    for name, rev, lo, hi, date in rows:
        raw = tools.store.get(tools.scope, Ref(name, rev, lo, hi)).content
        if len(raw) > 1600:
            selection = model("excerpt", {"query": query, "source": raw.decode("utf8")})
            quote = selection.get("quote")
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
                    "name": name,
                    "revision": rev,
                    "start": lo,
                    "end": lo + len(preview.encode()),
                },
                "preview": preview,
                "event_time": date,
            }
        )
    return hits
