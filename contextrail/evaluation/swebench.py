"""Benchmark manifest bridge for SWE-bench Verified and anti-contamination sets.

This module intentionally does not reimplement SWE-bench's Docker verifier.
It freezes a legacy eight-instance SWE-bench Verified slice WITH explicit
contamination/audit caveats (citing OpenAI's Verified audit) AND provides
agent-safe manifest schemas and loaders for anti-contamination sets such as
``swebench_pro_public``, ``verified_mini``, and custom post-cutoff manifests.
Gold fields (``patch``, ``test_patch``, ``FAIL_TO_PASS``, ``PASS_TO_PASS``) are
strictly rejected at load time so benchmark manifests remain agent-safe.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import subprocess
from typing import Iterable


BENCHMARK_MANIFEST_SCHEMA = "contextrail.benchmark-manifest/v1"
BENCHMARK_KINDS = frozenset({"swebench_verified", "swebench_pro_public", "verified_mini", "custom"})
CONTAMINATION_RISKS = frozenset({"low", "low_to_moderate", "moderate", "high", "unknown"})
GOLD_FIELD_NAMES = frozenset({"patch", "test_patch", "gold_patch", "FAIL_TO_PASS", "PASS_TO_PASS"})

OPENAI_VERIFIED_AUDIT_NOTE = (
    "SWE-bench Verified carries documented training-data contamination and test-validity caveats: "
    "OpenAI announced it no longer reports SWE-bench Verified after an audit found >=59.4% of hard "
    "failures involved flawed or underspecified tests alongside training data contamination. "
    "Retain only for legacy comparability; use anti-contamination sets (e.g. swebench_pro_public "
    "or post-cutoff custom manifests) for primary effectiveness claims."
)

VERIFIED_PROVENANCE = {
    "benchmark_id": "swebench_verified_subset",
    "benchmark_kind": "swebench_verified",
    "dataset": "SWE-bench/SWE-bench_Verified",
    "split": "test",
    "contamination_risk": "high",
    "audit_status": "deprecated_for_frontier_claims",
    "audit_note": OPENAI_VERIFIED_AUDIT_NOTE,
    "recommended_alternatives": ["swebench_pro_public", "verified_mini", "custom"],
}


@dataclass(frozen=True)
class SWEbenchInstance:
    instance_id: str
    repo: str
    base_commit: str
    version: str
    environment_setup_commit: str
    difficulty: str
    selection_reason: str
    benchmark_id: str = "swebench_verified_subset"
    contamination_risk: str = "high"
    audit_note: str = OPENAI_VERIFIED_AUDIT_NOTE


@dataclass(frozen=True)
class SWEbenchTaskInput:
    """Public, agent-visible fields from one official Verified row.

    Gold `patch`, `test_patch`, `FAIL_TO_PASS`, and `PASS_TO_PASS` are
    deliberately excluded.  They belong only to the official verifier.
    """

    instance_id: str
    repo: str
    base_commit: str
    version: str
    problem_statement: str
    problem_sha256: str


@dataclass(frozen=True)
class BenchmarkTask:
    """Agent-safe task row shared by anti-contamination and custom manifests."""

    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    version: str = ""
    language: str = "python"
    difficulty: str = "unspecified"
    selection_reason: str = ""
    test_command: str | None = None
    problem_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.instance_id.strip() or not self.repo.strip() or not self.base_commit.strip():
            raise ValueError("BenchmarkTask requires nonempty instance_id, repo, and base_commit.")
        if not self.problem_statement.strip():
            raise ValueError(f"BenchmarkTask {self.instance_id} requires a nonempty problem_statement.")
        expected = sha256(self.problem_statement.encode("utf-8")).hexdigest()
        if not self.problem_sha256:
            object.__setattr__(self, "problem_sha256", expected)
        elif self.problem_sha256 != expected:
            raise ValueError(
                f"Task {self.instance_id} problem_sha256 mismatch: expected {expected}, got {self.problem_sha256}."
            )


@dataclass(frozen=True)
class BenchmarkManifest:
    """Versioned, provenance-tagged benchmark manifest excluding gold fields."""

    schema: str
    benchmark_id: str
    benchmark_kind: str
    dataset: str
    split: str
    contamination_risk: str
    audit_note: str
    cutoff_date: str | None
    gold_fields_excluded: tuple[str, ...]
    tasks: tuple[BenchmarkTask, ...]

    def __post_init__(self) -> None:
        if self.schema != BENCHMARK_MANIFEST_SCHEMA:
            raise ValueError(f"Unsupported benchmark manifest schema: {self.schema!r}")
        if self.benchmark_kind not in BENCHMARK_KINDS:
            raise ValueError(f"Unsupported benchmark_kind: {self.benchmark_kind!r}")
        if self.contamination_risk not in CONTAMINATION_RISKS:
            raise ValueError(f"Unsupported contamination_risk: {self.contamination_risk!r}")
        if not self.benchmark_id.strip() or not self.dataset.strip() or not self.split.strip():
            raise ValueError("Manifest requires nonempty benchmark_id, dataset, and split.")
        if not self.audit_note.strip():
            raise ValueError("Manifest requires an explicit audit_note documenting provenance/caveats.")
        if not self.tasks:
            raise ValueError("Manifest must contain at least one task.")
        ids = [task.instance_id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("Manifest contains duplicate task instance_ids.")


SWE_BENCH_VERIFIED_SUBSET: tuple[SWEbenchInstance, ...] = (
    SWEbenchInstance("astropy__astropy-12907", "astropy/astropy", "d16bfe05a744909de4b27f5875fe0d4ed41ce607", "4.3", "298ccb478e6bf092953bca67a3d29dc6c35f6752", "15 min - 1 hour", "scientific library; medium task"),
    SWEbenchInstance("django__django-10973", "django/django", "ddb293685235fd09e932805771ae97f72e817181", "3.0", "419a78300f7cd27611196e1e464d50fd0385ff27", "15 min - 1 hour", "web framework; cross-module task"),
    SWEbenchInstance("matplotlib__matplotlib-14623", "matplotlib/matplotlib", "d65c9ca20ddf81ef91199e6d819f9d3506ef477c", "3.1", "42259bb9715bbacbbb2abc8005df836f3a7fd080", "15 min - 1 hour", "visualization library; regression-sensitive task"),
    SWEbenchInstance("mwaskom__seaborn-3069", "mwaskom/seaborn", "54cab15bdacfaa05a88fbc5502a5b322d99f148e", "0.12", "d25872b0fc99dbf7e666a91f59bd4ed125186aa1", "15 min - 1 hour", "small repository control"),
    SWEbenchInstance("psf__requests-2931", "psf/requests", "5f7a3a74aab1625c2bb65f643197ee885e3da576", "2.9", "bbeb0001cdc657ac8c7fef98e154229bc392db0e", "15 min - 1 hour", "HTTP client; compatibility task"),
    SWEbenchInstance("pydata__xarray-2905", "pydata/xarray", "7c4e2ac83f7b4306296ff9b7b51aaf016e5ad614", "0.12", "1c198a191127c601d091213c4b3292a8bb3054e1", "15 min - 1 hour", "data library; cross-file task"),
    SWEbenchInstance("pytest-dev__pytest-10051", "pytest-dev/pytest", "aa55975c7d3f6c9f6d7f68accc41bb7cadf0eb9a", "7.2", "572b5657d7ca557593418ce0319fabff88800c73", "15 min - 1 hour", "test framework; self-hosted regression task"),
    SWEbenchInstance("sympy__sympy-11618", "sympy/sympy", "360290c4c401e386db60723ddb0109ed499c9f6e", "1.0", "50b81f9f6be151014501ffac44e5dc6b2416938f", "15 min - 1 hour", "symbolic math; longer codebase"),
)


def write_subset_manifest(path: Path) -> None:
    """Write the fixed task selection with contamination/audit provenance metadata."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([asdict(item) for item in SWE_BENCH_VERIFIED_SUBSET], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_benchmark_manifest(path: Path, manifest: BenchmarkManifest) -> None:
    """Serialize a validated anti-contamination or custom benchmark manifest."""
    payload = asdict(manifest)
    payload["gold_fields_excluded"] = list(manifest.gold_fields_excluded)
    payload["tasks"] = [asdict(task) for task in manifest.tasks]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _string_field(row: dict, key: str, default: str = "") -> str:
    value = row.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"Manifest field {key} must be a string.")
    return value


def _parse_task_row(row: object) -> BenchmarkTask:
    if not isinstance(row, dict):
        raise ValueError("Each manifest task entry must be a JSON object.")
    leaked = sorted(GOLD_FIELD_NAMES.intersection(row.keys()))
    if leaked:
        raise ValueError(f"Manifest task {row.get('instance_id', '?')} leaks gold fields: {leaked}")
    return BenchmarkTask(
        instance_id=_string_field(row, "instance_id"),
        repo=_string_field(row, "repo"),
        base_commit=_string_field(row, "base_commit"),
        problem_statement=_string_field(row, "problem_statement"),
        version=_string_field(row, "version"),
        language=_string_field(row, "language", "python"),
        difficulty=_string_field(row, "difficulty", "unspecified"),
        selection_reason=_string_field(row, "selection_reason"),
        test_command=None if row.get("test_command") is None else _string_field(row, "test_command"),
        problem_sha256=_string_field(row, "problem_sha256"),
    )


def load_benchmark_manifest(path: Path, *, expected_kind: str | None = None) -> BenchmarkManifest:
    """Load and validate an agent-safe benchmark manifest, rejecting leaked gold fields."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Benchmark manifest must be a JSON object.")
    tasks_raw = raw.get("tasks")
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise ValueError("Benchmark manifest must include a nonempty tasks list.")
    excluded = raw.get("gold_fields_excluded", [])
    if not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded):
        raise ValueError("Manifest field gold_fields_excluded must be a list of strings.")
    manifest = BenchmarkManifest(
        schema=_string_field(raw, "schema"),
        benchmark_id=_string_field(raw, "benchmark_id"),
        benchmark_kind=_string_field(raw, "benchmark_kind"),
        dataset=_string_field(raw, "dataset"),
        split=_string_field(raw, "split"),
        contamination_risk=_string_field(raw, "contamination_risk"),
        audit_note=_string_field(raw, "audit_note"),
        cutoff_date=None if raw.get("cutoff_date") is None else _string_field(raw, "cutoff_date"),
        gold_fields_excluded=tuple(excluded),
        tasks=tuple(_parse_task_row(row) for row in tasks_raw),
    )
    if expected_kind is not None and manifest.benchmark_kind != expected_kind:
        raise ValueError(f"Expected benchmark_kind={expected_kind!r}, got {manifest.benchmark_kind!r}.")
    return manifest


def load_swebench_pro_public_manifest(path: Path) -> BenchmarkManifest:
    """Load and validate a ``swebench_pro_public`` anti-contamination manifest."""
    return load_benchmark_manifest(path, expected_kind="swebench_pro_public")


def load_verified_mini_manifest(path: Path) -> BenchmarkManifest:
    """Load and validate a ``verified_mini`` manifest with explicit audit provenance."""
    return load_benchmark_manifest(path, expected_kind="verified_mini")


def load_custom_task_manifest(path: Path) -> BenchmarkManifest:
    """Load and validate a custom (e.g. post-cutoff private) task manifest."""
    return load_benchmark_manifest(path, expected_kind="custom")


def build_verified_manifest(inputs: Iterable[SWEbenchTaskInput]) -> BenchmarkManifest:
    """Wrap agent-safe SWE-bench Verified inputs into a provenance-tagged manifest."""
    by_id = {item.instance_id: item for item in SWE_BENCH_VERIFIED_SUBSET}
    tasks = []
    for row in inputs:
        meta = by_id.get(row.instance_id)
        tasks.append(
            BenchmarkTask(
                instance_id=row.instance_id,
                repo=row.repo,
                base_commit=row.base_commit,
                problem_statement=row.problem_statement,
                version=row.version,
                language="python",
                difficulty=meta.difficulty if meta else "unspecified",
                selection_reason=meta.selection_reason if meta else "",
                problem_sha256=row.problem_sha256,
            )
        )
    return BenchmarkManifest(
        schema=BENCHMARK_MANIFEST_SCHEMA,
        benchmark_id="swebench_verified_subset",
        benchmark_kind="swebench_verified",
        dataset="SWE-bench/SWE-bench_Verified",
        split="test",
        contamination_risk="high",
        audit_note=OPENAI_VERIFIED_AUDIT_NOTE,
        cutoff_date=None,
        gold_fields_excluded=("patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"),
        tasks=tuple(tasks),
    )


def write_predictions(path: Path, patches: Iterable[tuple[str, str]], *, model_name: str,
                      allowed_ids: set[str] | None = None) -> None:
    """Emit the official SWE-bench prediction wire format without gold patches."""
    allowed = allowed_ids if allowed_ids is not None else {item.instance_id for item in SWE_BENCH_VERIFIED_SUBSET}
    seen: set[str] = set()
    rows = []
    for instance_id, patch in patches:
        if instance_id not in allowed:
            raise ValueError(f"Instance is outside the frozen subset: {instance_id}")
        if instance_id in seen:
            raise ValueError(f"Duplicate SWE-bench prediction: {instance_id}")
        seen.add(instance_id)
        rows.append({"instance_id": instance_id, "model_name_or_path": model_name, "model_patch": patch})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def load_verified_subset() -> tuple[SWEbenchTaskInput, ...]:
    """Load and validate the eight selected rows from the official dataset.

    Importing datasets lazily keeps ContextRail's core package free of the
    heavyweight benchmark dependency.  The validation prevents an upstream
    dataset revision from silently changing the pinned benchmark inputs.
    """
    try:
        from datasets import load_dataset
    except ImportError as exc:
        raise RuntimeError("Install the `swebench` extra before loading official task inputs.") from exc
    rows = {str(row["instance_id"]): row for row in load_dataset("SWE-bench/SWE-bench_Verified", split="test")}
    selected: list[SWEbenchTaskInput] = []
    for frozen in SWE_BENCH_VERIFIED_SUBSET:
        row = rows.get(frozen.instance_id)
        if row is None:
            raise RuntimeError(f"Official SWE-bench dataset is missing {frozen.instance_id}.")
        for field, expected in (("repo", frozen.repo), ("base_commit", frozen.base_commit),
                                ("version", frozen.version)):
            actual = str(row.get(field, ""))
            if actual != expected:
                raise RuntimeError(f"Official row drift for {frozen.instance_id}: {field}={actual!r}, expected {expected!r}.")
        problem = str(row.get("problem_statement", ""))
        if not problem:
            raise RuntimeError(f"Official row {frozen.instance_id} has no problem statement.")
        selected.append(SWEbenchTaskInput(frozen.instance_id, frozen.repo, frozen.base_commit, frozen.version,
                                          problem, sha256(problem.encode("utf-8")).hexdigest()))
    return tuple(selected)


def write_official_task_inputs(path: Path, inputs: Iterable[SWEbenchTaskInput]) -> None:
    """Persist only agent-safe task inputs, provenance caveats, and integrity hashes."""
    rows = [asdict(item) for item in inputs]
    expected = [item.instance_id for item in SWE_BENCH_VERIFIED_SUBSET]
    if [row["instance_id"] for row in rows] != expected:
        raise ValueError("Task inputs must be the complete frozen subset in its declared order.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "dataset": "SWE-bench/SWE-bench_Verified",
                "split": "test",
                "contamination_risk": "high",
                "audit_note": OPENAI_VERIFIED_AUDIT_NOTE,
                "provenance": VERIFIED_PROVENANCE,
                "gold_fields_excluded": ["patch", "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS"],
                "tasks": rows,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def verifier_command(predictions: Path, *, run_id: str, report_dir: Path,
                     instance_ids: Iterable[str] | None = None,
                     split_name: str = "verified") -> list[str]:
    """Build the current official CLI command restricted to the selected slice."""
    if not run_id or any(character.isspace() for character in run_id):
        raise ValueError("run_id must be nonempty and contain no whitespace.")
    command = ["swebench", "eval", split_name, "--predictions", str(predictions), "--run-id", run_id,
               "--report-dir", str(report_dir)]
    selected_ids = list(instance_ids) if instance_ids is not None else [item.instance_id for item in SWE_BENCH_VERIFIED_SUBSET]
    for item_id in selected_ids:
        command.extend(("--instance", item_id))
    return command


def environment_status() -> dict[str, bool]:
    """Report the verifier prerequisites, including whether Docker can actually run containers."""
    docker_cli = shutil.which("docker") is not None
    docker_daemon = False
    if docker_cli:
        try:
            probe = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                                   capture_output=True, text=True, timeout=10, check=False)
            docker_daemon = probe.returncode == 0 and bool(probe.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            docker_daemon = False
    return {"docker_cli": docker_cli, "docker_daemon": docker_daemon,
            "swebench_installed": find_spec("swebench") is not None}
