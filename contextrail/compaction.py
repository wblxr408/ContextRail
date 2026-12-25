"""Snapshot-bound compaction lifecycle; hosts provide the actual model call."""

from dataclasses import dataclass,asdict
from typing import Callable

from .errors import AccessDenied, InvalidRequest
from .models import Compaction, Lease, Ref, Scope, Summary
from .store import Store
from .taint import TaintLabel


@dataclass(frozen=True)
class SummaryDraft:
    """An uncommitted summary that validators may reject without data loss."""

    scope: Scope
    snapshot: str
    title: str
    text: str
    spans: tuple[Ref, ...]
    taint: TaintLabel | None = None
    parent_summaries: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompactionEstimate:
    """Host-provided estimate used to avoid lossy compaction with no net gain."""

    future_input_savings: int
    generation_cost: int
    validation_cost: int = 0
    expected_recovery_cost: int = 0

    def __post_init__(self) -> None:
        for value in (self.future_input_savings, self.generation_cost, self.validation_cost,
                      self.expected_recovery_cost):
            if type(value) is not int or value < 0:
                raise InvalidRequest("Compaction estimates must be nonnegative integers.")

    @property
    def net_savings(self) -> int:
        return self.future_input_savings - self.generation_cost - self.validation_cost - self.expected_recovery_cost

    @property
    def worthwhile(self) -> bool:
        return self.net_savings > 0


def validate_summary_draft(store: Store, draft: SummaryDraft) -> TaintLabel:
    """Minimum pre-commit gate: nonempty, current, exact source references and monotonic taint.

    Semantic validators supplied by a host can additionally check required
    numbers, negations, and assertions before this draft becomes durable.
    """
    if not isinstance(draft, SummaryDraft) or not draft.spans:
        raise InvalidRequest("A summary draft requires at least one source span.")
    store.load_snapshot(draft.scope, draft.snapshot)
    for ref in draft.spans:
        store.get(draft.scope, ref)
    from .derivation import taint_for_spans
    derived = taint_for_spans(store, draft.scope, draft.spans, parent_summaries=draft.parent_summaries)
    if draft.taint is not None:
        if not isinstance(draft.taint, TaintLabel):
            raise InvalidRequest("Summary draft taint must be a TaintLabel.")
        if draft.taint.integrity < derived.integrity:
            raise AccessDenied("Summary draft cannot downgrade taint below its source spans.")
    return derived


class CompactionLifecycle:
    """Coordinate prepare/complete/abort around host-generated summary text.

    ``before`` is invoked after a durable prepared record exists. If it fails,
    the record is aborted. ``after`` is an observer: completion has already been
    committed, so observers must be idempotent and must not be correctness gates.
    """

    def __init__(self, store: Store, *, before: Callable[[Compaction], None] | None = None,
                 validate: Callable[[SummaryDraft], None] | None = None,
                 after: Callable[[Summary], None] | None = None):
        self.store = store
        self.before = before
        self.validate = validate
        self.after = after

    def begin(self, scope: Scope, lease: Lease, snapshot: str, *, reason: str) -> Compaction:
        compaction = self.store.begin_compaction(scope, lease, snapshot, reason=reason)
        if self.before is not None:
            try:
                self.before(compaction)
            except BaseException:
                self.store.abort_compaction(scope, lease, compaction.id)
                raise
        return compaction

    @staticmethod
    def should_begin(estimate: CompactionEstimate) -> bool:
        if not isinstance(estimate, CompactionEstimate):
            raise InvalidRequest("Expected a compaction estimate.")
        return estimate.worthwhile

    def begin_if_efficient(self,scope: Scope,lease: Lease,snapshot: str,proposal: dict) -> dict:
        """Explicit host action: keep current, or prepare the original lifecycle.

        This never generates text. Existing manual begin remains an explicit
        host override; no model-facing tool can invoke this mutating entry.
        """
        from .accounting import efficiency
        if not isinstance(proposal,dict) or proposal.get('action')!='compaction':
            raise InvalidRequest('Compaction preparation needs a compaction proposal')
        advice=efficiency(**proposal)
        if advice['decision']!='consider':
            with self.store.read_transaction():
                self.store._lease(scope,lease);self.store.load_snapshot(scope,snapshot)
            return {'status':'kept_current','snapshot':snapshot,'advice':advice,'compaction':None}
        prepared=self.begin(scope,lease,snapshot,reason='efficiency-'+proposal['trigger'])
        return {'status':'prepared','snapshot':snapshot,'advice':advice,'compaction':asdict(prepared)}

    def generate_if_efficient(self, scope: Scope, lease: Lease, snapshot: str, proposal: dict,
                              generate: Callable[[], SummaryDraft]) -> dict:
        """Gate real host generation by net gain and a required semantic validator.

        Costs remain explicit host estimates. Unknown/nonpositive gain keeps
        the current snapshot without invoking the model. A rejected or failed
        draft closes this preparation and keeps the source evidence available.
        """
        if not callable(generate) or not callable(self.validate):
            raise InvalidRequest('Automatic summary generation needs a generator and semantic validator.')
        result = self.begin_if_efficient(scope, lease, snapshot, proposal)
        if result['status'] != 'prepared':
            return result
        compaction_id = result['compaction']['id']
        try:
            draft = generate()
            if not isinstance(draft, SummaryDraft) or draft.scope != scope or draft.snapshot != snapshot:
                raise InvalidRequest('Generated summary must bind the prepared scope and snapshot.')
            summary = self.complete(scope, lease, compaction_id, title=draft.title,
                                    text=draft.text, spans=draft.spans,
                                    parent_summaries=draft.parent_summaries)
        except BaseException:
            # An after-observer may fail after a successful durable completion.
            if self.store.compaction(scope, compaction_id).phase == 'prepared':
                self.abort(scope, lease, compaction_id)
            raise
        return {**result, 'status': 'completed', 'summary': asdict(summary),
                'compaction': asdict(self.store.compaction(scope, compaction_id))}

    def complete(self, scope: Scope, lease: Lease, compaction_id: str, *, title: str,
                 text: str, spans: tuple[Ref, ...], laundering_policy: str = "neutralize",
                 parent_summaries: tuple[str, ...] = ()) -> Summary:
        compaction = self.store.compaction(scope, compaction_id)
        draft = SummaryDraft(scope, compaction.snapshot, title, text, spans,
                             parent_summaries=parent_summaries)
        validate_summary_draft(self.store, draft)
        if self.validate is not None:
            try:self.validate(draft)
            except Exception:
                self.store.reject_compaction_draft(scope,lease,compaction_id,title=title,text=text,spans=spans)
                raise
        summary = self.store.complete_compaction(
            scope, lease, compaction_id, title=title, text=text, spans=spans,
            laundering_policy=laundering_policy, parent_summaries=parent_summaries,
        )
        if self.after is not None:
            self.after(summary)
        return summary

    def abort(self, scope: Scope, lease: Lease, compaction_id: str) -> None:
        self.store.abort_compaction(scope, lease, compaction_id)
