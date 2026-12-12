"""Revalidate cached diagnostics against exact, task-owned source revisions."""

import json

from .models import canonical
from .sanitization import sanitize_capture


def _key(ref):
    return ref["name"], ref["revision"]


def _live(store, scope, wanted, body):
    if not wanted:
        return {}
    rows = store.db.execute(f"""
        SELECT a.name,a.revision,{body} FROM json_each(?) j
        JOIN artifacts a ON a.scope=? AND a.name=json_extract(j.value,'$[0]')
          AND a.revision=json_extract(j.value,'$[1]')
        JOIN blobs b ON b.scope=a.scope AND b.sha256=a.sha256
        WHERE a.invalidated=0 AND (a.expires IS NULL OR a.expires>?)""",
        (canonical(list(wanted)), scope.key, store.clock()))
    return {(name, rev): value for name, rev, value in rows}


def refresh(store, scope, projections):
    """One batch per page. Follow the pinned manifest even in pre-upgrade rows."""
    wanted = {_key(ref) for _, refs, _ in projections for ref in refs}
    live = _live(store, scope, wanted, """CASE WHEN a.name LIKE 'tool-result/%/result'
            AND a.size<=4194304 AND json_valid(CAST(b.content AS TEXT))
            THEN json_extract(CAST(b.content AS TEXT),'$.stdout.ref','$.stderr.ref') END""")
    manifests = {}
    for key, raw in list(live.items()):
        if not (key[0].startswith("tool-result/") and key[0].endswith("/result")):
            continue
        try:
            stdout, stderr = json.loads(raw)
            manifests[key] = {"stdout":_key(stdout), "stderr":_key(stderr)}
        except (TypeError, ValueError, KeyError, RecursionError):
            del live[key]

    streams = _live(store, scope, {k for pair in manifests.values() for k in pair.values()}, "1")
    partial = {key: pair for key, pair in manifests.items() if any(k not in streams for k in pair.values())}
    surviving = _live(store, scope, {k for pair in partial.values() for k in pair.values() if k in streams},
                      "substr(b.content,1,4096)")
    for value, refs, kind in projections:
        keys = [_key(ref) for ref in refs]
        if any(k not in live for k in keys):
            availability = {"status":"unavailable", "error":"source_unavailable"}
            valid = {}
        elif manifest := next((k for k in keys if k in partial), None):
            pair = partial[manifest]
            missing = [s for s, k in pair.items() if k not in surviving]
            valid = {s:surviving[k].decode("utf8", "replace") for s, k in pair.items() if k in surviving}
            availability = {"status":"partial" if valid else "unavailable",
                            "error":"source_unavailable", "missing_streams":missing}
        else:
            if kind == "timeline":
                value["availability"] = {"status":"available"}
            continue
        value["availability"] = availability
        if kind == "timeline":
            value["preview"] = (valid.get("stderr") or valid.get("stdout") or "")[:320]
            value["preview_truncated"] = True
            continue
        if "stdout" not in valid:
            value.pop("commit", None)
            value.pop("commit_basis", None)
        # A repair_verification contains a second frozen copy of the result.
        result = value.get("verification") if isinstance(value.get("verification"), dict) else value
        if "preview" in result:
            result["availability"] = availability
            safe = sanitize_capture({"output":valid}, "evidence").value
            result["preview"] = canonical(safe)[:1024] if valid else ""


def purge(store, scope):
    """Scrub persisted projections, including older databases without a stream index."""
    db = store.db
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "inquiry_keys" in tables:
        for table in ("inquiry_keys", "inquiry_progress"):
            if table in tables:
                db.execute(f"""DELETE FROM {table} WHERE scope=? AND NOT EXISTS(
                    SELECT 1 FROM heads h JOIN artifacts a USING(scope,name,revision)
                    WHERE h.scope={table}.scope AND h.name={table}.name AND h.revision={table}.revision
                    AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?))""", (scope.key, store.clock()))
    if "scene_inputs" in tables:
        db.execute("""DELETE FROM scene_inputs WHERE scope=? AND NOT EXISTS(
            SELECT 1 FROM artifacts a WHERE a.scope=scene_inputs.scope
            AND a.name=json_extract(scene_inputs.ref,'$.name')
            AND a.revision=json_extract(scene_inputs.ref,'$.revision')
            AND a.invalidated=0 AND (a.expires IS NULL OR a.expires>?))""", (scope.key, store.clock()))
    for table, owner, payload, source, kind in (
        ("timeline_entries", "partition", "entry", "NULL", "timeline"),
        ("scene_observations", "scope", "payload", "sources", "scene"),
        ("repair_results", "scope", "payload", "NULL", "error"),
        ("repair_cases", "scope", "payload", "NULL", "error"),
    ):
        if table not in tables:
            continue
        cursor = db.execute(f"SELECT rowid,{payload},{source} FROM {table} WHERE {owner}=?", (scope.key,))
        while rows := cursor.fetchmany(128):
            projections = []
            for _, raw, refs in rows:
                value = json.loads(raw)
                sources = json.loads(refs) if refs else [value["ref"]] if kind=="timeline" else value["sources"]
                projections.append((value, sources, kind))
            refresh(store, scope, projections)
            updates = []
            for (rowid, raw, _), (value, _, _) in zip(rows, projections):
                if value.get("availability", {}).get("error"):
                    updated = canonical(value)
                    if updated != raw:
                        updates.append((updated, rowid))
            db.executemany(f"UPDATE {table} SET {payload}=? WHERE rowid=?", updates)
