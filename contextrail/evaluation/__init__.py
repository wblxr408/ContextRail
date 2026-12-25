"""Reproducible API-agent evaluation components for ContextRail.

The package keeps the agent loop intentionally small so that A/B/C/D context
strategy is the measured variable.  It does not contain provider credentials.
"""

from .agent import (
    CODING_STRATEGIES,
    EVAL_STRATEGIES,
    STRATEGIES,
    STRESS_STRATEGIES,
    CodingRun,
    MinimalApiAgent,
    RunResult,
    facts_present,
    run_stress_suite,
    summarize_comparison,
)
from .flatfile import FlatFileWorkspace
from .interrupt_resume import (
    DEFAULT_INTERRUPT_RESUME_TASKS,
    INTERRUPT_STRATEGIES,
    DeterministicCodingFixtureModel,
    InterruptResumeResult,
    InterruptResumeRunner,
    InterruptResumeTask,
    run_interrupt_resume_suite,
)
from .models import DeterministicEvidenceModel, OpenAICompatibleModel
from .report import write_stress_report
from .semantic_ablation import ABLATION_TASKS, AblationTask, SemanticAblation, TaskAblation, run_ablation_suite
from .stats import (
    PairedObservation,
    clustered_paired_bootstrap,
    mcnemar_paired_test,
    noninferiority_test,
    per_task_paired_summary,
    power_analysis,
)
from .tasks import (
    ALL_TASKS,
    DISTRACTOR_TASKS,
    EXTENDED_TASKS,
    HARD_STRESS_TASKS,
    MULTITURN_TASKS,
    PRESSURE_TASKS,
    STRESS_TASKS,
    StressTask,
    TurnShard,
)

__all__ = [
    "ABLATION_TASKS",
    "ALL_TASKS",
    "CODING_STRATEGIES",
    "DEFAULT_INTERRUPT_RESUME_TASKS",
    "DISTRACTOR_TASKS",
    "EVAL_STRATEGIES",
    "EXTENDED_TASKS",
    "HARD_STRESS_TASKS",
    "INTERRUPT_STRATEGIES",
    "MULTITURN_TASKS",
    "PRESSURE_TASKS",
    "STRATEGIES",
    "STRESS_STRATEGIES",
    "STRESS_TASKS",
    "AblationTask",
    "CodingRun",
    "DeterministicCodingFixtureModel",
    "DeterministicEvidenceModel",
    "FlatFileWorkspace",
    "InterruptResumeResult",
    "InterruptResumeRunner",
    "InterruptResumeTask",
    "MinimalApiAgent",
    "OpenAICompatibleModel",
    "PairedObservation",
    "RunResult",
    "SemanticAblation",
    "StressTask",
    "TaskAblation",
    "TurnShard",
    "clustered_paired_bootstrap",
    "facts_present",
    "mcnemar_paired_test",
    "noninferiority_test",
    "per_task_paired_summary",
    "power_analysis",
    "run_ablation_suite",
    "run_interrupt_resume_suite",
    "run_stress_suite",
    "summarize_comparison",
    "write_stress_report",
]
