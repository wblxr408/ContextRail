"""Deterministic, recoverable context selection; no summary/model calls."""

from collections import OrderedDict
from dataclasses import asdict
from itertools import chain, islice
from typing import Callable

from .errors import BudgetExceeded, InvalidRequest
from .models import CacheLayout, IndexPolicy, Packet, Ref, Scope, canonical, digest, identifier, integer, ref_sort_key
from .store import Store
from .recovery_ranges import prepare_recovery

def _utf8_size(text):
    return len(text.encode('utf-8'))


# 确定的、可恢复的上下文选择；不进行摘要/模型调用。
class Compiler:
    def __init__(self, store: Store, *, measure: Callable[[str], int] | None = None,
                 unit: str = "utf8_bytes"):
        identifier(unit)
        if measure is None and unit != "utf8_bytes":
            raise InvalidRequest("A custom budget unit requires an explicit measurement function.")
        self.store = store
        self.measure = measure if measure is not None else _utf8_size
        self.unit = unit

    def _size(self, text: str) -> int:
        size = self.measure(text)
        integer(size)
        return size

    def brief(self, scope: Scope, snapshot: str, session: str, *, budget: int,
              requested: tuple[Ref, ...] = (), offset=0, limit=20, trace_offset=0, trace_limit=5,
              query: str | None = None, include_trace: bool = True) -> Packet:
        from .layered import compile_brief
        with self.store.read_transaction():
            return compile_brief(self,scope,snapshot,session,budget=budget,requested=requested,
                                 offset=offset,limit=limit,trace_offset=trace_offset,trace_limit=trace_limit,query=query,include_trace=include_trace)

    def compile(self, scope: Scope, snapshot: str, session: str, *, budget: int,
                requested: tuple[Ref, ...] = (), layout: CacheLayout | None = None,
                index: IndexPolicy | None = None, prefer_frequent_reads: bool = False,
                cold: tuple[Ref, ...] = (), query: str | None = None) -> Packet:
        """Requested pages are mandatory for this view, without mutating the snapshot.

        The budget covers the entire rendered JSON body, including the cold index.
        It excludes host system prompts, other messages, tools and output reserve.
        Cold windows suppress optional prefetch, never hard or requested evidence.
        """
        with self.store.read_transaction():
            return self._compile(scope, snapshot, session, budget=budget, requested=requested,
                                 layout=layout, index=index, prefer_frequent_reads=prefer_frequent_reads, cold=cold,query=query)

    def _compile(self, scope: Scope, snapshot: str, session: str, *, budget: int,
                 requested: tuple[Ref, ...], layout: CacheLayout | None,
                 index: IndexPolicy | None, prefer_frequent_reads: bool = False,
                 cold: tuple[Ref, ...] = (), query: str | None = None, automatic: bool = False) -> Packet:
        integer(budget, 1)
        if layout is not None and not isinstance(layout, CacheLayout):
            raise InvalidRequest("Cache layout must be a CacheLayout value.")
        if index is not None and not isinstance(index, IndexPolicy):
            raise InvalidRequest("Cold index policy must be an IndexPolicy value.")
        if type(prefer_frequent_reads) is not bool:
            raise InvalidRequest("Read heat prefetch requires a boolean.")
        reserve = layout.reserve if layout is not None else 0
        if reserve >= budget:
            raise BudgetExceeded("Configured output, tool and history reserves leave no context budget.")
        if not isinstance(requested, (tuple, list)) or any(not isinstance(r, Ref) for r in requested):
            raise InvalidRequest("Requested pages must be evidence references.")
        if len(set(requested)) != len(requested):
            raise InvalidRequest("Duplicate requested pages.")
        if not isinstance(cold, (tuple, list)) or any(not isinstance(ref, Ref) for ref in cold):
            raise InvalidRequest("Cold windows must be evidence references.")
        target = self.store.session(scope, session)
        # UTF-8 JSON cannot encode a page in fewer bytes than its raw text.
        # Query retrieval can promote a smaller subrange, so keep its candidates.
        limit = budget - reserve if self.measure is _utf8_size and query is None else None
        with self.store._snapshot_view(scope, snapshot, requested, limit) as (state, oversized):
            return self._compile_view(scope, snapshot, target, state, budget, reserve, requested, layout, index,
                                      prefer_frequent_reads, cold, query, automatic, oversized)

    def _compile_view(self, scope, snapshot, target, state, budget, reserve, requested, layout, index,
                      prefer_frequent_reads, cold, query, automatic, oversized):
        context_budget = budget - reserve
        entries = state.pop("evidence")
        groups = state.pop("selection_groups", None)
        entries, requested, suppressed = prepare_recovery(entries, groups or (), requested, cold)
        suppressed.update(oversized)
        from .query_selection import AUTOMATIC_BODY_BYTES, prepare_query
        entries, groups, suppressed, selection = prepare_query(
            self.store, scope, entries, groups or (), requested, suppressed, query, automatic=automatic)
        if selection is not None:
            state['query_selection'] = selection
        # Stable evidence must be required (validated by Selection) and stays at
        # the beginning of the packet. Dynamic task data and cold navigation are
        # rendered afterwards, preserving a provider-cache-friendly prefix.
        heat = None
        if prefer_frequent_reads:
            from .read_heat import ReadHeat
            heat = ReadHeat(self.store, scope)
            pinned = set(requested)
            entries.sort(key=lambda entry: heat.entry_key(entry, pinned))
        else:
            entries.sort(key=lambda e: (
                not e.get("cache_stable", False),
                not e["required"],
                0 if (e.get("cache_stable", False) or e["required"]) else -e["priority"],
                ref_sort_key(e["ref"]),
            ))
        if query is not None:
            entries.sort(key=lambda entry: Ref(**entry['ref']) in suppressed)
        if groups:
            return self._compile_grouped(scope, snapshot, target, state, entries, groups,
                                         requested=requested, budget=budget, context_budget=context_budget,
                                         layout=layout, index=index, reserve=reserve, heat=heat,
                                         suppressed=suppressed, optional_bytes=AUTOMATIC_BODY_BYTES if automatic else None)
        forced = set(requested)
        selected: list[dict] = []
        omitted: list[dict] = []
        optional = []
        for entry in entries:
            ref = Ref(**entry["ref"])
            if entry["required"] or ref in forced:
                try:
                    selected.append(self._load(scope, ref, entry))
                except InvalidRequest:
                    # A required/requested page must be injectable text. Binary or
                    # unaligned-UTF-8 evidence cannot be, so state that constraint
                    # explicitly instead of surfacing the generic decode error.
                    raise InvalidRequest(
                        f"Required evidence {ref.name}@{ref.revision} is not UTF-8 text and cannot be "
                        "injected into the context packet; read it as a binary cold page via context.get "
                        "or mark the selection optional.") from None
            else:
                if ref not in suppressed:
                    optional.append((ref,))
                omitted.append(entry)

        # Keep pinned prefix strictly deterministic: cache_stable -> required -> requested,
        # each ordered by (name, revision, start, end) regardless of priority or group order.
        selected.sort(key=lambda e: (
            not e.get("cache_stable", False),
            not e["required"],
            ref_sort_key(e["ref"]),
        ))
        body, omitted, units = self._pack_optional(scope, snapshot, target, state, selected, omitted,
                                                   optional, layout, index, context_budget)
        stable_digest = None
        prefix_digest = None
        if layout is not None:
            stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                            key=lambda e: ref_sort_key(e["ref"]))
            stable_digest = digest(canonical({"scope": asdict(scope), "stable_evidence": stable}).encode("utf-8"))
        if layout is not None or index is not None:
            _, prefix_bytes = self._render_v2_with_prefix(scope, snapshot, target, state, selected, omitted, layout, index)
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _pack_optional(self, scope, snapshot, target, state, selected, omitted, candidates,
                       layout, index, budget, *, optional_bytes=None):
        """Price each complete promotion against the same packet the host will receive."""
        cold = {Ref(**entry["ref"]): entry for entry in omitted}
        def render(hot, remaining):
            return self._render(scope, snapshot, target, state, hot, remaining, layout, index)

        current = self._size(render(selected, omitted))
        if current > budget:
            raise BudgetExceeded("Mandatory evidence and navigation exceed the context budget; no group was split.")
        version_two = layout is not None or index is not None
        # Stable evidence is always required and already present. Only the dynamic
        # array gains entries in v2. Model-specific counters may span JSON fields.
        dynamic_count = sum(not v.get("cache_stable") for v in selected) if version_two else len(selected)
        additive = self.measure is _utf8_size
        if additive and index is not None:
            # Only promotions from the visible preview expose new cold entries.
            # OrderedDict lets us drop arbitrary hidden refs without rescanning tombstones.
            limit = index.max_entries
            visible = set(islice(cold, limit))
            hidden = OrderedDict.fromkeys(islice(cold, limit, None))
            cold_sizes = {ref: _utf8_size(canonical(entry)) for ref, entry in cold.items()}

        def commas(n):
            return max(0, n - 1)

        for members in candidates:
            try:
                pages = [self._load(scope, ref, cold[ref]) for ref in members]
            except InvalidRequest:
                continue  # An undecodable optional member leaves its complete group cold.
            if optional_bytes is not None:
                body_bytes = sum(_utf8_size(page['text']) for page in pages)
                if body_bytes > optional_bytes:
                    continue
            promoted = set(members)
            if additive:
                before, after = len(cold), len(cold) - len(promoted)
                if index is None:
                    # The original entry moves intact between arrays. A JSON object
                    # appended to a nonempty object loses two braces and gains a comma.
                    delta = sum(_utf8_size(canonical({"media_type": p["media_type"], "trust": p["trust"],
                                                      "text": p["text"]})) - 1 for p in pages)
                    delta += commas(after) - commas(before)
                else:
                    removed = visible.intersection(promoted)
                    fill = list(islice((r for r in hidden if r not in promoted), len(removed)))
                    delta = sum(_utf8_size(canonical(page)) for page in pages)
                    delta += sum(cold_sizes[r] for r in fill) - sum(cold_sizes[r] for r in removed)
                    delta += commas(min(after, limit)) - commas(min(before, limit))
                    delta += int(after <= limit) - int(before <= limit)  # false is one byte longer
                if version_two:
                    delta += len(str(after)) - len(str(before))
                delta += commas(dynamic_count + len(pages)) - commas(dynamic_count)
                candidate = current + delta
            else:
                remaining = [entry for ref, entry in cold.items() if ref not in promoted]
                candidate = self._size(render(selected + pages, remaining))
            if candidate <= budget:
                if optional_bytes is not None:
                    optional_bytes -= body_bytes
                selected.extend(pages)
                dynamic_count += len(pages)
                current = candidate
                if additive and index is not None:
                    visible.difference_update(removed)
                    visible.update(fill)
                    for ref in chain(members, fill):
                        hidden.pop(ref, None)
                for ref in members:
                    del cold[ref]
        omitted = list(cold.values())
        body = render(selected, omitted)
        units = self._size(body)
        if units > budget:
            raise BudgetExceeded("Final packet exceeds its evidence and navigation budget.")
        return body, omitted, units

    def _render_v2_with_prefix(self, scope: Scope, snapshot: str, target, state: dict, selected: list[dict],
                               omitted: list[dict], layout: CacheLayout | None, index: IndexPolicy | None) -> tuple[str, bytes]:
        preview = omitted if index is None else omitted[:index.max_entries]
        stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                        key=lambda e: ref_sort_key(e["ref"]))
        dynamic = [entry for entry in selected if not entry.get("cache_stable", False)]
        req_dynamic = sorted((entry for entry in dynamic if entry.get("required", False)),
                             key=lambda e: ref_sort_key(e["ref"]))
        tail_dynamic = [entry for entry in dynamic if not entry.get("required", False)]
        # Separate slow-changing L0 task metadata from volatile per-turn query diagnostics.
        query_selection = state.get("query_selection")
        task_l0 = {k: v for k, v in state.items() if k != "query_selection"}
        # Only bytes that precede dynamic task state belong to the stable
        # cache identity.  A task-version change must not invalidate an
        # otherwise identical approved evidence prefix.
        cache = None if layout is None else {
            "key": layout.cache_key,
            "stable_digest": digest(canonical({"scope": asdict(scope),
                                                "stable_evidence": stable}).encode("utf-8")),
            "reserves": {"output": layout.output_reserve, "tool": layout.tool_reserve,
                         "history": layout.history_reserve},
        }
        # Append-only cache-stable prefix ordering:
        # 1. System/static header (schema, tool declarations, cache config, scope)
        # 2. Pinned cache-stable required items (sorted by ref name + revision)
        # 3. Slow-changing L0 task metadata (without volatile query_selection)
        # 4. Pinned non-cache-stable required items at the head of `evidence`
        # 5. Volatile per-turn tail (optional evidence, query_selection, cold index, snapshot, target)
        prefix_pieces = [
            ("schema", "contextrail.context/v2"),
            ("read_tool", "context.get"),
            ("list_tool", "context.list"),
            ("range_unit", "bytes"),
            ("cache", cache),
            ("scope", asdict(scope)),
            ("stable_evidence", stable),
            ("task", task_l0),
        ]
        prefix_head = (
            "{"
            + ",".join(canonical(key) + ":" + canonical(value) for key, value in prefix_pieces)
            + ',"evidence":['
            + ",".join(canonical(entry) for entry in req_dynamic)
        )
        evidence_tail = (
            ("," if req_dynamic and tail_dynamic else "")
            + ",".join(canonical(entry) for entry in tail_dynamic)
            + "]"
        )
        tail_pieces: list[tuple[str, object]] = []
        if query_selection is not None:
            tail_pieces.append(("query_selection", query_selection))
        tail_pieces.extend([
            ("available", preview),
            ("available_total", len(omitted)),
            ("available_truncated", len(preview) != len(omitted)),
            ("snapshot", snapshot),
            ("target", asdict(target)),
        ])
        body = (
            prefix_head
            + evidence_tail
            + ","
            + ",".join(canonical(key) + ":" + canonical(value) for key, value in tail_pieces)
            + "}"
        )
        return body, prefix_head.encode("utf-8")

    def _render(self, scope: Scope, snapshot: str, target, state: dict, selected: list[dict],
                omitted: list[dict], layout: CacheLayout | None, index: IndexPolicy | None) -> str:
        # Artifact content is explicitly data. Hosts must not promote it to system instructions.
        if layout is None and index is None:
            # Preserve the v1 packet exactly for hosts that have not opted in
            # to cache layout or a bounded cold index.
            return canonical({"schema": "contextrail.context/v1", "snapshot": snapshot,
                              "scope": asdict(scope), "target": asdict(target),
                              "task": state, "evidence": selected, "available": omitted,
                              "read_tool": "context.get", "range_unit": "bytes"})
        body, _ = self._render_v2_with_prefix(scope, snapshot, target, state, selected, omitted, layout, index)
        return body

    def _compile_grouped(self, scope: Scope, snapshot: str, target, state: dict, entries: list[dict],
                         groups: list[dict], *, requested: tuple[Ref, ...], budget: int, context_budget: int,
                         layout: CacheLayout | None, index: IndexPolicy | None, reserve: int, heat=None,
                         suppressed=frozenset(), optional_bytes=None) -> Packet:
        """Compile a snapshot with atomic group semantics.

        A required group loads every member or fails (never partial); a
        requested ref forces its whole containing group required for this view;
        an optional group loads whole or stays entirely cold.  After selection,
        every included group's members are verified present, so a group can
        never appear half-loaded in the packet.
        """
        by_ref = {Ref(**entry["ref"]): entry for entry in entries}
        parsed = [(group, tuple(Ref(**ref) for ref in group["members"])) for group in groups]
        forced = set(requested)
        from .read_heat import group_components
        parsed = group_components(parsed)
        forced.update(ref for ref, entry in by_ref.items() if entry["required"])
        # A requested ref pins every group that contains it: recovering one
        # member must bring its whole dependency closure, not an isolated span.
        forced_group_ids = {group["id"] for group, members in parsed if forced & set(members)}

        def is_required(group: dict) -> bool:
            return bool(group.get("required")) or group["id"] in forced_group_ids

        grouped_refs = {ref for _, members in parsed for ref in members}
        # Evidence not bound to any group keeps its individual selection
        # semantics (required stays hot, optional may be packed later).
        ungrouped = [entry for entry in entries if Ref(**entry["ref"]) not in grouped_refs]

        selected: list[dict] = []
        omitted: list[dict] = []
        loaded_refs: set[Ref] = set()

        def load_member(ref: Ref) -> dict:
            entry = by_ref[ref]
            try:
                return self._load(scope, ref, entry)
            except InvalidRequest:
                raise InvalidRequest(
                    f"Required evidence {ref.name}@{ref.revision} is not UTF-8 text and cannot be injected "
                    "into the context packet; read it as a binary cold page via context.get.") from None

        # 1. Required (and requested-pinned) groups are mandatory and atomic.
        for group, members in parsed:
            if not is_required(group):
                continue
            for ref in members:
                if ref in loaded_refs:
                    continue
                selected.append(load_member(ref))
                loaded_refs.add(ref)
        # Individually-required ungrouped evidence stays hot as before.
        for entry in ungrouped:
            ref = Ref(**entry["ref"])
            if entry["required"] or ref in forced:
                if ref not in loaded_refs:
                    selected.append(load_member(ref))
                    loaded_refs.add(ref)
            else:
                omitted.append(entry)
        # Sort mandatory/pinned items deterministically by (name, revision, start, end)
        # before packing optional groups so group order never breaks prefix stability.
        selected.sort(key=lambda e: (
            not e.get("cache_stable", False),
            not e["required"],
            ref_sort_key(e["ref"]),
        ))
        # Reserve the cold references before evaluating any optional group.
        # Their navigation bytes also count toward the final packet.
        for _, members in parsed:
            for ref in members:
                if ref not in loaded_refs:  # Components are disjoint and exclude ungrouped entries.
                    omitted.append(by_ref[ref])
        if heat is not None:
            omitted.sort(key=heat.entry_key)

        # 2. Optional groups, highest priority first, load whole or not at all.
        def group_key(item):
            group, members = item
            score = max(heat.for_ref(ref)[2] for ref in members) if heat is not None else 0
            return -group.get("priority", 0), -score, group["id"]

        optional_groups = sorted((item for item in parsed if not is_required(item[0])), key=group_key)
        if heat is not None:
            optional_groups.extend(
                ({"id": canonical(entry["ref"]), "priority": entry["priority"]}, (ref,))
                for entry in ungrouped if (ref := Ref(**entry["ref"])) not in loaded_refs and ref not in suppressed
            )
            optional_groups.sort(key=group_key)
        candidates = (members for _, members in optional_groups if not suppressed.intersection(members))
        body, omitted, units = self._pack_optional(scope, snapshot, target, state, selected, omitted,
                                                   candidates, layout, index, context_budget,
                                                   optional_bytes=optional_bytes)

        # 3. Completeness gate: every included group must be whole.  A member
        # missing from the final included set is a compiler bug, never a
        # silently accepted partial group.
        included = {Ref(**entry["ref"]) for entry in selected}
        for group, members in parsed:
            present = [ref for ref in members if ref in included]
            if present and len(present) != len(members):
                raise BudgetExceeded(
                    f"Group {group['id']} would be partially loaded; groups load whole or stay cold.")

        stable_digest = None
        prefix_digest = None
        if layout is not None:
            stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                            key=lambda e: ref_sort_key(e["ref"]))
            stable_digest = digest(canonical({"scope": asdict(scope), "stable_evidence": stable}).encode("utf-8"))
        if layout is not None or index is not None:
            _, prefix_bytes = self._render_v2_with_prefix(scope, snapshot, target, state, selected, omitted, layout, index)
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _load(self, scope: Scope, ref: Ref, entry: dict) -> dict:
        artifact = self.store._read_page(scope, ref)
        try:
            text = artifact.content.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidRequest("Context evidence must be UTF-8 text with byte ranges aligned to characters.") from None
        return {**entry, "media_type": artifact.media_type, "trust": "untrusted_evidence", "text": text}

    def for_handoff(self, scope: Scope, handoff_id: str, *, budget: int,
                    requested: tuple[Ref, ...] = (), layout: CacheLayout | None = None,
                    index: IndexPolicy | None = None) -> Packet:
        h = self.store.handoff(scope, handoff_id)
        packet = self.compile(scope, h.snapshot, h.target.session, budget=budget, requested=requested,
                              layout=layout, index=index)
        self.store.bind_packet(scope, handoff_id, packet.sha256)
        return packet
