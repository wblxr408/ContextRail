"""Statistical inference, clustered bootstrap, McNemar tests, and power analysis.

All estimators operate on paired evaluation runs using Python's standard library
only.  When multiple probes or repetitions share a task, observations are
clustered by ``cluster_id`` (defaulting to ``task_id``) so standard errors and
bootstrap confidence intervals are not artificially narrowed by within-task
correlation (cf. Anthropic's "Adding Error Bars to Evals").  Missing metrics
stay ``None`` rather than coercing to zero, and fixture runs always carry an
explicit ``mechanism_only`` verdict.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import random
from statistics import NormalDist
from typing import Iterable


_NORMAL = NormalDist()


@dataclass(frozen=True)
class PairedObservation:
    """One paired baseline-versus-treatment binary outcome on a task/probe."""

    task_id: str
    baseline_success: bool
    treatment_success: bool
    cluster_id: str | None = None
    attempt: int = 1
    tier: str = "control"

    @property
    def effective_cluster(self) -> str:
        return self.cluster_id if self.cluster_id is not None else self.task_id


def clustered_paired_bootstrap(
    observations: Iterable[PairedObservation],
    *,
    samples: int = 2_000,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict:
    """Task-clustered percentile bootstrap for treatment-minus-baseline success rate.

    Resamples whole task clusters with replacement rather than flat rows, and
    reports both analytical cluster-robust SE and naive unclustered SE so any
    clustering inflation is directly visible.
    """
    if type(samples) is not int or samples < 100:
        raise ValueError("samples must be an integer >= 100.")
    if not isinstance(confidence, (float, int)) or not 0.0 < float(confidence) < 1.0:
        raise ValueError("confidence must be strictly between 0 and 1.")
    if type(seed) is not int:
        raise ValueError("seed must be an integer.")

    rows = list(observations)
    if not rows:
        return {
            "n_pairs": 0,
            "n_clusters": 0,
            "mean_cluster_size": None,
            "resampling_unit": "cluster",
            "point_estimate": None,
            "ci": None,
            "ci_lower": None,
            "ci_upper": None,
            "bootstrap_se": None,
            "clustered_se": None,
            "unclustered_se": None,
            "se_inflation_factor": None,
            "confidence": float(confidence),
            "samples": samples,
            "seed": seed,
        }

    grouped: dict[str, list[int]] = {}
    for item in rows:
        diff = int(bool(item.treatment_success)) - int(bool(item.baseline_success))
        grouped.setdefault(item.effective_cluster, []).append(diff)

    clusters = [grouped[key] for key in sorted(grouped)]
    flat_all = [diff for cluster in clusters for diff in cluster]
    n_pairs = len(flat_all)
    n_clusters = len(clusters)
    point_estimate = sum(flat_all) / n_pairs

    unclustered_se: float | None = None
    if n_pairs > 1:
        sq_err = sum((diff - point_estimate) ** 2 for diff in flat_all)
        unclustered_se = math.sqrt(sq_err / (n_pairs * (n_pairs - 1)))

    clustered_se: float | None = None
    if n_clusters > 1:
        # Cluster-robust ratio-estimator variance (Liang-Zeger / Anthropic eval SE):
        # Var(d_bar) = (K / (K - 1)) * sum_k (sum_{i in k} (d_i - d_bar))^2 / N^2.
        cluster_residuals = [sum(diff - point_estimate for diff in cluster) for cluster in clusters]
        var_cluster = (n_clusters / (n_clusters - 1)) * (
            sum(residual * residual for residual in cluster_residuals) / (n_pairs * n_pairs)
        )
        clustered_se = math.sqrt(max(0.0, var_cluster))

    se_inflation_factor: float | None = None
    if clustered_se is not None and unclustered_se is not None and unclustered_se > 0.0:
        se_inflation_factor = clustered_se / unclustered_se

    cluster_sums = [sum(cluster) for cluster in clusters]
    cluster_lens = [len(cluster) for cluster in clusters]
    rng = random.Random(seed)
    replicates: list[float] = []
    for _ in range(samples):
        total_diff = 0
        total_count = 0
        for _ in range(n_clusters):
            idx = rng.randrange(n_clusters)
            total_diff += cluster_sums[idx]
            total_count += cluster_lens[idx]
        replicates.append(total_diff / total_count)

    replicates.sort()
    alpha = 1.0 - float(confidence)
    lower = replicates[int((len(replicates) - 1) * (alpha / 2.0))]
    upper = replicates[int((len(replicates) - 1) * (1.0 - alpha / 2.0))]
    boot_mean = sum(replicates) / len(replicates)
    bootstrap_se = (
        math.sqrt(sum((val - boot_mean) ** 2 for val in replicates) / (len(replicates) - 1))
        if len(replicates) > 1
        else 0.0
    )

    return {
        "n_pairs": n_pairs,
        "n_clusters": n_clusters,
        "mean_cluster_size": n_pairs / n_clusters,
        "resampling_unit": "cluster",
        "point_estimate": point_estimate,
        "ci": [lower, upper],
        "ci_lower": lower,
        "ci_upper": upper,
        "bootstrap_se": bootstrap_se,
        "clustered_se": clustered_se,
        "unclustered_se": unclustered_se,
        "se_inflation_factor": se_inflation_factor,
        "confidence": float(confidence),
        "samples": samples,
        "seed": seed,
    }


def per_task_paired_summary(observations: Iterable[PairedObservation]) -> list[dict]:
    """Summarize paired baseline-vs-treatment outcomes per unique task_id."""
    grouped: dict[str, list[PairedObservation]] = {}
    for item in observations:
        grouped.setdefault(item.task_id, []).append(item)
    summary: list[dict] = []
    for task_id in sorted(grouped):
        items = grouped[task_id]
        n = len(items)
        base_ok = sum(1 for item in items if item.baseline_success)
        treat_ok = sum(1 for item in items if item.treatment_success)
        both_pass = sum(1 for item in items if item.baseline_success and item.treatment_success)
        regressions = sum(1 for item in items if item.baseline_success and not item.treatment_success)
        improvements = sum(1 for item in items if not item.baseline_success and item.treatment_success)
        both_fail = sum(1 for item in items if not item.baseline_success and not item.treatment_success)
        summary.append(
            {
                "task_id": task_id,
                "cluster_id": items[0].effective_cluster,
                "tier": items[0].tier,
                "pairs": n,
                "baseline_successes": base_ok,
                "treatment_successes": treat_ok,
                "baseline_rate": base_ok / n,
                "treatment_rate": treat_ok / n,
                "difference": (treat_ok - base_ok) / n,
                "both_pass": both_pass,
                "regressions": regressions,
                "improvements": improvements,
                "both_fail": both_fail,
            }
        )
    return summary


def _exact_binomial_two_sided_p(k: int, n: int) -> float:
    """Exact two-sided p-value for X ~ Binomial(n, 0.5) using log-space combinatorics."""
    if n <= 0:
        return 1.0
    tail = min(k, n - k)
    log_half_n = -n * math.log(2.0)
    lgamma_n1 = math.lgamma(n + 1)
    prob = 0.0
    for j in range(tail + 1):
        log_term = lgamma_n1 - math.lgamma(j + 1) - math.lgamma(n - j + 1) + log_half_n
        prob += math.exp(log_term)
    return min(1.0, 2.0 * prob)


def mcnemar_paired_test(observations: Iterable[PairedObservation]) -> dict:
    """Paired McNemar exact binomial and Edwards continuity-corrected chi-square test."""
    rows = list(observations)
    n_pairs = len(rows)
    n_clusters = len({item.effective_cluster for item in rows})
    if n_pairs == 0:
        return {
            "n_pairs": 0,
            "n_clusters": 0,
            "both_pass": 0,
            "baseline_only": 0,
            "treatment_only": 0,
            "both_fail": 0,
            "discordant_pairs": 0,
            "exact_p_value": None,
            "continuity_corrected_chi2": None,
            "continuity_corrected_p_value": None,
            "uncorrected_chi2": None,
            "uncorrected_p_value": None,
            "cluster_warning": None,
        }

    both_pass = sum(1 for item in rows if item.baseline_success and item.treatment_success)
    baseline_only = sum(1 for item in rows if item.baseline_success and not item.treatment_success)
    treatment_only = sum(1 for item in rows if not item.baseline_success and item.treatment_success)
    both_fail = sum(1 for item in rows if not item.baseline_success and not item.treatment_success)
    discordant = baseline_only + treatment_only

    if discordant == 0:
        exact_p = 1.0
        cc_chi2 = 0.0
        cc_p = 1.0
        raw_chi2 = 0.0
        raw_p = 1.0
    else:
        exact_p = _exact_binomial_two_sided_p(min(baseline_only, treatment_only), discordant)
        diff = abs(baseline_only - treatment_only)
        cc_chi2 = (max(0.0, diff - 1.0) ** 2) / discordant
        cc_p = math.erfc(math.sqrt(cc_chi2 / 2.0))
        raw_chi2 = (diff * diff) / discordant
        raw_p = math.erfc(math.sqrt(raw_chi2 / 2.0))

    cluster_warning = (
        f"McNemar assumes independent pairs ({n_pairs} pairs across {n_clusters} task clusters); "
        "use clustered_bootstrap for inference when probes/attempts share a task."
        if n_pairs > n_clusters
        else None
    )
    return {
        "n_pairs": n_pairs,
        "n_clusters": n_clusters,
        "both_pass": both_pass,
        "baseline_only": baseline_only,
        "treatment_only": treatment_only,
        "both_fail": both_fail,
        "discordant_pairs": discordant,
        "exact_p_value": exact_p,
        "continuity_corrected_chi2": cc_chi2,
        "continuity_corrected_p_value": cc_p,
        "uncorrected_chi2": raw_chi2,
        "uncorrected_p_value": raw_p,
        "cluster_warning": cluster_warning,
    }


def noninferiority_test(
    observations: Iterable[PairedObservation],
    *,
    margin: float = 0.02,
    evidence_kind: str = "provider_api",
    samples: int = 2_000,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict:
    """Clustered bootstrap non-inferiority test with explicit fixture guard.

    Tests H0: (treatment - baseline) <= -margin using the lower bound of the
    task-clustered bootstrap confidence interval.  Whenever ``evidence_kind ==
    "fixture"``, the decision is unconditionally marked ``mechanism_only``.
    """
    if evidence_kind not in {"fixture", "provider_api"}:
        raise ValueError("evidence_kind must be fixture or provider_api.")
    if not isinstance(margin, (float, int)) or not 0.0 <= float(margin) <= 1.0:
        raise ValueError("margin must be between 0 and 1 (e.g. 0.02 for 2pp).")

    margin_val = float(margin)
    rows = list(observations)
    bootstrap = clustered_paired_bootstrap(rows, samples=samples, confidence=confidence, seed=seed)
    mcnemar = mcnemar_paired_test(rows)
    lower_threshold = -margin_val
    bootstrap_noninferior = bootstrap["ci_lower"] is not None and bootstrap["ci_lower"] >= lower_threshold

    if evidence_kind == "fixture":
        verdict = "mechanism_only"
    elif bootstrap["n_pairs"] == 0:
        verdict = "insufficient_data"
    elif bootstrap_noninferior:
        verdict = "noninferior"
    else:
        verdict = "inconclusive_or_inferior"

    return {
        "evidence_kind": evidence_kind,
        "mechanism_only": evidence_kind == "fixture",
        "margin": margin_val,
        "lower_bound_threshold": lower_threshold,
        "bootstrap_noninferior": bootstrap_noninferior,
        "verdict": verdict,
        "bootstrap": bootstrap,
        "mcnemar": mcnemar,
    }


def power_analysis(
    *,
    n_paired_tasks: int,
    target_margin: float = 0.02,
    alpha: float = 0.05,
    power: float = 0.80,
    discordant_rate: float = 0.25,
    two_sided: bool = True,
    mean_cluster_size: float = 1.0,
    intra_cluster_corr: float = 0.0,
) -> dict:
    """Compute MDE for N paired task clusters and required N for a target margin.

    Uses the standard normal approximation for paired binary differences with
    discordant-pair variance ``discordant_rate`` (default 0.25 => paired SD
    0.50).  When multiple probes share a task cluster, cluster-level SD reflects
    the design effect ``1 + (m - 1) * rho`` divided by ``m``.
    """
    if type(n_paired_tasks) is not int or n_paired_tasks < 0:
        raise ValueError("n_paired_tasks must be a nonnegative integer.")
    if not isinstance(target_margin, (float, int)) or not 0.0 < float(target_margin) <= 1.0:
        raise ValueError("target_margin must be in (0, 1].")
    if not isinstance(alpha, (float, int)) or not 0.0 < float(alpha) < 1.0:
        raise ValueError("alpha must be in (0, 1).")
    if not isinstance(power, (float, int)) or not 0.0 < float(power) < 1.0:
        raise ValueError("power must be in (0, 1).")
    if not isinstance(discordant_rate, (float, int)) or not 0.0 < float(discordant_rate) <= 1.0:
        raise ValueError("discordant_rate must be in (0, 1].")
    if not isinstance(mean_cluster_size, (float, int)) or float(mean_cluster_size) < 1.0:
        raise ValueError("mean_cluster_size must be >= 1.")
    if not isinstance(intra_cluster_corr, (float, int)) or not 0.0 <= float(intra_cluster_corr) <= 1.0:
        raise ValueError("intra_cluster_corr must be in [0, 1].")

    margin = float(target_margin)
    alpha_val = float(alpha)
    power_val = float(power)
    disc_rate = float(discordant_rate)
    cluster_size = float(mean_cluster_size)
    icc = float(intra_cluster_corr)

    z_alpha = _NORMAL.inv_cdf(1.0 - (alpha_val / 2.0 if two_sided else alpha_val))
    z_beta = _NORMAL.inv_cdf(power_val)
    paired_sd = math.sqrt(disc_rate)
    design_effect = 1.0 + (cluster_size - 1.0) * icc
    cluster_sd = paired_sd * math.sqrt(design_effect / cluster_size)

    # Even a permissive margin cannot identify between-task variation from one cluster.
    required_n = max(2, math.ceil((((z_alpha + z_beta) * cluster_sd) / margin) ** 2))
    if n_paired_tasks == 0:
        mde = None
        achieved_power = None
        adequately_powered = False
    else:
        mde = (z_alpha + z_beta) * cluster_sd / math.sqrt(n_paired_tasks)
        achieved_power = _NORMAL.cdf((margin * math.sqrt(n_paired_tasks) / cluster_sd) - z_alpha)
        adequately_powered = n_paired_tasks >= required_n

    small_n_warning = None
    if not adequately_powered:
        mde_text = "unknown" if mde is None else f"{mde:.1%}"
        small_n_warning = (
            f"Underpowered for a {margin:.1%} margin: {n_paired_tasks} paired task(s) give "
            f"MDE={mde_text} at {power_val:.0%} power (alpha={alpha_val:g}); "
            f"need >= {required_n} paired tasks. Do not over-interpret small-N equivalence."
        )

    return {
        "n_paired_tasks": n_paired_tasks,
        "target_margin": margin,
        "alpha": alpha_val,
        "power": power_val,
        "two_sided": bool(two_sided),
        "assumed_discordant_rate": disc_rate,
        "assumed_paired_sd": paired_sd,
        "mean_cluster_size": cluster_size,
        "intra_cluster_corr": icc,
        "design_effect": design_effect,
        "mde": mde,
        "required_n_for_margin": required_n,
        "achieved_power_at_margin": achieved_power,
        "adequately_powered": adequately_powered,
        "small_n_warning": small_n_warning,
    }


def clustered_group_difference_bootstrap(
    observations: Iterable[tuple[str, bool, bool]],
    *,
    samples: int = 2_000,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict:
    """Task-clustered percentile bootstrap for E[Y | group=True] - E[Y | group=False].

    Each item is ``(cluster_id, in_preserved_group, outcome_success)``.  Returns
    ``None`` for point estimate and CI whenever either group is empty.
    """
    if type(samples) is not int or samples < 100:
        raise ValueError("samples must be an integer >= 100.")
    if not isinstance(confidence, (float, int)) or not 0.0 < float(confidence) < 1.0:
        raise ValueError("confidence must be strictly between 0 and 1.")
    if type(seed) is not int:
        raise ValueError("seed must be an integer.")

    rows = [(str(cid), bool(grp), int(bool(y))) for cid, grp, y in observations]
    n_pos = sum(1 for _, grp, _ in rows if grp)
    n_neg = sum(1 for _, grp, _ in rows if not grp)
    clusters_map: dict[str, list[tuple[bool, int]]] = {}
    for cid, grp, y in rows:
        clusters_map.setdefault(cid, []).append((grp, y))
    n_clusters = len(clusters_map)

    if n_pos == 0 or n_neg == 0:
        return {
            "n_preserved": n_pos,
            "n_drifted": n_neg,
            "n_clusters": n_clusters,
            "resampling_unit": "cluster",
            "point_estimate": None,
            "ci": None,
            "ci_lower": None,
            "ci_upper": None,
            "bootstrap_se": None,
            "valid_replicates": 0,
            "confidence": float(confidence),
            "samples": samples,
            "seed": seed,
        }

    mean_pos = sum(y for _, grp, y in rows if grp) / n_pos
    mean_neg = sum(y for _, grp, y in rows if not grp) / n_neg
    point_estimate = mean_pos - mean_neg

    # Precompute per-cluster sufficient statistics: (pos_sum, pos_n, neg_sum, neg_n).
    cluster_stats = []
    for key in sorted(clusters_map):
        items = clusters_map[key]
        p_sum = sum(y for grp, y in items if grp)
        p_n = sum(1 for grp, _ in items if grp)
        n_sum = sum(y for grp, y in items if not grp)
        n_n = sum(1 for grp, _ in items if not grp)
        cluster_stats.append((p_sum, p_n, n_sum, n_n))

    rng = random.Random(seed)
    replicates: list[float] = []
    for _ in range(samples):
        ps = pn = ns = nn = 0
        for _ in range(n_clusters):
            c_ps, c_pn, c_ns, c_nn = cluster_stats[rng.randrange(n_clusters)]
            ps += c_ps
            pn += c_pn
            ns += c_ns
            nn += c_nn
        if pn > 0 and nn > 0:
            replicates.append((ps / pn) - (ns / nn))

    min_valid = max(10, samples // 10)
    if len(replicates) < min_valid:
        lower = upper = boot_se = None
        ci = None
    else:
        replicates.sort()
        alpha = 1.0 - float(confidence)
        lower = replicates[int((len(replicates) - 1) * (alpha / 2.0))]
        upper = replicates[int((len(replicates) - 1) * (1.0 - alpha / 2.0))]
        boot_mean = sum(replicates) / len(replicates)
        boot_se = (
            math.sqrt(sum((val - boot_mean) ** 2 for val in replicates) / (len(replicates) - 1))
            if len(replicates) > 1
            else 0.0
        )
        ci = [lower, upper]

    return {
        "n_preserved": n_pos,
        "n_drifted": n_neg,
        "n_clusters": n_clusters,
        "resampling_unit": "cluster",
        "point_estimate": point_estimate,
        "ci": ci,
        "ci_lower": lower,
        "ci_upper": upper,
        "bootstrap_se": boot_se,
        "valid_replicates": len(replicates),
        "confidence": float(confidence),
        "samples": samples,
        "seed": seed,
    }
