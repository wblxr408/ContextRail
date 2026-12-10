"""Snapshot-fenced byte windows shared by full and layered compilation."""

from dataclasses import asdict

from .errors import AccessDenied
from .models import Ref


def contains(parent: Ref, child: Ref) -> bool:
    return (parent.name == child.name and parent.revision == child.revision
            and parent.start <= child.start
            and (parent.end is None or (child.end is not None and child.end <= parent.end)))


def overlaps(left: Ref, right: Ref) -> bool:
    return (left.name == right.name and left.revision == right.revision
            and (left.end is None or right.start < left.end)
            and (right.end is None or left.start < right.end))


def merge_windows(refs, authorized):
    """Union touching windows only when one snapshot selection covers the union."""
    merged = []
    for ref in sorted(refs, key=lambda r: (r.name, r.revision, r.start,
                                         r.end if r.end is not None else float("inf"))):
        if merged:
            previous = merged[-1]
            if (previous.name == ref.name and previous.revision == ref.revision
                    and (previous.end is None or ref.start <= previous.end)):
                end = None if previous.end is None or ref.end is None else max(previous.end, ref.end)
                union = Ref(ref.name, ref.revision, previous.start, end)
                if any(contains(parent, union) for parent in authorized):
                    merged[-1] = union
                    continue
        merged.append(ref)
    return tuple(merged)


def prepare_recovery(entries, groups, requested, cold=()):
    """Add transient windows; keep their optional parents cold and recoverable.

    Required entries remain whole. Reading any part of a group member pins its
    group; the compiler applies transitive group atomicity. Snapshot data is
    never changed by this per-request view.
    """
    by_ref = {Ref(**entry["ref"]): entry for entry in entries}
    for ref in (*requested, *cold):
        if not any(contains(parent, ref) for parent in by_ref):
            raise AccessDenied("Requested evidence is outside this snapshot.")
    windows = merge_windows(requested, by_ref)
    grouped = {Ref(**member) for group in groups for member in group["members"]}
    protected = grouped | {ref for ref, entry in by_ref.items() if entry["required"]}
    forced, additions = set(), []
    for ref in windows:
        parents = [parent for parent in by_ref if contains(parent, ref)]
        covering = protected.intersection(parents)
        forced.update(member for member in grouped if overlaps(member, ref) or contains(member, ref))
        if covering:
            forced.update(covering)
        elif ref in by_ref:
            forced.add(ref)
        else:
            parent = max(parents, key=lambda r: by_ref[r]["priority"])
            additions.append({**by_ref[parent], "ref": asdict(ref), "cache_stable": False})
            forced.add(ref)
    suppressed = {parent for parent in by_ref if parent not in protected and parent not in forced
                  and any(overlaps(parent, ref) or contains(parent, ref) for ref in windows)}
    suppressed.update(parent for parent, entry in by_ref.items()
                      if not entry["required"] and parent not in forced
                      and any(overlaps(parent, ref) or contains(parent, ref) for ref in cold))
    return [*entries, *additions], tuple(sorted(forced, key=lambda r: (r.name, r.revision, r.start,
                                                        r.end if r.end is not None else float("inf")))), suppressed
