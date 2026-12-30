"""ContextRail public host SDK."""

from .context import Compiler
from .compaction import CompactionEstimate, CompactionLifecycle, SummaryDraft, validate_summary_draft
from .host import ContextTools
from .models import (Artifact, CacheLayout, Compaction, Handoff, IndexPolicy, Lease, Packet, Ref, RequestUsage,
                     RoutingDecision, RoutingRequest, Scope, Selection, SelectionGroup, Summary, Target, TaskStateItem,
                     UsageRecord)
from .policy import CacheLayoutPolicy, ModelPolicyProvider, UsageLedger
from .store import Store
from typing import TYPE_CHECKING as _TYPE_CHECKING

if _TYPE_CHECKING:
    from .retrieval import (ChunkedEvidenceSelector, ChunkSelectionPlan, LexicalEvidenceSelector, RankedChunk,
                            RankedEvidence, SelectionPlan)
    from .chunking import EvidenceChunk, StructuralChunker, selections_for_chunks, uncovered_spans
    from .semantic import (EvidenceGroup, EvidenceRelation, LexicalCohesionRanker, RankedCandidate, RankingResult,
                           SemanticAnalyzer, SemanticIndex, SemanticIndexDraft, SemanticNode, SemanticPlan,
                           SemanticPlanner, SemanticRanker, SourceDocument, StructuralSemanticAnalyzer, build_index,
                           node_texts, validate_index)
    from .controller import ContextController, RequestBudget, TurnContext

# A read-only connection needs neither the model controller nor structural
# ranking at handshake. Keep the same package-level classes and functions.
_LAZY = {
    name: module for module, names in {
        'controller': 'ContextController RequestBudget TurnContext',
        'chunking': 'EvidenceChunk StructuralChunker selections_for_chunks uncovered_spans',
        'retrieval': ('ChunkedEvidenceSelector ChunkSelectionPlan LexicalEvidenceSelector RankedChunk '
                      'RankedEvidence SelectionPlan'),
        'semantic': ('EvidenceGroup EvidenceRelation LexicalCohesionRanker RankedCandidate RankingResult '
                     'SemanticAnalyzer SemanticIndex SemanticIndexDraft SemanticNode SemanticPlan '
                     'SemanticPlanner SemanticRanker SourceDocument StructuralSemanticAnalyzer build_index '
                     'node_texts validate_index'),
    }.items() for name in names.split()
}


def __getattr__(name):
    if name not in _LAZY:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    from importlib import import_module
    value = getattr(import_module('.' + _LAZY[name], __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()).union(_LAZY))


__all__ = ["Artifact", "CacheLayout", "CacheLayoutPolicy", "Compaction", "CompactionLifecycle", "Compiler",
           "ContextController", "ContextTools", "Handoff", "IndexPolicy", "Lease", "ModelPolicyProvider", "Packet", "Ref",
           "ChunkedEvidenceSelector", "ChunkSelectionPlan", "CompactionEstimate", "EvidenceChunk", "RankedChunk", "RankedEvidence",
           "RoutingDecision", "RoutingRequest", "Scope", "Selection", "SelectionGroup", "SelectionPlan", "StructuralChunker",
           "LexicalEvidenceSelector", "selections_for_chunks", "uncovered_spans", "Store", "Summary", "SummaryDraft", "Target",
           "TaskStateItem", "RequestBudget", "TurnContext", "validate_summary_draft",
           "EvidenceGroup", "EvidenceRelation", "LexicalCohesionRanker", "RankedCandidate", "RankingResult",
           "SemanticAnalyzer", "SemanticIndex", "SemanticIndexDraft", "SemanticNode", "SemanticPlan", "SemanticPlanner",
           "SemanticRanker", "SourceDocument", "StructuralSemanticAnalyzer", "build_index", "node_texts", "validate_index",
           "UsageLedger", "UsageRecord", "RequestUsage"]
__version__ = "0.1.0"
