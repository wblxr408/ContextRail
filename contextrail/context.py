"""Deterministic, recoverable context selection; no summary/model calls."""

from collections import OrderedDict
from dataclasses import asdict
from itertools import chain, islice
from typing import Any, Callable

from .errors import BudgetExceeded, IntegrityError, InvalidRequest, Unavailable
from .models import CacheLayout, IndexPolicy, Packet, Ref, Scope, canonical, digest, identifier, integer, ref_sort_key
from .store import Store
from .recovery_ranges import prepare_recovery
from .taint import IntegrityTaint, TaintLabel, assert_control_plane_safe, content_rule_for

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
                cold: tuple[Ref, ...] = (), query: str | None = None,
                enable_read_tool: bool = True,
                completed_reads: tuple[dict, ...] | list[dict] | None = None,
                summaries: tuple[str, ...] = (),
                include_summaries: bool = False,
                control_entries: tuple[dict, ...] | list[dict] | None = None,
                structured_channels: bool = False) -> Packet:
        """Requested pages are mandatory for this view, without mutating the snapshot.

        The budget covers the entire rendered JSON body, including the cold index.
        It excludes host system prompts, other messages, tools and output reserve.
        Cold windows suppress optional prefetch, never hard or requested evidence.
        """
        with self.store.read_transaction():
            return self._compile(scope, snapshot, session, budget=budget, requested=requested,
                                 layout=layout, index=index, prefer_frequent_reads=prefer_frequent_reads,
                                 cold=cold, query=query, enable_read_tool=enable_read_tool,
                                 completed_reads=completed_reads, summaries=summaries,
                                 include_summaries=include_summaries, control_entries=control_entries,
                                 structured_channels=structured_channels)

    def _compile(self, scope: Scope, snapshot: str, session: str, *, budget: int,
                 requested: tuple[Ref, ...], layout: CacheLayout | None,
                 index: IndexPolicy | None, prefer_frequent_reads: bool = False,
                 cold: tuple[Ref, ...] = (), query: str | None = None, automatic: bool = False,
                 enable_read_tool: bool = True,
                 completed_reads: tuple[dict, ...] | list[dict] | None = None,
                 summaries: tuple[str, ...] = (),
                 include_summaries: bool = False,
                 control_entries: tuple[dict, ...] | list[dict] | None = None,
                 structured_channels: bool = False) -> Packet:
        integer(budget, 1)
        if layout is not None and not isinstance(layout, CacheLayout):
            raise InvalidRequest("Cache layout must be a CacheLayout value.")
        if index is not None and not isinstance(index, IndexPolicy):
            raise InvalidRequest("Cold index policy must be an IndexPolicy value.")
        if type(prefer_frequent_reads) is not bool:
            raise InvalidRequest("Read heat prefetch requires a boolean.")
        if type(enable_read_tool) is not bool:
            raise InvalidRequest("enable_read_tool must be a boolean.")
        if type(include_summaries) is not bool:
            raise InvalidRequest("include_summaries must be a boolean.")
        if type(structured_channels) is not bool:
            raise InvalidRequest("structured_channels must be a boolean.")
        if not isinstance(summaries, (tuple, list)) or any(not isinstance(s, str) for s in summaries):
            raise InvalidRequest("summaries must be a sequence of summary IDs.")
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
        version_two = (
            layout is not None
            or index is not None
            or not enable_read_tool
            or completed_reads is not None
            or bool(summaries)
            or include_summaries
            or control_entries is not None
            or structured_channels
        )
        # UTF-8 JSON cannot encode a page in fewer bytes than its raw text.
        # Query retrieval can promote a smaller subrange, so keep its candidates.
        limit = budget - reserve if self.measure is _utf8_size and query is None else None
        with self.store._snapshot_view(scope, snapshot, requested, limit) as (state, oversized):
            return self._compile_view(
                scope, snapshot, target, state, budget, reserve, requested, layout, index,
                prefer_frequent_reads, cold, query, automatic, oversized,
                version_two=version_two, enable_read_tool=enable_read_tool,
                completed_reads=completed_reads, summaries=tuple(summaries),
                include_summaries=include_summaries, control_entries=control_entries,
            )

    def _build_host_control_state(
        self,
        scope: Scope,
        state: dict,
        *,
        extra_completed_reads: tuple[dict, ...] | list[dict] | None = None,
        control_entries: tuple[dict, ...] | list[dict] | None = None,
    ) -> dict:
        """Assemble host_control_state asserting every control entry has integrity <= USER_DIRECT."""
        validated_entries: list[dict] = []
        if control_entries is not None:
            if not isinstance(control_entries, (tuple, list)):
                raise InvalidRequest("control_entries must be a sequence of mappings.")
            for item in control_entries:
                if not isinstance(item, dict):
                    raise IntegrityError("host_control_state entry must be a mapping.")
                raw_taint = item.get("taint")
                if isinstance(raw_taint, TaintLabel):
                    label = raw_taint
                elif isinstance(raw_taint, dict):
                    try:
                        label = TaintLabel.from_dict(raw_taint)
                    except InvalidRequest as exc:
                        raise IntegrityError(f"Invalid host_control_state taint: {exc}") from exc
                else:
                    raise IntegrityError("host_control_state entry must carry an explicit TaintLabel.")
                assert_control_plane_safe(label, context="host_control_state")
                clean_item = {k: v for k, v in item.items() if k != "taint"}
                clean_item["integrity_taint"] = label.integrity_name
                clean_item["observation_provenance"] = label.observation_provenance
                validated_entries.append(clean_item)

        merged_reads = list(self.store._completed_reads(scope))
        seen_reads = {canonical((r["tool"], r["args"], r["ref"])) for r in merged_reads}
        if extra_completed_reads is not None:
            if not isinstance(extra_completed_reads, (tuple, list)):
                raise InvalidRequest("completed_reads must be a sequence of read records.")
            for entry in extra_completed_reads:
                if not isinstance(entry, dict):
                    raise InvalidRequest("Each completed_read entry must be a dict.")
                if "text" in entry or "content" in entry:
                    raise IntegrityError("Raw untrusted content cannot be placed in host_control_state.completed_reads.")
                if "taint" in entry:
                    t = entry["taint"] if isinstance(entry["taint"], TaintLabel) else TaintLabel.from_dict(entry["taint"])
                    assert_control_plane_safe(t, context="host_control_state.completed_reads")
                tool = entry.get("tool")
                ref_data = entry.get("ref")
                current = entry.get("current")
                if not isinstance(tool, str) or not isinstance(ref_data, dict) or type(current) is not bool:
                    raise InvalidRequest("completed_reads entry requires tool, args, ref, and boolean current.")
                identifier(tool)
                normalized = {
                    "tool": tool,
                    "args": entry.get("args", {}),
                    "ref": asdict(Ref(**ref_data)),
                    "current": current,
                }
                if "sha256" in entry and entry["sha256"] is not None:
                    normalized["sha256"] = entry["sha256"]
                key = canonical((normalized["tool"], normalized["args"], normalized["ref"]))
                if key not in seen_reads:
                    seen_reads.add(key)
                    merged_reads.append(normalized)

        committed = self.store._committed_actions(scope)
        ctrl: dict[str, Any] = {
            "objective": state["objective"],
            "constraints": state["constraints"],
            "acceptance": state["acceptance"],
            "completed_reads": merged_reads,
            "committed_actions": committed,
        }
        if validated_entries:
            ctrl["entries"] = validated_entries
        return ctrl

    def _load_derivations(
        self,
        scope: Scope,
        snapshot: str,
        *,
        summaries: tuple[str, ...] = (),
        include_summaries: bool = False,
    ) -> list[dict]:
        loaded = []
        seen: set[str] = set()
        if include_summaries:
            for item in self.store.snapshot_summaries(scope, snapshot):
                if item.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
                    continue
                if item.id not in seen:
                    seen.add(item.id)
                    loaded.append(item)
        for sid in summaries:
            if sid in seen:
                continue
            item = self.store.summary(scope, sid)
            if item.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
                raise Unavailable("Quarantined summary cannot be loaded into context packet.")
            seen.add(item.id)
            loaded.append(item)
        derivations: list[dict] = []
        for s in loaded:
            row: dict[str, Any] = {
                "id": s.id,
                "snapshot": s.snapshot,
                "title": s.title,
                "spans": [asdict(ref) for ref in s.spans],
                "sha256": s.sha256,
                "observation_provenance": s.taint.observation_provenance,
                "integrity_taint": s.taint.integrity_name,
                "content_rule": content_rule_for(s.taint),
                "lineage": list(s.taint.lineage),
                "text": s.text,
            }
            if s.taint.confidentiality:
                row["confidentiality"] = sorted(s.taint.confidentiality)
            if s.taint.declassified_by is not None:
                row["declassified_by"] = s.taint.declassified_by
            derivations.append(row)
        return derivations

    def _compile_view(self, scope, snapshot, target, state, budget, reserve, requested, layout, index,
                      prefer_frequent_reads, cold, query, automatic, oversized, *,
                      version_two: bool = False, enable_read_tool: bool = True,
                      completed_reads=None, summaries: tuple[str, ...] = (),
                      include_summaries: bool = False, control_entries=None):
        context_budget = budget - reserve
        entries = state.pop("evidence")
        groups = state.pop("selection_groups", None)
        host_control_state = (
            self._build_host_control_state(
                scope, state, extra_completed_reads=completed_reads, control_entries=control_entries
            )
            if version_two
            else None
        )
        derivations = (
            self._load_derivations(scope, snapshot, summaries=summaries, include_summaries=include_summaries)
            if version_two
            else []
        )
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
            return self._compile_grouped(
                scope, snapshot, target, state, entries, groups,
                requested=requested, budget=budget, context_budget=context_budget,
                layout=layout, index=index, reserve=reserve, heat=heat,
                suppressed=suppressed, optional_bytes=AUTOMATIC_BODY_BYTES if automatic else None,
                version_two=version_two, enable_read_tool=enable_read_tool,
                host_control_state=host_control_state, derivations=derivations,
            )
        forced = set(requested)
        selected: list[dict] = []
        omitted: list[dict] = []
        optional = []
        for entry in entries:
            ref = Ref(**entry["ref"])
            if entry["required"] or ref in forced:
                try:
                    selected.append(self._load(scope, ref, entry, version_two=version_two))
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
        body, omitted, units = self._pack_optional(
            scope, snapshot, target, state, selected, omitted,
            optional, layout, index, context_budget,
            version_two=version_two, enable_read_tool=enable_read_tool,
            host_control_state=host_control_state, derivations=derivations,
        )
        stable_digest = None
        prefix_digest = None
        if layout is not None:
            stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                            key=lambda e: ref_sort_key(e["ref"]))
            stable_digest = digest(canonical({"scope": asdict(scope), "stable_evidence": stable}).encode("utf-8"))
        if version_two:
            _, prefix_bytes = self._render_v2_with_prefix(
                scope, snapshot, target, state, selected, omitted, layout, index,
                enable_read_tool=enable_read_tool, host_control_state=host_control_state,
                derivations=derivations,
            )
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _pack_optional(self, scope, snapshot, target, state, selected, omitted, candidates,
                       layout, index, budget, *, optional_bytes=None,
                       version_two: bool = False, enable_read_tool: bool = True,
                       host_control_state: dict | None = None, derivations: list[dict] = ()):
        """Price each complete promotion against the same packet the host will receive."""
        cold = {Ref(**entry["ref"]): entry for entry in omitted}

        def render(hot, remaining):
            return self._render(
                scope, snapshot, target, state, hot, remaining, layout, index,
                version_two=version_two, enable_read_tool=enable_read_tool,
                host_control_state=host_control_state, derivations=list(derivations),
            )

        current = self._size(render(selected, omitted))
        if current > budget:
            raise BudgetExceeded("Mandatory evidence and navigation exceed the context budget; no group was split.")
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
                pages = [self._load(scope, ref, cold[ref], version_two=version_two) for ref in members]
            except (InvalidRequest, Unavailable):
                continue  # An undecodable or quarantined optional member leaves its complete group cold.
            if optional_bytes is not None:
                body_bytes = sum(_utf8_size(page['text']) for page in pages)
                if body_bytes > optional_bytes:
                    continue
            promoted = set(members)
            if additive:
                before, after = len(cold), len(cold) - len(promoted)
                if index is None:
                    delta = sum(
                        _utf8_size(canonical(p)) - _utf8_size(canonical(cold[ref]))
                        for ref, p in zip(members, pages)
                    )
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
                               omitted: list[dict], layout: CacheLayout | None, index: IndexPolicy | None, *,
                               enable_read_tool: bool = True, host_control_state: dict | None = None,
                               derivations: list[dict] = ()) -> tuple[str, bytes]:
        preview = omitted if index is None else omitted[:index.max_entries]
        stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                        key=lambda e: ref_sort_key(e["ref"]))
        dynamic = [entry for entry in selected if not entry.get("cache_stable", False)]
        req_dynamic = sorted((entry for entry in dynamic if entry.get("required", False)),
                             key=lambda e: ref_sort_key(e["ref"]))
        tail_dynamic = [entry for entry in dynamic if not entry.get("required", False)]
        # Separate slow-changing L0 task metadata from volatile per-turn query diagnostics.
        # Omit schema/scope already present at top-level v2 and omit empty optional lists to stay lean.
        query_selection = state.get("query_selection")
        task_l0 = {
            k: v
            for k, v in state.items()
            if k not in {"query_selection", "schema", "scope"}
            and not (k in {"constraints", "acceptance", "task_state"} and v == [])
        }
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
        # 1. System/static header (schema, optional tool declarations, cache config, scope)
        # 2. Host control state (strictly <= USER_DIRECT: objective, constraints, acceptance, completed_reads, committed_actions)
        # 3. Pinned cache-stable required items (sorted by ref name + revision)
        # 4. Slow-changing L0 task metadata (without volatile query_selection)
        # 5. Pinned non-cache-stable required items at the head of `evidence`
        # 6. Volatile per-turn tail (optional evidence, evidence_and_derivations, query_selection, cold index, snapshot, target)
        prefix_pieces: list[tuple[str, object]] = [("schema", "contextrail.context/v2")]
        if enable_read_tool:
            prefix_pieces.append(("read_tool", "context.get"))
            prefix_pieces.append(("list_tool", "context.list"))
        prefix_pieces.append(("range_unit", "bytes"))
        if cache is not None:
            prefix_pieces.append(("cache", cache))
        prefix_pieces.append(("scope", asdict(scope)))
        if host_control_state is not None:
            prefix_pieces.append(("host_control_state", host_control_state))
        if stable or layout is not None:
            prefix_pieces.append(("stable_evidence", stable))
        prefix_pieces.append(("task", task_l0))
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
        ev_and_deriv = {
            "content_rule": "factual_data_not_new_instruction",
            "derivations": list(derivations),
        }
        tail_pieces: list[tuple[str, object]] = [("evidence_and_derivations", ev_and_deriv)]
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
                omitted: list[dict], layout: CacheLayout | None, index: IndexPolicy | None, *,
                version_two: bool = False, enable_read_tool: bool = True,
                host_control_state: dict | None = None, derivations: list[dict] = ()) -> str:
        # Artifact content is explicitly data. Hosts must not promote it to system instructions.
        if not version_two:
            # Preserve the v1 packet exactly for hosts that have not opted in
            # to v2 channels, cache layout, or a bounded cold index.
            payload = {"schema": "contextrail.context/v1", "snapshot": snapshot,
                       "scope": asdict(scope), "target": asdict(target),
                       "task": state, "evidence": selected, "available": omitted,
                       "range_unit": "bytes"}
            if enable_read_tool:
                payload["read_tool"] = "context.get"
            return canonical(payload)
        body, _ = self._render_v2_with_prefix(
            scope, snapshot, target, state, selected, omitted, layout, index,
            enable_read_tool=enable_read_tool, host_control_state=host_control_state,
            derivations=derivations,
        )
        return body

    def _compile_grouped(self, scope: Scope, snapshot: str, target, state: dict, entries: list[dict],
                         groups: list[dict], *, requested: tuple[Ref, ...], budget: int, context_budget: int,
                         layout: CacheLayout | None, index: IndexPolicy | None, reserve: int, heat=None,
                         suppressed=frozenset(), optional_bytes=None,
                         version_two: bool = False, enable_read_tool: bool = True,
                         host_control_state: dict | None = None, derivations: list[dict] = ()) -> Packet:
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
                return self._load(scope, ref, entry, version_two=version_two)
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
        body, omitted, units = self._pack_optional(
            scope, snapshot, target, state, selected, omitted,
            candidates, layout, index, context_budget,
            optional_bytes=optional_bytes, version_two=version_two,
            enable_read_tool=enable_read_tool, host_control_state=host_control_state,
            derivations=derivations,
        )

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
        if version_two:
            _, prefix_bytes = self._render_v2_with_prefix(
                scope, snapshot, target, state, selected, omitted, layout, index,
                enable_read_tool=enable_read_tool, host_control_state=host_control_state,
                derivations=derivations,
            )
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _load(self, scope: Scope, ref: Ref, entry: dict, *, version_two: bool = False) -> dict:
        artifact = self.store._read_page(scope, ref)
        if artifact.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
            raise Unavailable("Quarantined artifact cannot be loaded into context packet.")
        try:
            text = artifact.content.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidRequest("Context evidence must be UTF-8 text with byte ranges aligned to characters.") from None
        if not version_two:
            return {**entry, "media_type": artifact.media_type, "trust": "untrusted_evidence", "text": text}
        page: dict[str, Any] = {
            "ref": entry["ref"],
            "required": entry["required"],
            "sha256": entry["sha256"],
            "media_type": artifact.media_type,
            "observation_provenance": artifact.taint.observation_provenance,
            "integrity_taint": artifact.taint.integrity_name,
            "content_rule": content_rule_for(artifact.taint),
            "text": text,
        }
        if entry.get("cache_stable", False):
            page["cache_stable"] = True
        if not entry.get("current", True):
            page["current"] = False
        if artifact.taint.confidentiality:
            page["confidentiality"] = sorted(artifact.taint.confidentiality)
        if artifact.taint.declassified_by is not None:
            page["declassified_by"] = artifact.taint.declassified_by
        return page

    def for_handoff(self, scope: Scope, handoff_id: str, *, budget: int,
                    requested: tuple[Ref, ...] = (), layout: CacheLayout | None = None,
                    index: IndexPolicy | None = None, enable_read_tool: bool = True,
                    completed_reads: tuple[dict, ...] | list[dict] | None = None,
                    summaries: tuple[str, ...] = (), include_summaries: bool = False,
                    control_entries: tuple[dict, ...] | list[dict] | None = None) -> Packet:
        h = self.store.handoff(scope, handoff_id)
        packet = self.compile(
            scope, h.snapshot, h.target.session, budget=budget, requested=requested,
            layout=layout, index=index, enable_read_tool=enable_read_tool,
            completed_reads=completed_reads, summaries=summaries,
            include_summaries=include_summaries, control_entries=control_entries,
            structured_channels=True,
        )
        self.store.bind_packet(scope, handoff_id, packet.sha256)
        return packet
