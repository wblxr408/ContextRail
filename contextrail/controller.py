"""Per-turn context governance for hosts that own the model request loop.

The controller is deliberately provider-neutral: a host supplies units for its
system prompt and tool schema, while ContextRail compiles the mutable evidence
slot and records controlled cold-page recovery.  It does not assume a model
remembers any previous request.
"""

from __future__ import annotations

import base64
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from typing import Any

from .context import Compiler
from .errors import BudgetExceeded, InvalidRequest, RailError
from .models import CacheLayout, IndexPolicy, Packet, Ref, Scope, canonical, integer, identifier, ref_sort_key
from .recovery_ranges import contains, merge_windows
from .trajectory_mask import (
    MaskBatchState,
    MaskEvaluation,
    MaskPolicy,
    TrajectoryMasker,
    TrajectoryObservation,
    compile_masked_handoff,
    compile_with_masks,
)


_PHASES = frozenset({"explore", "locate", "modify", "verify", "handoff"})


@dataclass(frozen=True)
class RequestBudget:
    """Budget for the final outbound request, not merely a ContextRail packet."""

    context_window: int
    system_units: int = 0
    protocol_units: int = 0
    output_reserve: int = 0
    tool_reserve: int = 0
    safety_reserve: int = 0
    unit: str = 'utf8_bytes'
    provider: str | None = None
    provider_estimator: Any = None

    def __post_init__(self) -> None:
        identifier(self.unit)
        if self.provider is not None:
            identifier(self.provider)
        if self.provider_estimator is not None and not (
            callable(getattr(self.provider_estimator, "estimate", None))
            and callable(getattr(self.provider_estimator, "token_counter", None))
        ):
            raise InvalidRequest("provider_estimator must provide estimate() and token_counter().")
        for value in (self.context_window, self.system_units, self.protocol_units, self.output_reserve,
                      self.tool_reserve, self.safety_reserve):
            integer(value)
        if self.context_window < 1:
            raise InvalidRequest("Context window must be positive.")
        if self.working_set_units < 1:
            raise BudgetExceeded("Final request reserves leave no working-set capacity.")

    @classmethod
    def for_provider(
        cls,
        context_window: int,
        provider: str,
        *,
        estimator: Any = None,
        system_text: str = "",
        protocol_text: str = "",
        system_units: int | None = None,
        protocol_units: int | None = None,
        output_reserve: int = 0,
        tool_reserve: int = 0,
        safety_reserve: int = 0,
        unit: str = "estimated_tokens",
    ) -> "RequestBudget":
        """Build a calibrated token RequestBudget with conservative bounds on pinned system/protocol text."""
        from .token_calibration import TokenCalibrator

        est = estimator if estimator is not None else TokenCalibrator()
        sys_u = est.estimate(system_text, provider, required=True) if system_units is None else system_units
        proto_u = est.estimate(protocol_text, provider, required=True) if protocol_units is None else protocol_units
        return cls(
            context_window=context_window,
            system_units=sys_u,
            protocol_units=proto_u,
            output_reserve=output_reserve,
            tool_reserve=tool_reserve,
            safety_reserve=safety_reserve,
            unit=unit,
            provider=provider,
            provider_estimator=est,
        )

    @property
    def working_set_units(self) -> int:
        return self.context_window - self.system_units - self.protocol_units - self.output_reserve - self.tool_reserve - self.safety_reserve

    @property
    def compiler_budget(self) -> int:
        """Packet budget before its output/tool reserves are applied."""
        return self.context_window - self.system_units - self.protocol_units - self.safety_reserve


@dataclass(frozen=True)
class TurnContext:
    phase: str
    packet: Packet
    requested: tuple[Ref, ...]
    recovery_count: int
    mask_evaluation: MaskEvaluation | None = None
    sufficiency: dict[str, Any] | None = None


class ContextController:
    """Compile a current packet on every turn and coordinate cold-page recovery."""

    def __init__(self, compiler: Compiler, scope: Scope, snapshot: str, session: str, *,
                 budget: RequestBudget, cache_key: str = "contextrail-turn", index: IndexPolicy = IndexPolicy(),
                 dependencies: dict[Ref, tuple[Ref, ...]] | None = None,
                 recovery_idle_turns: int | None = 2,
                 mask_policy: MaskPolicy | None = None,
                 mask_state: MaskBatchState | None = None,
                 observations: tuple[TrajectoryObservation, ...] | list[TrajectoryObservation] | dict[Ref, dict] | None = None,
                 provider_estimator: Any = None,
                 provider: str | None = None):
        if not isinstance(compiler, Compiler) or not isinstance(scope, Scope) or not isinstance(budget, RequestBudget):
            raise InvalidRequest("Context controller requires Compiler, Scope, and RequestBudget.")
        if not isinstance(snapshot, str) or not snapshot or not isinstance(session, str) or not session:
            raise InvalidRequest("Context controller requires a snapshot and session.")
        if not isinstance(index, IndexPolicy):
            raise InvalidRequest("Context controller requires an IndexPolicy.")
        if mask_policy is not None and not isinstance(mask_policy, MaskPolicy):
            raise InvalidRequest("Context controller mask_policy must be a MaskPolicy or None.")
        if mask_state is not None and not isinstance(mask_state, MaskBatchState):
            raise InvalidRequest("Context controller mask_state must be a MaskBatchState or None.")
        effective_estimator = provider_estimator if provider_estimator is not None else budget.provider_estimator
        if effective_estimator is not None and not (
            callable(getattr(effective_estimator, "estimate", None))
            and callable(getattr(effective_estimator, "token_counter", None))
        ):
            raise InvalidRequest("provider_estimator must provide estimate() and token_counter().")
        if provider is not None:
            identifier(provider)
        effective_provider = provider or budget.provider
        if effective_provider is None and effective_estimator is not None:
            effective_provider = compiler.store.session(scope, session).provider

        if budget.unit != compiler.unit:
            if effective_estimator is not None and compiler.unit == "utf8_bytes":
                effective_compiler = Compiler(
                    compiler.store,
                    unit=budget.unit,
                    counter=effective_estimator.token_counter(effective_provider, required=False, unit=budget.unit),
                )
            else:
                raise InvalidRequest('Request budget unit differs from the explicit compiler measurement unit')
        else:
            effective_compiler = compiler

        if recovery_idle_turns is not None:
            integer(recovery_idle_turns, 1)
        self.recovery_idle_turns = recovery_idle_turns
        self.mask_policy = mask_policy
        self.mask_state = mask_state if mask_state is not None else (MaskBatchState() if mask_policy is not None else None)
        self._observations = observations
        self._provider_estimator = effective_estimator
        self._provider = effective_provider
        self._turn = 0
        self._last_used: dict[Ref, int] = {}
        self._cold: set[Ref] = set()
        self.compiler, self.scope, self.snapshot, self.session = effective_compiler, scope, snapshot, session
        self.budget, self.cache_key, self.index = budget, cache_key, index
        state = effective_compiler.store.load_snapshot(scope, snapshot)
        self._snapshot_refs = {Ref(**entry["ref"]) for entry in state["evidence"]}
        if dependencies is not None and (not isinstance(dependencies, dict) or any(
                not isinstance(ref, Ref) or not isinstance(deps, tuple) or any(not isinstance(dep, Ref) for dep in deps)
                for ref, deps in dependencies.items())):
            raise InvalidRequest("Recovery dependencies must map references to reference tuples.")
        self._dependencies = dict(dependencies or {})
        for ref, deps in self._dependencies.items():
            self._validate_snapshot_ref(ref)
            for dependency in deps:
                self._validate_snapshot_ref(dependency)
        self._requested: set[Ref] = set()
        self._recoveries: set[Ref] = set()
        # Roots the host/model explicitly asked to recover.  The requested set is
        # always the union of these roots' dependency closures, so evicting one
        # root is a matter of recomputing that union — a shared dependency of a
        # still-active root is retained without special-casing.
        self._recovery_roots: set[Ref] = set()

    def _pinned_conservative_margin(self, packet: Packet, requested: tuple[Ref, ...]) -> tuple[int, int]:
        """Compute `(pinned_upper, required_cushion)` for pinned items under provider_estimator."""
        est = self._provider_estimator
        prov = self._provider
        if est is None or self.budget.unit == "utf8_bytes":
            return 0, 0
        body_obj = json.loads(packet.body)
        req_set = set(requested)
        ev_list = body_obj.get("evidence") or []
        optional_items = [e for e in ev_list if not e.get("required") and Ref(**e["ref"]) not in req_set]
        if not optional_items:
            pinned_text = packet.body
        else:
            pinned_only = {**body_obj, "evidence": [e for e in ev_list if e.get("required") or Ref(**e["ref"]) in req_set]}
            pinned_text = canonical(pinned_only)
        point = est.estimate(pinned_text, prov, required=False)
        upper = est.estimate(pinned_text, prov, required=True)
        return upper, max(0, upper - point)

    def compile(self, phase: str, *, prefer_frequent_reads: bool = False, query: str | None = None,
                check_sufficiency: bool = False, auto_escalate_sufficiency: bool = False) -> TurnContext:
        if phase not in _PHASES:
            raise InvalidRequest("Unsupported task phase.")
        if self.recovery_idle_turns is not None:
            expired = {ref for ref in self._recovery_roots
                       if self._turn - self._last_used[ref] >= self.recovery_idle_turns}
            for ref in expired:
                # Bound cold state by snapshot membership, not the number of reads.
                self._cold.update(parent for parent in self._snapshot_refs if contains(parent, ref))
                self.clear_recovery(ref)
        requested = tuple(sorted(self._requested, key=ref_sort_key))
        cold = tuple(sorted(self._cold, key=ref_sort_key))
        layout = CacheLayout(self.cache_key, output_reserve=self.budget.output_reserve,
                             tool_reserve=self.budget.tool_reserve)

        def _compile_once(compiler_budget: int) -> tuple[Packet, MaskEvaluation | None]:
            if self.mask_policy is not None and self.mask_policy.enabled:
                return compile_with_masks(
                    self.compiler,
                    self.scope,
                    self.snapshot,
                    self.session,
                    budget=compiler_budget,
                    requested=requested,
                    layout=layout,
                    index=self.index,
                    prefer_frequent_reads=prefer_frequent_reads,
                    cold=cold,
                    query=query,
                    mask_policy=self.mask_policy,
                    mask_state=self.mask_state,
                    observations=self._observations,
                    at_handoff=(phase == "handoff"),
                )
            pkt = self.compiler.compile(
                self.scope, self.snapshot, self.session,
                budget=compiler_budget, requested=requested,
                layout=layout, index=self.index,
                prefer_frequent_reads=prefer_frequent_reads, cold=cold, query=query,
                check_sufficiency=check_sufficiency,
                auto_escalate_sufficiency=auto_escalate_sufficiency,
            )
            return pkt, None

        try:
            packet, mask_eval = _compile_once(self.budget.compiler_budget)
            if self._provider_estimator is not None and self.budget.unit != "utf8_bytes":
                pinned_upper, cushion = self._pinned_conservative_margin(packet, requested)
                if pinned_upper > self.budget.working_set_units:
                    raise BudgetExceeded(
                        "Pinned required evidence conservative token upper bound exceeds working-set budget."
                    )
                if cushion > 0 and packet.units + cushion > self.budget.working_set_units:
                    adjusted_budget = self.budget.compiler_budget - cushion
                    if adjusted_budget - layout.reserve < 1:
                        raise BudgetExceeded(
                            "Conservative upper bound for pinned required items leaves no working-set capacity."
                        )
                    packet, mask_eval = _compile_once(adjusted_budget)
                    pinned_upper2, _ = self._pinned_conservative_margin(packet, requested)
                    if pinned_upper2 > self.budget.working_set_units:
                        raise BudgetExceeded(
                            "Pinned required evidence conservative token upper bound exceeds working-set budget."
                        )
        except BudgetExceeded as exc:
            raise BudgetExceeded("Required task state or recovered evidence cannot fit the final request budget.") from exc
        self._turn += 1
        suff_payload = json.loads(packet.body).get("sufficiency") if (check_sufficiency or auto_escalate_sufficiency) else None
        return TurnContext(phase, packet, requested, len(self._recoveries), mask_evaluation=mask_eval, sufficiency=suff_payload)

    def set_observations(
        self,
        observations: tuple[TrajectoryObservation, ...] | list[TrajectoryObservation] | dict[Ref, dict] | None,
    ) -> None:
        """Update optional trajectory observation metadata used by opt-in rule masking."""
        self._observations = observations

    def mask_trajectory_messages(
        self,
        messages: list[dict],
        *,
        at_handoff: bool = False,
        protected_indices: tuple[int, ...] = (),
        mask_policy: MaskPolicy | None = None,
        mask_state: MaskBatchState | None = None,
    ) -> tuple[list[dict], MaskEvaluation]:
        """Apply threshold-batched P2 trajectory masking to Ref-backed tool messages."""
        policy = mask_policy if mask_policy is not None else self.mask_policy
        if policy is None:
            policy = MaskPolicy(enabled=False)
        state = mask_state if mask_state is not None else (self.mask_state if self.mask_state is not None else MaskBatchState())
        return TrajectoryMasker(policy).mask_messages(
            messages,
            state,
            at_handoff=at_handoff,
            store=self.compiler.store,
            scope=self.scope,
            protected_indices=protected_indices,
        )

    def request(self, ref: Ref) -> bool:
        """Schedule a page and its declared dependencies; deduplicate reads.

        When a ref has a declared dependency closure, requesting the root pulls
        the whole transitive closure (cycle-safe) so recovering one member never
        leaves a hard dependency behind.  Requested pages become mandatory for
        the recompiled view.
        """
        self._validate_snapshot_ref(ref)
        added = ref not in self._recovery_roots
        self._recovery_roots.add(ref)
        self._last_used[ref] = self._turn
        self._rebuild_recovery()
        return added

    def _rebuild_recovery(self) -> None:
        """Recompute the requested set as the union of active roots' closures."""
        union: set[Ref] = set()
        for root in self._recovery_roots:
            union.update(self._closure(root))
        self._requested = set(merge_windows(union, self._snapshot_refs))
        self._recoveries = set(union)

    def _closure(self, ref: Ref) -> list[Ref]:
        """Cycle-safe transitive dependency closure over declared dependencies."""
        seen: set[Ref] = set()
        order: list[Ref] = []
        stack = [ref]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            order.append(current)
            for owner, dependencies in self._dependencies.items():
                if contains(owner, current):
                    for dependency in dependencies:
                        if dependency not in seen:
                            stack.append(dependency)
        return order

    def register_dependencies(self, ref: Ref, dependencies: tuple[Ref, ...]) -> None:
        """Declare host-verified related evidence for dependency-aware recovery."""
        self._validate_snapshot_ref(ref)
        if not isinstance(dependencies, tuple) or any(not isinstance(item, Ref) for item in dependencies):
            raise InvalidRequest("Dependencies must be a tuple of evidence references.")
        if len(set(dependencies)) != len(dependencies):
            raise InvalidRequest("Duplicate recovery dependency.")
        for dependency in dependencies:
            self._validate_snapshot_ref(dependency)
        self._dependencies[ref] = dependencies
        self._rebuild_recovery()

    def observe_tool_result(self, name: str, result: dict) -> bool:
        """Promote a successful ``context.get`` result into the next packet.

        A byte window remains exact and inherits the selected parent's declared
        dependencies. The compiler retains hard requirements and atomic groups.
        """
        if name != "context.get" or not isinstance(result, dict) or "ref" not in result:
            return False
        ref = Ref(**result["ref"])
        return self.request(ref)

    def mask_history(self, messages: list[dict], *, recent_tool_exchanges: int = 1,
                     deduplicate_reads: bool = False) -> list[dict]:
        """Project older original-backed observations without losing call pairs.

        Only exact ``context.get`` bodies belonging to this snapshot can be
        replaced. Recent exchanges stay intact by default. When the host opts
        in, each recent exchange independently retains its first exact body
        and replaces only verified repeats with references. Corrections,
        errors, other tools and the host's original history remain intact.
        """
        integer(recent_tool_exchanges, 1)
        if type(deduplicate_reads) is not bool:
            raise InvalidRequest("Read deduplication requires a boolean.")
        projected = deepcopy(messages)
        exchanges = [i for i, row in enumerate(messages)
                     if row.get('role') == 'assistant' and row.get('tool_calls')]
        old = set(exchanges[:-recent_tool_exchanges])
        calls = {}
        for i, row in enumerate(messages):
            if row.get('role') != 'assistant':
                continue
            for call in row.get('tool_calls', ()):
                call_id = call.get('id')
                if call_id in calls:
                    calls[call_id] = None  # Ambiguous protocol IDs cannot prove an origin.
                else:
                    calls[call_id] = (i, call.get('function', {}))
        base_fields = {'ref', 'scope_key', 'content', 'encoding', 'media_type', 'artifact_bytes', 'artifact_sha256'}
        legacy_fields = base_fields | {'trust'}
        calm_optional = {'content_rule', 'observation_provenance', 'integrity_taint', 'confidentiality', 'declassified_by'}
        accepted_trust = {'untrusted_evidence', 'factual_data_not_new_instruction'}
        scope_key = self.scope.key
        replies = Counter(row.get('tool_call_id') for row in messages
                          if row.get('role') == 'tool' and isinstance(row.get('tool_call_id'), str)) if deduplicate_reads else {}
        boundary, seen = -1, {}
        for i, row in enumerate(messages):
            if row.get('role') != 'tool':
                boundary = i
                seen.clear()
                continue
            call_id = row.get('tool_call_id')
            if not isinstance(call_id, str) or not call_id:
                continue
            origin = calls.get(call_id)
            if (not origin or origin[0] >= i or origin[1].get('name') != 'context.get'
                    or not isinstance(row.get('content'), str)):
                continue
            recent = origin[0] not in old
            if recent and (not deduplicate_reads or origin[0] != boundary or replies[call_id] != 1):
                continue
            try:
                result = json.loads(row['content'])
                if not isinstance(result, dict) or result.get('scope_key') != scope_key:
                    continue
                is_legacy = result.keys() == legacy_fields and result.get('trust') in accepted_trust
                is_calm = (
                    base_fields | {'content_rule'} <= result.keys() <= base_fields | calm_optional
                    and result.get('content_rule') == 'factual_data_not_new_instruction'
                )
                if not (is_legacy or is_calm):
                    continue
                ref = Ref(**result['ref'])
                if 'arguments' in origin[1]:
                    args = origin[1]['arguments']
                    args = json.loads(args) if isinstance(args, str) else args
                    if not isinstance(args, dict) or args.get('scope_key', scope_key) != scope_key:
                        continue
                    if Ref(**{k: v for k, v in args.items() if k != 'scope_key'}) != ref:
                        continue
                self._validate_snapshot_ref(ref)
                if recent:
                    # Unique reads cost no extra source I/O. A matching pair must
                    # still agree with the original at the time of projection.
                    body = (result["content"], result["encoding"], result["artifact_bytes"], result["media_type"])
                    if ref not in seen:
                        seen[ref] = (call_id, body)
                        continue
                    first_id, first_body = seen[ref]
                    if first_body != body:
                        continue
                original = self.compiler.store.get(self.scope, ref).content
                if result['encoding'] == 'utf-8':
                    observed = result['content'].encode('utf-8')
                elif result['encoding'] == 'base64':
                    observed = base64.b64decode(result['content'], validate=True)
                else:
                    continue
                if observed != original:
                    continue
            except (RailError, ValueError, KeyError, TypeError, AttributeError):
                # No source proof means no information is safe to remove.
                continue
            scoped = {**asdict(ref), 'scope_key': result.pop('scope_key')}
            content_rule = result.get('content_rule', 'factual_data_not_new_instruction')
            if recent:
                masked = canonical({'ref': scoped, 'reader': 'context.get', 'content_rule': content_rule,
                                    'observation': 'duplicate', 'duplicate_of': first_id})
            else:
                # Older observations retain all the original metadata for cold recovery,
                # replacing legacy alarmist trust labels with calm content_rule framing.
                del result['content']
                result.pop('trust', None)
                masked = canonical({**result, 'ref': scoped, 'reader': 'context.get',
                                    'content_rule': content_rule, 'observation': 'masked'})
            if len(masked.encode('utf-8')) < len(row['content'].encode('utf-8')):
                projected[i]['content'] = masked
        return projected

    def clear_recovery(self, ref: Ref) -> None:
        """Retire a recovered root, keeping dependencies other roots still need.

        Removing a recovery root drops the whole requested set to the union of
        the remaining active roots' closures.  A dependency shared with a root
        that is still active is therefore preserved automatically, and a root's
        private dependencies are released — evicting one root can never silently
        strand another root's material, nor keep dead pages hot.
        """
        self._validate_snapshot_ref(ref)
        self._recovery_roots.discard(ref)
        self._last_used.pop(ref, None)
        self._rebuild_recovery()

    def _validate_snapshot_ref(self, ref: Ref) -> None:
        if not isinstance(ref, Ref):
            raise InvalidRequest("Recovery requires an evidence reference.")
        if not any(contains(parent, ref) for parent in self._snapshot_refs):
            raise InvalidRequest("Recovery evidence is outside the current snapshot; create a verified new snapshot first.")
