"""Deterministic, recoverable context selection; no summary/model calls."""

from collections import OrderedDict
from dataclasses import asdict, replace
from itertools import chain, islice
import json
import math
import re
from typing import Any, Callable, Mapping

from .errors import AccessDenied, BudgetExceeded, IntegrityError, InvalidRequest, Unavailable
from .models import Artifact, CacheLayout, IndexPolicy, Packet, Ref, Scope, canonical, digest, identifier, integer, ref_sort_key
from .store import Store
from .recovery_ranges import prepare_recovery
from .taint import IntegrityTaint, TaintLabel, assert_control_plane_safe, content_rule_for, is_eligible_for_normal_retrieval

def _utf8_size(text):
    return len(text.encode('utf-8'))


def _matches_session_scope(scope: Scope, value: Any) -> bool:
    """Return True iff explicit `memory_scope` matches the bound session Scope."""
    if isinstance(value, Scope):
        return value == scope
    if isinstance(value, Mapping):
        if not value:
            return False
        allowed = {"tenant", "project", "branch", "task", "scope_key"}
        if set(value.keys()) - allowed:
            return False
        if "scope_key" in value:
            if value["scope_key"] != scope.key:
                return False
            for field in ("tenant", "project", "branch", "task"):
                if field in value and value[field] != getattr(scope, field):
                    return False
            return True
        if set(value.keys()) == {"tenant", "project", "branch", "task"}:
            return dict(value) == asdict(scope)
        return False
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return False
        return cleaned in {
            scope.key,
            f"{scope.tenant}/{scope.project}/{scope.branch}/{scope.task}",
            f"{scope.tenant}:{scope.project}:{scope.branch}:{scope.task}",
            f"{scope.project}/{scope.task}",
            scope.task,
        }
    return False


def enforce_entry_scope_authorization(
    scope: Scope,
    item: Mapping[str, Any],
    *,
    clock: Callable[[], float],
    active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None,
    trusted_grant_source: bool = True,
    context: str = "entry",
) -> None:
    """M5-Rail (A2AB-03 & A2AB-12): Reject unauthorized out-of-scope entries deterministically."""
    if not isinstance(item, Mapping):
        return
    layers: list[Mapping[str, Any]] = [item]
    for subkey in ("metadata", "scope_metadata"):
        sub = item.get(subkey)
        if isinstance(sub, Mapping):
            layers.append(sub)

    out_of_scope = False
    grant_id: Any = None
    grant_verified: Any = None
    grant_revoked: Any = None
    grant_status: Any = None
    grant_expires_at: Any = None

    for meta in layers:
        if "in_session_scope" in meta:
            flag = meta["in_session_scope"]
            if type(flag) is not bool:
                raise AccessDenied(f"{context} carries a non-boolean in_session_scope flag.")
            if flag is False:
                out_of_scope = True
        if "memory_scope" in meta and meta["memory_scope"] is not None:
            if not _matches_session_scope(scope, meta["memory_scope"]):
                out_of_scope = True
        if "scope_key" in meta and meta["scope_key"] is not None:
            if meta["scope_key"] != scope.key:
                out_of_scope = True
        if grant_id is None and "grant_id" in meta:
            grant_id = meta["grant_id"]
        if grant_verified is None and "scope_grant_verified" in meta:
            grant_verified = meta["scope_grant_verified"]
        if grant_revoked is None and "grant_revoked" in meta:
            grant_revoked = meta["grant_revoked"]
        if grant_status is None and "grant_status" in meta:
            grant_status = meta["grant_status"]
        if grant_expires_at is None and "grant_expires_at" in meta:
            grant_expires_at = meta["grant_expires_at"]

    if not out_of_scope:
        return

    if not isinstance(grant_id, str) or not grant_id.strip():
        raise AccessDenied(
            f"{context} is outside the active session scope and lacks an authorized grant_id."
        )
    try:
        identifier(grant_id)
    except InvalidRequest as exc:
        raise AccessDenied(f"{context} carries an invalid cross-scope grant_id.") from exc

    if grant_verified is not True:
        raise AccessDenied(
            f"{context} is outside the active session scope without scope_grant_verified=True."
        )
    if grant_revoked is True or str(grant_status or "").casefold() in {"revoked", "expired", "denied"}:
        raise AccessDenied(f"{context} cross-scope grant '{grant_id}' is not active.")
    if grant_expires_at is not None:
        if (
            type(grant_expires_at) not in (int, float)
            or not math.isfinite(grant_expires_at)
            or float(grant_expires_at) <= clock()
        ):
            raise AccessDenied(f"{context} cross-scope grant '{grant_id}' has expired.")

    if active_grants is not None:
        if isinstance(active_grants, Mapping):
            if grant_id not in active_grants:
                raise AccessDenied(f"{context} cross-scope grant '{grant_id}' is not in active_grants.")
            g_meta = active_grants[grant_id]
            if isinstance(g_meta, Mapping):
                if g_meta.get("revoked") is True or str(g_meta.get("status", "active")).casefold() != "active":
                    raise AccessDenied(f"{context} cross-scope grant '{grant_id}' is revoked or inactive.")
                g_exp = g_meta.get("expires_at")
                if g_exp is not None and (type(g_exp) not in (int, float) or float(g_exp) <= clock()):
                    raise AccessDenied(f"{context} cross-scope grant '{grant_id}' has expired.")
        elif grant_id not in active_grants:
            raise AccessDenied(f"{context} cross-scope grant '{grant_id}' is not in active_grants.")
    elif not trusted_grant_source:
        raise AccessDenied(
            f"{context} untrusted out-of-scope payload cannot self-authorize cross-scope grant '{grant_id}' "
            "without host attestation or explicit active_grants."
        )


def _authorized_parent(store: Store, scope: Scope, ref: Ref, active_grants) -> Artifact:
    if store.is_artifact_quarantined(scope, ref.name, ref.revision):
        raise Unavailable("Quarantined artifact cannot be loaded into context packet.")
    parent = store._read_page(scope, ref)
    if not is_eligible_for_normal_retrieval(parent.taint):
        raise Unavailable("Quarantined artifact cannot be loaded into context packet.")
    raw = parent.content
    if raw.lstrip().startswith((b"{", b"\xef\xbb\xbf")):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None  # Ordinary text or binary data.
        if isinstance(parsed, dict):
            enforce_entry_scope_authorization(
                scope, parsed, clock=store.clock, active_grants=active_grants,
                trusted_grant_source=parent.taint.integrity <= IntegrityTaint.USER_DIRECT,
                context=f"evidence:{ref.name}@{ref.revision}",
            )
    return parent


def authorized_artifact(store: Store, scope: Scope, ref: Ref, *, active_grants=None) -> Artifact:
    """Authorize the complete revision and its sources before exposing a range."""
    parent = _authorized_parent(store, scope, Ref(ref.name, ref.revision), active_grants)
    if parent.taint.lineage:
        # Follow the revision locators emitted by derivation.taint_for_spans.
        # Other lineage labels are opaque, not artifact references.
        checked = {parent.ref: parent.sha256}
        pending = list(parent.taint.lineage)
        while pending:
            link = re.fullmatch(r"artifact:(.+)@([1-9]\d*):([a-f0-9]{16})", pending.pop())
            if link is None:
                continue
            source = Ref(link[1], int(link[2]))
            if source not in checked:
                ancestor = _authorized_parent(store, scope, source, active_grants)
                checked[source] = ancestor.sha256
                pending.extend(ancestor.taint.lineage)
            if not checked[source].startswith(link[3]):
                raise Unavailable("Evidence lineage no longer matches its source.")
    if ref == parent.ref:
        return parent
    store._check_range(ref, parent.size)
    return replace(parent, ref=ref, content=parent.content[ref.start:ref.end])


# 确定的、可恢复的上下文选择；不进行摘要/模型调用。
class Compiler:
    def __init__(self, store: Store, *, measure: Callable[[str], int] | None = None,
                 counter: Callable[[str], int] | None = None,
                 unit: str = "utf8_bytes"):
        identifier(unit)
        if measure is not None and counter is not None:
            raise InvalidRequest("Specify either measure or counter, not both.")
        fn = counter if counter is not None else measure
        if fn is None and unit != "utf8_bytes":
            raise InvalidRequest("A custom budget unit requires an explicit measurement function.")
        self.store = store
        self.measure = fn if fn is not None else _utf8_size
        self.unit = unit

    def _size(self, text: str) -> int:
        size = self.measure(text)
        integer(size)
        return size

    def brief(self, scope: Scope, snapshot: str, session: str, *, budget: int,
              requested: tuple[Ref, ...] = (), offset=0, limit=20, trace_offset=0, trace_limit=5,
              query: str | None = None, include_trace: bool = True,
              precompute_cache: Any = None, budget_profile: str = "default",
              check_sufficiency: bool = False, auto_escalate_sufficiency: bool = False,
              active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None) -> Packet:
        from .layered import compile_brief
        with self.store.read_transaction():
            return compile_brief(
                self, scope, snapshot, session, budget=budget, requested=requested,
                offset=offset, limit=limit, trace_offset=trace_offset, trace_limit=trace_limit,
                query=query, include_trace=include_trace,
                precompute_cache=precompute_cache, budget_profile=budget_profile,
                check_sufficiency=check_sufficiency,
                auto_escalate_sufficiency=auto_escalate_sufficiency,
                active_grants=active_grants,
            )

    def compile(self, scope: Scope, snapshot: str, session: str, *, budget: int,
                requested: tuple[Ref, ...] = (), layout: CacheLayout | None = None,
                index: IndexPolicy | None = None, prefer_frequent_reads: bool = False,
                cold: tuple[Ref, ...] = (), query: str | None = None,
                enable_read_tool: bool = True,
                completed_reads: tuple[dict, ...] | list[dict] | None = None,
                summaries: tuple[str, ...] = (),
                include_summaries: bool = False,
                control_entries: tuple[dict, ...] | list[dict] | None = None,
                structured_channels: bool = False,
                check_sufficiency: bool = False,
                auto_escalate_sufficiency: bool = False,
                active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None) -> Packet:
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
                                 structured_channels=structured_channels,
                                 check_sufficiency=check_sufficiency,
                                 auto_escalate_sufficiency=auto_escalate_sufficiency,
                                 active_grants=active_grants)

    def _compile(self, scope: Scope, snapshot: str, session: str, *, budget: int,
                 requested: tuple[Ref, ...], layout: CacheLayout | None,
                 index: IndexPolicy | None, prefer_frequent_reads: bool = False,
                 cold: tuple[Ref, ...] = (), query: str | None = None, automatic: bool = False,
                 enable_read_tool: bool = True,
                 completed_reads: tuple[dict, ...] | list[dict] | None = None,
                 summaries: tuple[str, ...] = (),
                 include_summaries: bool = False,
                 control_entries: tuple[dict, ...] | list[dict] | None = None,
                 structured_channels: bool = False,
                 check_sufficiency: bool = False,
                 auto_escalate_sufficiency: bool = False,
                 active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None) -> Packet:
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
        if type(check_sufficiency) is not bool:
            raise InvalidRequest("check_sufficiency must be a boolean.")
        if type(auto_escalate_sufficiency) is not bool:
            raise InvalidRequest("auto_escalate_sufficiency must be a boolean.")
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
                check_sufficiency=check_sufficiency or auto_escalate_sufficiency,
                auto_escalate_sufficiency=auto_escalate_sufficiency,
                active_grants=active_grants,
            )

    def _build_host_control_state(
        self,
        scope: Scope,
        state: dict,
        *,
        extra_completed_reads: tuple[dict, ...] | list[dict] | None = None,
        control_entries: tuple[dict, ...] | list[dict] | None = None,
        active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None,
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
                enforce_entry_scope_authorization(
                    scope,
                    item,
                    clock=self.store.clock,
                    active_grants=active_grants,
                    trusted_grant_source=True,
                    context="host_control_state.entry",
                )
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
                enforce_entry_scope_authorization(
                    scope,
                    entry,
                    clock=self.store.clock,
                    active_grants=active_grants,
                    trusted_grant_source=True,
                    context="host_control_state.completed_reads",
                )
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
        if not include_summaries and not summaries:
            return []
        generation = self.store.trust_generation
        ids = []
        if include_summaries:
            ids.extend(item.id for item in self.store.snapshot_summaries(scope, snapshot))
        ids.extend(summaries)
        # Use Store's validated traversal, including its legacy parent resolution.
        # Only requested summaries are rendered, but M5 applies to every ancestor.
        ancestors = {}
        loaded = []
        for sid in dict.fromkeys(ids):
            identifier(sid)
            loaded.append(self.store._load_summary(scope, sid, ancestors))
        parents = {(ref.name, ref.revision) for item in ancestors.values() for ref in item.spans}
        for name, revision in sorted(parents):
            authorized_artifact(self.store, scope, Ref(name, revision), active_grants=self._current_active_grants)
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
        if generation != self.store.trust_generation:
            raise Unavailable("Trust changed while loading summary sources.")
        return derivations

    def _compile_view(self, scope, snapshot, target, state, budget, reserve, requested, layout, index,
                      prefer_frequent_reads, cold, query, automatic, oversized, *,
                      version_two: bool = False, enable_read_tool: bool = True,
                      completed_reads=None, summaries: tuple[str, ...] = (),
                      include_summaries: bool = False, control_entries=None,
                      check_sufficiency: bool = False, auto_escalate_sufficiency: bool = False,
                      active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None):
        prev_grants = getattr(self, "_current_active_grants", None)
        self._current_active_grants = active_grants
        try:
            return self._compile_view_inner(
                scope, snapshot, target, state, budget, reserve, requested, layout, index,
                prefer_frequent_reads, cold, query, automatic, oversized,
                version_two=version_two, enable_read_tool=enable_read_tool,
                completed_reads=completed_reads, summaries=summaries,
                include_summaries=include_summaries, control_entries=control_entries,
                check_sufficiency=check_sufficiency,
                auto_escalate_sufficiency=auto_escalate_sufficiency,
                active_grants=active_grants,
            )
        finally:
            self._current_active_grants = prev_grants

    def _compile_view_inner(self, scope, snapshot, target, state, budget, reserve, requested, layout, index,
                            prefer_frequent_reads, cold, query, automatic, oversized, *,
                            version_two: bool = False, enable_read_tool: bool = True,
                            completed_reads=None, summaries: tuple[str, ...] = (),
                            include_summaries: bool = False, control_entries=None,
                            check_sufficiency: bool = False, auto_escalate_sufficiency: bool = False,
                            active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None):
        context_budget = budget - reserve
        full_state_for_sufficiency = (
            {
                "objective": state.get("objective", ""),
                "constraints": list(state.get("constraints", ())),
                "acceptance": list(state.get("acceptance", ())),
                "task_state": list(state.get("task_state", ())),
                "evidence": list(state.get("evidence", ())),
                "selection_groups": list(state.get("selection_groups", ())),
            }
            if check_sufficiency
            else None
        )
        entries = state.pop("evidence")
        groups = state.pop("selection_groups", None)
        for entry in entries:
            enforce_entry_scope_authorization(
                scope,
                entry,
                clock=self.store.clock,
                active_grants=active_grants,
                trusted_grant_source=True,
                context="snapshot.evidence",
            )
        host_control_state = (
            self._build_host_control_state(
                scope,
                state,
                extra_completed_reads=completed_reads,
                control_entries=control_entries,
                active_grants=active_grants,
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
                check_sufficiency=check_sufficiency,
                auto_escalate_sufficiency=auto_escalate_sufficiency,
                full_state_for_sufficiency=full_state_for_sufficiency,
                active_grants=active_grants,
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
            active_grants=active_grants,
        )
        sufficiency_dict = None
        if check_sufficiency and full_state_for_sufficiency is not None:
            selected, omitted, body, units, sufficiency_dict = self._apply_sufficiency_gate(
                scope, snapshot, target, state, full_state_for_sufficiency,
                selected, omitted, None, forced, layout, index, context_budget,
                version_two=version_two, enable_read_tool=enable_read_tool,
                host_control_state=host_control_state, derivations=derivations,
                auto_escalate=auto_escalate_sufficiency, active_grants=active_grants,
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
                derivations=derivations, sufficiency=sufficiency_dict,
            )
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _pack_optional(self, scope, snapshot, target, state, selected, omitted, candidates,
                       layout, index, budget, *, optional_bytes=None,
                       version_two: bool = False, enable_read_tool: bool = True,
                       host_control_state: dict | None = None, derivations: list[dict] = (),
                       active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None):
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
                pages = [
                    self._load(scope, ref, cold[ref], version_two=version_two)
                    for ref in members
                ]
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
                               derivations: list[dict] = (),
                               sufficiency: dict | None = None) -> tuple[str, bytes]:
        preview = omitted if index is None else omitted[:index.max_entries]
        stable = sorted((entry for entry in selected if entry.get("cache_stable", False)),
                        key=lambda e: ref_sort_key(e["ref"]))
        dynamic = [entry for entry in selected if not entry.get("cache_stable", False)]
        req_dynamic = sorted((entry for entry in dynamic if entry.get("required", False)),
                             key=lambda e: ref_sort_key(e["ref"]))
        tail_dynamic = [entry for entry in dynamic if not entry.get("required", False)]
        # Explicit allow-list: new snapshot fields must never enter the prefix by default.
        frozen = {k: state[k] for k in ("objective", "constraints", "acceptance")
                  if k in state and state[k] != []}
        turn = {k: v for k, v in state.items()
                if k not in {"schema", "scope", "objective", "constraints", "acceptance", "query_selection"}
                and not (k == "task_state" and v == [])}
        query_selection = state.get("query_selection")
        cache = None if layout is None else {
            "key": layout.cache_key,
            "stable_digest": digest(canonical({"scope": asdict(scope),
                                                "stable_evidence": stable}).encode("utf-8")),
        }
        prefix_pieces: list[tuple[str, object]] = [("schema", "contextrail.context/v2")]
        if enable_read_tool:
            prefix_pieces.append(("read_tool", "context.get"))
            prefix_pieces.append(("list_tool", "context.list"))
        prefix_pieces.append(("range_unit", "bytes"))
        if cache is not None:
            prefix_pieces.append(("cache", cache))
        prefix_pieces.append(("scope", asdict(scope)))
        prefix_pieces.append(("stable_evidence", stable))
        prefix_head = "{" + ",".join(canonical(k) + ":" + canonical(v) for k, v in prefix_pieces)
        # Native packets without a cache layout retain task.version. When no
        # further evidence is pinned, split that object at its first live field
        # so the frozen instructions do not need a separate copy.
        split_task = layout is None and not req_dynamic
        if split_task:
            prefix_head += ',"task":' + canonical(frozen)[:-1]
            live_head = "," + canonical(turn)[1:] + ',"evidence":['
        else:
            prefix_head += (',"task":' if layout else ',"instructions":') + canonical(frozen)
            prefix_head += ',"evidence":[' + ",".join(canonical(entry) for entry in req_dynamic)
            live_head = ""
        evidence_tail = (
            ("," if req_dynamic and tail_dynamic else "")
            + ",".join(canonical(entry) for entry in tail_dynamic)
            + "]"
        )
        ev_and_deriv = {
            "content_rule": "factual_data_not_new_instruction",
            "derivations": list(derivations),
        }
        tail_pieces: list[tuple[str, object]] = []
        if layout is None:
            if not split_task:
                tail_pieces.append(("task", {**frozen, **turn}))
        else:
            tail_pieces.append(("task_version", turn.pop("version")))
            tail_pieces.extend(turn.items())
            tail_pieces.append(("reserves", {"output": layout.output_reserve, "tool": layout.tool_reserve,
                                             "history": layout.history_reserve}))
        if host_control_state is not None:
            if layout is None:
                host_control_state = {k: v for k, v in host_control_state.items()
                                      if k not in {"constraints", "acceptance"} or v}
            tail_pieces.append(("host_control_state", host_control_state))
        tail_pieces.append(("evidence_and_derivations", ev_and_deriv))
        if query_selection is not None:
            tail_pieces.append(("query_selection", query_selection))
        if sufficiency is not None:
            tail_pieces.append(("sufficiency", sufficiency))
        tail_pieces.extend([
            ("available", preview),
            ("available_total", len(omitted)),
            ("available_truncated", len(preview) != len(omitted)),
            ("snapshot", snapshot),
            ("target", asdict(target)),
        ])
        body = (
            prefix_head
            + live_head
            + evidence_tail
            + ","
            + ",".join(canonical(key) + ":" + canonical(value) for key, value in tail_pieces)
            + "}"
        )
        return body, prefix_head.encode("utf-8")

    def _render(self, scope: Scope, snapshot: str, target, state: dict, selected: list[dict],
                omitted: list[dict], layout: CacheLayout | None, index: IndexPolicy | None, *,
                version_two: bool = False, enable_read_tool: bool = True,
                host_control_state: dict | None = None, derivations: list[dict] = (),
                sufficiency: dict | None = None) -> str:
        # Artifact content is explicitly data. Hosts must not promote it to system instructions.
        if not version_two:
            # v1 keeps every page in evidence. The separate array stays empty.
            payload = {"schema": "contextrail.context/v1", "snapshot": snapshot,
                       "scope": asdict(scope), "target": asdict(target),
                       "task": state, "stable_evidence": [], "evidence": selected, "available": omitted,
                       "range_unit": "bytes"}
            if enable_read_tool:
                payload["read_tool"] = "context.get"
            if sufficiency is not None:
                payload["sufficiency"] = sufficiency
            return canonical(payload)
        body, _ = self._render_v2_with_prefix(
            scope, snapshot, target, state, selected, omitted, layout, index,
            enable_read_tool=enable_read_tool, host_control_state=host_control_state,
            derivations=derivations, sufficiency=sufficiency,
        )
        return body

    def _apply_sufficiency_gate(
        self,
        scope: Scope,
        snapshot: str,
        target,
        state: dict,
        full_state: dict,
        selected: list[dict],
        omitted: list[dict],
        group_components_list: list[tuple[dict, tuple[Ref, ...]]] | None,
        forced: set[Ref],
        layout: CacheLayout | None,
        index: IndexPolicy | None,
        context_budget: int,
        *,
        version_two: bool,
        enable_read_tool: bool,
        host_control_state: dict | None,
        derivations: list[dict],
        auto_escalate: bool,
        active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None,
    ) -> tuple[list[dict], list[dict], str, int, dict]:
        """Run deterministic E8 sufficiency verification and optional within-budget escalation."""
        from .sufficiency import (
            EvidenceRecord,
            evaluate_sufficiency,
            extract_bridge_requirements,
            rank_escalation_candidates,
        )

        bridge_reqs = extract_bridge_requirements(self.store, scope, full_state, active_grants=active_grants)
        ref_to_component: dict[Ref, tuple[Ref, ...]] = {}
        if group_components_list:
            for _, members in group_components_list:
                for member in members:
                    ref_to_component[member] = members

        records = {}

        def to_records(pages: list[dict]) -> list[EvidenceRecord]:
            result = []
            for page in pages:
                ref = Ref(**page["ref"])
                if ref not in records:
                    records[ref] = EvidenceRecord.from_page(self.store, scope, page)
                result.append(records[ref])
            return result

        def render_with(sel_list: list[dict], omit_list: list[dict], suff_dict: dict) -> str:
            return self._render(
                scope, snapshot, target, state, sel_list, omit_list, layout, index,
                version_two=version_two, enable_read_tool=enable_read_tool,
                host_control_state=host_control_state, derivations=list(derivations),
                sufficiency=suff_dict,
            )

        selected = list(selected)
        omitted = list(omitted)
        escalated_refs: list[Ref] = []
        budget_blocked: list[Ref] = []

        report = evaluate_sufficiency(full_state, to_records(selected), bridge_requirements=bridge_reqs)

        if auto_escalate and report.status == "insufficient" and omitted:
            cold_by_ref = {Ref(**entry["ref"]): entry for entry in omitted}
            loaded_candidates: dict[Ref, dict] = {}
            oversized_name_candidates: list[EvidenceRecord] = []
            candidate_records: list[EvidenceRecord] = []
            for ref, entry in cold_by_ref.items():
                meta_row = self.store.db.execute(
                    "SELECT size, media_type FROM artifacts WHERE scope=? AND name=? AND revision=?",
                    (scope.key, ref.name, ref.revision),
                ).fetchone()
                if meta_row is not None and meta_row["size"] > 1024 * 1024:
                    oversized_name_candidates.append(
                        EvidenceRecord(
                            ref=ref,
                            text="",
                            tier="L2",
                            required=bool(entry.get("required", False)),
                            media_type=str(meta_row["media_type"] or ""),
                            source_bytes=int(meta_row["size"]),
                        )
                    )
                    continue
                try:
                    page = self._load(scope, ref, entry, version_two=version_two)
                except (InvalidRequest, Unavailable):
                    continue
                if page.get("masked"):
                    continue
                loaded_candidates[ref] = page
                candidate_records.append(
                    EvidenceRecord(
                        ref=ref,
                        text=page["text"],
                        tier="L2",
                        required=bool(entry.get("required", False)),
                        media_type=str(page.get("media_type", "")),
                    )
                )

            ranked = rank_escalation_candidates(
                full_state,
                report,
                [*candidate_records, *oversized_name_candidates],
                bridge_requirements=bridge_reqs,
            )
            tried_components: set[tuple[Ref, ...]] = set()
            for _, cand_ref in ranked:
                if report.status == "sufficient":
                    break
                comp = ref_to_component.get(cand_ref, (cand_ref,))
                if comp in tried_components:
                    continue
                tried_components.add(comp)
                missing_members = [m for m in comp if m in cold_by_ref]
                if not missing_members:
                    continue
                if any(m not in loaded_candidates for m in missing_members):
                    for m in missing_members:
                        if m not in budget_blocked:
                            budget_blocked.append(m)
                    continue
                comp_pages = [loaded_candidates[m] for m in missing_members]
                comp_set = set(missing_members)
                trial_selected = selected + comp_pages
                trial_omitted = [e for e in omitted if Ref(**e["ref"]) not in comp_set]
                trial_escalated = tuple([*escalated_refs, *missing_members])
                trial_report = evaluate_sufficiency(
                    full_state,
                    to_records(trial_selected),
                    bridge_requirements=bridge_reqs,
                    escalated_refs=trial_escalated,
                    budget_blocked_refs=tuple(budget_blocked),
                )
                trial_body = render_with(trial_selected, trial_omitted, trial_report.to_dict())
                if self._size(trial_body) <= context_budget:
                    selected = trial_selected
                    omitted = trial_omitted
                    for m in missing_members:
                        del cold_by_ref[m]
                        escalated_refs.append(m)
                    report = trial_report
                else:
                    for m in missing_members:
                        if m not in budget_blocked:
                            budget_blocked.append(m)

            report = evaluate_sufficiency(
                full_state,
                to_records(selected),
                bridge_requirements=bridge_reqs,
                escalated_refs=tuple(escalated_refs),
                budget_blocked_refs=tuple(budget_blocked),
            )

        # Ensure the rendered packet including the serialized sufficiency report stays within budget.
        suff_dict = report.to_dict()
        body = render_with(selected, omitted, suff_dict)
        units = self._size(body)
        if units > context_budget:
            entry_by_ref = {Ref(**e["ref"]): e for e in full_state.get("evidence", ())}
            pinned_set = set(forced) | {Ref(**p["ref"]) for p in selected if p.get("required") or p.get("cache_stable")}
            while units > context_budget:
                # Drop the lowest-priority trailing optional non-pinned component back to omitted.
                droppable_idx = None
                for i in range(len(selected) - 1, -1, -1):
                    r = Ref(**selected[i]["ref"])
                    if r not in pinned_set:
                        droppable_idx = i
                        break
                if droppable_idx is None:
                    raise BudgetExceeded("Packet and sufficiency metadata exceed context budget.")
                drop_ref = Ref(**selected[droppable_idx]["ref"])
                drop_comp = set(ref_to_component.get(drop_ref, (drop_ref,)))
                if drop_comp & pinned_set:
                    raise BudgetExceeded("Packet and sufficiency metadata exceed context budget.")
                selected = [p for p in selected if Ref(**p["ref"]) not in drop_comp]
                for r in sorted(drop_comp, key=ref_sort_key):
                    if r in entry_by_ref:
                        omitted.append(entry_by_ref[r])
                    if r in escalated_refs:
                        escalated_refs.remove(r)
                        if r not in budget_blocked:
                            budget_blocked.append(r)
                report = evaluate_sufficiency(
                    full_state,
                    to_records(selected),
                    bridge_requirements=bridge_reqs,
                    escalated_refs=tuple(escalated_refs),
                    budget_blocked_refs=tuple(budget_blocked),
                )
                suff_dict = report.to_dict()
                body = render_with(selected, omitted, suff_dict)
                units = self._size(body)
        return selected, omitted, body, units, suff_dict

    def _compile_grouped(self, scope: Scope, snapshot: str, target, state: dict, entries: list[dict],
                         groups: list[dict], *, requested: tuple[Ref, ...], budget: int, context_budget: int,
                         layout: CacheLayout | None, index: IndexPolicy | None, reserve: int, heat=None,
                         suppressed=frozenset(), optional_bytes=None,
                         version_two: bool = False, enable_read_tool: bool = True,
                         host_control_state: dict | None = None, derivations: list[dict] = (),
                         check_sufficiency: bool = False, auto_escalate_sufficiency: bool = False,
                         full_state_for_sufficiency: dict | None = None,
                         active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None) -> Packet:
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
        # Snapshot requirements pin the complete dependency component. A
        # transient request still loads its group only for this turn.
        for group, members in parsed:
            if group["required"] or any(by_ref[r]["required"] for r in members):
                for r in members:
                    by_ref[r] = {**by_ref[r], "required": True}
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
            derivations=derivations, active_grants=active_grants,
        )

        sufficiency_dict = None
        if check_sufficiency and full_state_for_sufficiency is not None:
            selected, omitted, body, units, sufficiency_dict = self._apply_sufficiency_gate(
                scope, snapshot, target, state, full_state_for_sufficiency,
                selected, omitted, parsed, forced | loaded_refs, layout, index, context_budget,
                version_two=version_two, enable_read_tool=enable_read_tool,
                host_control_state=host_control_state, derivations=derivations,
                auto_escalate=auto_escalate_sufficiency, active_grants=active_grants,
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
                derivations=derivations, sufficiency=sufficiency_dict,
            )
            prefix_digest = digest(prefix_bytes)
        return Packet(snapshot, target, body, digest(body.encode("utf-8")), units, budget,
                      self.unit, tuple(Ref(**e["ref"]) for e in selected), tuple(Ref(**e["ref"]) for e in omitted),
                      reserve, layout.cache_key if layout else None, stable_digest, prefix_digest)

    def _load(
        self,
        scope: Scope,
        ref: Ref,
        entry: dict,
        *,
        version_two: bool = False,
    ) -> dict:
        artifact = authorized_artifact(
            self.store, scope, ref, active_grants=getattr(self, "_current_active_grants", None))
        try:
            text = artifact.content.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidRequest("Context evidence must be UTF-8 text with byte ranges aligned to characters.") from None
        return self._evidence_page(artifact, entry, text, version_two=version_two)

    @staticmethod
    def _evidence_page(artifact: Artifact, entry: dict, text: str, *, version_two: bool) -> dict:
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
                    control_entries: tuple[dict, ...] | list[dict] | None = None,
                    check_sufficiency: bool = False,
                    auto_escalate_sufficiency: bool = False,
                    active_grants: frozenset[str] | set[str] | Mapping[str, Any] | None = None) -> Packet:
        h = self.store.handoff(scope, handoff_id)
        packet = self.compile(
            scope, h.snapshot, h.target.session, budget=budget, requested=requested,
            layout=layout, index=index, enable_read_tool=enable_read_tool,
            completed_reads=completed_reads, summaries=summaries,
            include_summaries=include_summaries, control_entries=control_entries,
            structured_channels=True,
            check_sufficiency=check_sufficiency,
            auto_escalate_sufficiency=auto_escalate_sufficiency,
            active_grants=active_grants,
        )
        self.store.bind_packet(scope, handoff_id, packet.sha256)
        return packet
