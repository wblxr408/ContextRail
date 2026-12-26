"""Per-provider calibrated token estimator with conservative bounds for required items.

Deterministic, zero-dependency, pure-Python 4-class linear model:
    tokens_hat = bias + w_ascii * n_ascii + w_cjk * n_cjk + w_ws * n_ws + w_sym * n_sym

Calibration uses prior-centered Ridge regression (MAP) over observed usage samples
(e.g. from UsageLedger / request_usage), preserving `unknown` (`None`) measurements,
requiring a minimum known-sample count before overriding provider priors, and
estimating a one-sided upper residual quantile in addition to standard error.
A caller may supply a hard limit and a concrete tokenizer-supported model name
to resolve near-boundary decisions with an exact local token count.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re
from typing import Any, Callable, Literal, Mapping, Sequence

from .errors import InvalidRequest
from .models import Packet, RequestUsage, Scope, UsageRecord, identifier, integer, unicode_text
from .store import Store


_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CJK_RE = re.compile(
    r"[\u1100-\u11FF\u2E80-\u2FDF\u3001-\u303F\u3040-\u309F\u30A0-\u30FF"
    r"\u3100-\u312F\u3400-\u4DBF\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF"
    r"\uFF00-\uFFEF\U00020000-\U000323AF]+"
)

CalibrationStatus = Literal["prior", "calibrated", "insufficient_samples"]

_DEFAULT_MIN_SAMPLES = 8
_DEFAULT_RIDGE_ALPHA = 1.0
_DEFAULT_BIAS_RIDGE = 1e-2
_DEFAULT_SAFETY_K = 2.6
_UPPER_RESIDUAL_QUANTILE = 0.995
_DEFAULT_PRIOR_SAFETY_MULTIPLIER = 1.15
_DEFAULT_CALIBRATED_SAFETY_FLOOR = 0.05


@dataclass(frozen=True)
class CharClassCounts:
    """Exact 4-class partition of Unicode scalar characters in UTF-8 text."""

    ascii_word: int
    cjk: int
    whitespace: int
    symbols_other: int

    def __post_init__(self) -> None:
        for val in (self.ascii_word, self.cjk, self.whitespace, self.symbols_other):
            integer(val, 0)

    @property
    def total(self) -> int:
        return self.ascii_word + self.cjk + self.whitespace + self.symbols_other

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.ascii_word, self.cjk, self.whitespace, self.symbols_other)

    def to_dict(self) -> dict[str, int]:
        return {
            "ascii_word": self.ascii_word,
            "cjk": self.cjk,
            "whitespace": self.whitespace,
            "symbols_other": self.symbols_other,
            "total": self.total,
        }


def count_char_classes(text: str) -> CharClassCounts:
    """Deterministically partition any UTF-8 string into 4 character classes."""
    unicode_text(text)
    if not text:
        return CharClassCounts(0, 0, 0, 0)
    total = len(text)
    rem_ascii = _ASCII_WORD_RE.sub("", text)
    n_ascii = total - len(rem_ascii)
    rem_ws = _WHITESPACE_RE.sub("", rem_ascii)
    n_ws = len(rem_ascii) - len(rem_ws)
    rem_cjk = _CJK_RE.sub("", rem_ws)
    n_cjk = len(rem_ws) - len(rem_cjk)
    n_sym = len(rem_cjk)
    return CharClassCounts(
        ascii_word=n_ascii,
        cjk=n_cjk,
        whitespace=n_ws,
        symbols_other=n_sym,
    )


@dataclass(frozen=True)
class ProviderCalibration:
    """Provider-specific linear token model and residual uncertainty estimate."""

    provider: str
    bias: float
    w_ascii: float
    w_cjk: float
    w_ws: float
    w_sym: float
    sigma: float
    calibrated: bool = False
    sample_count: int = 0
    unknown_count: int = 0
    min_samples: int = _DEFAULT_MIN_SAMPLES
    safety_k: float = _DEFAULT_SAFETY_K
    safety_multiplier: float = _DEFAULT_PRIOR_SAFETY_MULTIPLIER
    calibrated_safety_floor: float = _DEFAULT_CALIBRATED_SAFETY_FLOOR
    mae: float | None = None
    rmse: float | None = None
    mape: float | None = None
    status: CalibrationStatus = "prior"
    upper_residual: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "bias": self.bias,
            "w_ascii": self.w_ascii,
            "w_cjk": self.w_cjk,
            "w_ws": self.w_ws,
            "w_sym": self.w_sym,
            "sigma": self.sigma,
            "upper_residual": self.upper_residual,
            "calibrated": self.calibrated,
            "sample_count": self.sample_count,
            "unknown_count": self.unknown_count,
            "min_samples": self.min_samples,
            "safety_k": self.safety_k,
            "safety_multiplier": self.safety_multiplier,
            "calibrated_safety_floor": self.calibrated_safety_floor,
            "mae": self.mae,
            "rmse": self.rmse,
            "mape": self.mape,
            "status": self.status,
        }


@dataclass(frozen=True)
class CalibrationSample:
    """One observed (text or char-class counts, actual input tokens) calibration point."""

    actual_input_tokens: int | None
    text: str | None = None
    counts: CharClassCounts | None = None
    provider: str | None = None
    unit: str = "tokens"


@dataclass(frozen=True)
class TokenEstimate:
    """Point estimate and conservative upper bound produced by a provider model."""

    tokens: int
    point_estimate: float
    upper_bound: int
    sigma: float
    provider: str
    calibrated: bool
    required: bool
    counts: CharClassCounts
    exact: bool = False


# Provider-specific priors (tokens per character) reflecting observed BPE/SentencePiece
# tokenization density across ASCII code words, CJK text, whitespace, and punctuation/symbols.
PROVIDER_PRIORS: dict[str, ProviderCalibration] = {
    "openai": ProviderCalibration(
        provider="openai",
        bias=0.0,
        w_ascii=0.24,
        w_cjk=0.80,
        w_ws=0.18,
        w_sym=0.55,
        sigma=3.0,
        calibrated=False,
        status="prior",
    ),
    "anthropic": ProviderCalibration(
        provider="anthropic",
        bias=0.0,
        w_ascii=0.27,
        w_cjk=1.18,
        w_ws=0.20,
        w_sym=0.60,
        sigma=4.0,
        calibrated=False,
        status="prior",
    ),
    "gemini": ProviderCalibration(
        provider="gemini",
        bias=0.0,
        w_ascii=0.25,
        w_cjk=0.76,
        w_ws=0.18,
        w_sym=0.52,
        sigma=3.0,
        calibrated=False,
        status="prior",
    ),
    "deepseek": ProviderCalibration(
        provider="deepseek",
        bias=0.0,
        w_ascii=0.235,
        w_cjk=0.62,
        w_ws=0.17,
        w_sym=0.52,
        sigma=3.0,
        calibrated=False,
        status="prior",
    ),
    "default": ProviderCalibration(
        provider="default",
        bias=0.0,
        w_ascii=0.26,
        w_cjk=0.92,
        w_ws=0.20,
        w_sym=0.58,
        sigma=4.0,
        calibrated=False,
        status="prior",
    ),
}


def normalize_provider(provider: str | None) -> str:
    """Normalize provider identifiers to canonical family names while preserving custom keys."""
    if provider is None:
        return "default"
    if not isinstance(provider, str):
        raise InvalidRequest("Provider name must be a string or None.")
    cleaned = provider.strip().lower()
    if not cleaned:
        return "default"
    if cleaned in PROVIDER_PRIORS:
        return cleaned
    if any(tok in cleaned for tok in ("openai", "gpt", "o1", "o3", "o4", "azure")):
        return "openai"
    if any(tok in cleaned for tok in ("anthropic", "claude")):
        return "anthropic"
    if any(tok in cleaned for tok in ("gemini", "google", "vertex")):
        return "gemini"
    if "deepseek" in cleaned:
        return "deepseek"
    return cleaned


def prior_for(provider: str | None) -> ProviderCalibration:
    """Return the built-in prior for a provider family (falling back to 'default')."""
    key = normalize_provider(provider)
    base = PROVIDER_PRIORS.get(key, PROVIDER_PRIORS["default"])
    if base.provider == key:
        return base
    return ProviderCalibration(
        provider=key,
        bias=base.bias,
        w_ascii=base.w_ascii,
        w_cjk=base.w_cjk,
        w_ws=base.w_ws,
        w_sym=base.w_sym,
        sigma=base.sigma,
        calibrated=False,
        sample_count=0,
        unknown_count=0,
        min_samples=base.min_samples,
        safety_k=base.safety_k,
        safety_multiplier=base.safety_multiplier,
        calibrated_safety_floor=base.calibrated_safety_floor,
        status="prior",
    )


def _solve_linear_system(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Solve Ax = b via Gaussian elimination with partial pivoting (pure Python)."""
    n = len(rhs)
    aug = [list(matrix[i]) + [rhs[i]] for i in range(n)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        pivot_val = aug[pivot_row][col]
        if abs(pivot_val) < 1e-15:
            # Degenerate diagonal fallback (should not happen with positive Ridge regularization).
            aug[pivot_row][col] = 1e-12
            pivot_val = 1e-12
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        inv_pivot = 1.0 / pivot_val
        for j in range(col, n + 1):
            aug[col][j] *= inv_pivot
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _coerce_counts(payload: Any) -> CharClassCounts:
    if isinstance(payload, CharClassCounts):
        return payload
    if isinstance(payload, Packet):
        return count_char_classes(payload.body)
    if isinstance(payload, str):
        return count_char_classes(payload)
    if isinstance(payload, (tuple, list)) and len(payload) == 4:
        return CharClassCounts(payload[0], payload[1], payload[2], payload[3])
    if isinstance(payload, Mapping) and {"ascii_word", "cjk", "whitespace", "symbols_other"} <= payload.keys():
        return CharClassCounts(
            payload["ascii_word"],
            payload["cjk"],
            payload["whitespace"],
            payload["symbols_other"],
        )
    raise InvalidRequest("Calibration sample text/counts must be str, Packet, CharClassCounts, or 4-tuple.")


def _is_token_unit(unit: str | None) -> bool:
    if unit is None:
        return True
    low = str(unit).strip().lower()
    if low in {"unknown", "utf8_bytes", "bytes", "chars", "characters"}:
        return False
    return "token" in low or low == ""


def _parse_sample(sample: Any) -> tuple[CharClassCounts | None, int | None]:
    """Return `(counts, actual_tokens)` or `(None, None)` when usage is unknown / non-token."""
    if isinstance(sample, CalibrationSample):
        if sample.actual_input_tokens is None or not _is_token_unit(sample.unit):
            return None, None
        integer(sample.actual_input_tokens, 0)
        counts = sample.counts if sample.counts is not None else _coerce_counts(sample.text)
        return counts, sample.actual_input_tokens

    if isinstance(sample, Mapping):
        unit = sample.get("unit")
        if unit is not None and not _is_token_unit(unit):
            return None, None
        if sample.get("usage_known") is False:
            return None, None
        actual = None
        for key in ("actual_input_tokens", "input_units", "input_tokens"):
            if key in sample:
                actual = sample[key]
                break
        if actual is None:
            return None, None
        integer(actual, 0)
        payload = sample["counts"] if sample.get("counts") is not None else sample.get("text", sample.get("packet"))
        return _coerce_counts(payload), actual

    if isinstance(sample, (tuple, list)) and len(sample) == 2:
        payload, raw_actual = sample
        if raw_actual is None:
            return None, None
        if isinstance(raw_actual, (RequestUsage, UsageRecord)):
            if not _is_token_unit(raw_actual.unit) or raw_actual.input_units is None:
                return None, None
            actual = raw_actual.input_units
        elif isinstance(raw_actual, Mapping):
            if raw_actual.get("unit") is not None and not _is_token_unit(raw_actual.get("unit")):
                return None, None
            if raw_actual.get("usage_known") is False:
                return None, None
            actual = raw_actual.get("input_units", raw_actual.get("input_tokens", raw_actual.get("actual_input_tokens")))
            if actual is None:
                return None, None
        else:
            actual = raw_actual
        integer(actual, 0)
        return _coerce_counts(payload), actual

    raise InvalidRequest("Unsupported calibration sample format.")


def _validate_float(value: float, name: str, *, minimum: float = 0.0) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or float(value) < minimum:
        raise InvalidRequest(f"{name} must be a finite number >= {minimum}.")
    return float(value)


def _evaluate_model(
    counts: CharClassCounts,
    cal: ProviderCalibration,
    *,
    required: bool = False,
) -> TokenEstimate:
    if counts.total == 0:
        return TokenEstimate(
            tokens=0,
            point_estimate=0.0,
            upper_bound=0,
            sigma=cal.sigma,
            provider=cal.provider,
            calibrated=cal.calibrated,
            required=required,
            counts=counts,
        )
    hat = max(
        0.0,
        cal.bias
        + cal.w_ascii * counts.ascii_word
        + cal.w_cjk * counts.cjk
        + cal.w_ws * counts.whitespace
        + cal.w_sym * counts.symbols_other,
    )
    point = max(1, int(round(hat)))
    if cal.calibrated:
        margin = max(cal.upper_residual, cal.safety_k * cal.sigma, hat * cal.calibrated_safety_floor, 1.0)
        upper = max(point + 1, int(math.ceil(hat + margin)))
    else:
        upper = max(point + 1, int(math.ceil(hat * cal.safety_multiplier + cal.safety_k * cal.sigma)))
    return TokenEstimate(
        tokens=upper if required else point,
        point_estimate=hat,
        upper_bound=upper,
        sigma=cal.sigma,
        provider=cal.provider,
        calibrated=cal.calibrated,
        required=required,
        counts=counts,
    )


def _estimate_detail(text, provider, model, required, hard_limit):
    if type(required) is not bool:
        raise InvalidRequest("required must be a boolean.")
    if hard_limit is not None:
        integer(hard_limit, 1)
    counts = text if isinstance(text, CharClassCounts) else count_char_classes(text)
    result = _evaluate_model(counts, model, required=required)
    if (hard_limit is None or result.upper_bound < 0.9 * hard_limit
            or not isinstance(text, str) or not provider or model.provider != "openai"):
        return result
    # Never guess an encoding for a generic family, deployment or unknown model.
    try:
        import tiktoken
        encoding = tiktoken.encoding_for_model(provider.strip().lower())
        actual = len(encoding.encode(text, disallowed_special=()))
    except (ImportError, KeyError, ValueError, OSError, RuntimeError):
        return result
    return replace(result, tokens=actual, upper_bound=actual, point_estimate=float(actual), sigma=0.0, exact=True)


def calibrate_from_usage(
    provider: str,
    samples: Sequence[Any],
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    ridge_alpha: float = _DEFAULT_RIDGE_ALPHA,
    bias_ridge: float = _DEFAULT_BIAS_RIDGE,
    safety_k: float = _DEFAULT_SAFETY_K,
    prior_safety_multiplier: float = _DEFAULT_PRIOR_SAFETY_MULTIPLIER,
    calibrated_safety_floor: float = _DEFAULT_CALIBRATED_SAFETY_FLOOR,
    base_prior: ProviderCalibration | None = None,
) -> ProviderCalibration:
    """Fit a per-provider linear token estimator via prior-centered Ridge regression.

    Unknown observations (`actual_input_tokens is None`) are preserved as unknown
    and excluded from regression (never coerced to 0). When fewer than `min_samples`
    known observations are available, the provider's prior is preserved unchanged.
    """
    integer(min_samples, 1)
    ridge = _validate_float(ridge_alpha, "ridge_alpha", minimum=0.0)
    b_ridge = _validate_float(bias_ridge, "bias_ridge", minimum=0.0)
    k_val = _validate_float(safety_k, "safety_k", minimum=0.0)
    prior_mult = _validate_float(prior_safety_multiplier, "prior_safety_multiplier", minimum=1.0)
    cal_floor = _validate_float(calibrated_safety_floor, "calibrated_safety_floor", minimum=0.0)

    prov_key = normalize_provider(provider)
    prior = base_prior if base_prior is not None else prior_for(prov_key)

    design: list[tuple[float, float, float, float, float]] = []
    targets: list[float] = []
    unknown_count = 0

    for item in samples:
        counts, actual = _parse_sample(item)
        if counts is None or actual is None:
            unknown_count += 1
            continue
        design.append(
            (
                1.0,
                float(counts.ascii_word),
                float(counts.cjk),
                float(counts.whitespace),
                float(counts.symbols_other),
            )
        )
        targets.append(float(actual))

    n = len(design)
    if n < min_samples:
        return ProviderCalibration(
            provider=prov_key,
            bias=prior.bias,
            w_ascii=prior.w_ascii,
            w_cjk=prior.w_cjk,
            w_ws=prior.w_ws,
            w_sym=prior.w_sym,
            sigma=prior.sigma,
            calibrated=False,
            sample_count=n,
            unknown_count=unknown_count,
            min_samples=min_samples,
            safety_k=k_val,
            safety_multiplier=prior_mult,
            calibrated_safety_floor=cal_floor,
            mae=None,
            rmse=None,
            mape=None,
            status="insufficient_samples",
        )

    prior_vec = [prior.bias, prior.w_ascii, prior.w_cjk, prior.w_ws, prior.w_sym]
    reg = [max(b_ridge, 1e-9), max(ridge, 1e-9), max(ridge, 1e-9), max(ridge, 1e-9), max(ridge, 1e-9)]

    # Prior-centered Ridge normal equations: (X^T X + Lambda) * delta = X^T (y - X * prior_vec)
    xtx = [[0.0] * 5 for _ in range(5)]
    xtr = [0.0] * 5
    for row, y in zip(design, targets):
        prior_hat = sum(row[j] * prior_vec[j] for j in range(5))
        res = y - prior_hat
        for i in range(5):
            ri = row[i]
            if ri == 0.0:
                continue
            xtr[i] += ri * res
            for j in range(i, 5):
                xtx[i][j] += ri * row[j]
    for i in range(5):
        for j in range(i):
            xtx[i][j] = xtx[j][i]
        xtx[i][i] += reg[i]

    delta = _solve_linear_system(xtx, xtr)
    theta = [prior_vec[j] + delta[j] for j in range(5)]
    # Keep character-class slopes nonnegative so longer text never reduces estimated tokens.
    theta[1] = max(0.0, min(8.0, theta[1]))
    theta[2] = max(0.0, min(8.0, theta[2]))
    theta[3] = max(0.0, min(8.0, theta[3]))
    theta[4] = max(0.0, min(8.0, theta[4]))

    residuals: list[float] = []
    abs_pct: list[float] = []
    for row, y in zip(design, targets):
        yhat = max(0.0, sum(row[j] * theta[j] for j in range(5)))
        err = y - yhat
        residuals.append(err)
        if y > 0.0:
            abs_pct.append(abs(err) / y)

    # Positive errors are undercounts. A finite-sample rank rounded up to the
    # next observation uses the maximum for small or heavy-tailed samples.
    rank = min(n, math.ceil((n + 1) * _UPPER_RESIDUAL_QUANTILE))
    upper_residual = max(0.0, sorted(residuals)[rank - 1])
    active_cols = 1 + sum(1 for j in range(1, 5) if any(row[j] > 0.0 for row in design))
    dof = max(1, n - active_cols)
    sse = sum(e * e for e in residuals)
    sigma = math.sqrt(sse / dof)
    rmse = math.sqrt(sse / n)
    mae = sum(abs(e) for e in residuals) / n
    mape = (sum(abs_pct) / len(abs_pct)) if abs_pct else 0.0

    return ProviderCalibration(
        provider=prov_key,
        bias=theta[0],
        w_ascii=theta[1],
        w_cjk=theta[2],
        w_ws=theta[3],
        w_sym=theta[4],
        sigma=sigma,
        calibrated=True,
        sample_count=n,
        unknown_count=unknown_count,
        min_samples=min_samples,
        safety_k=k_val,
        safety_multiplier=prior_mult,
        calibrated_safety_floor=cal_floor,
        mae=mae,
        rmse=rmse,
        mape=mape,
        status="calibrated",
        upper_residual=upper_residual,
    )


class TokenCalibrator:
    """Stateful per-provider token estimator and calibration registry."""

    def __init__(
        self,
        *,
        min_samples: int = _DEFAULT_MIN_SAMPLES,
        ridge_alpha: float = _DEFAULT_RIDGE_ALPHA,
        bias_ridge: float = _DEFAULT_BIAS_RIDGE,
        safety_k: float = _DEFAULT_SAFETY_K,
        prior_safety_multiplier: float = _DEFAULT_PRIOR_SAFETY_MULTIPLIER,
        calibrated_safety_floor: float = _DEFAULT_CALIBRATED_SAFETY_FLOOR,
    ) -> None:
        integer(min_samples, 1)
        self.min_samples = min_samples
        self.ridge_alpha = _validate_float(ridge_alpha, "ridge_alpha", minimum=0.0)
        self.bias_ridge = _validate_float(bias_ridge, "bias_ridge", minimum=0.0)
        self.safety_k = _validate_float(safety_k, "safety_k", minimum=0.0)
        self.prior_safety_multiplier = _validate_float(
            prior_safety_multiplier, "prior_safety_multiplier", minimum=1.0
        )
        self.calibrated_safety_floor = _validate_float(
            calibrated_safety_floor, "calibrated_safety_floor", minimum=0.0
        )
        self._models: dict[str, ProviderCalibration] = {}

    def get_model(self, provider: str | None = None) -> ProviderCalibration:
        key = normalize_provider(provider)
        if key in self._models:
            return self._models[key]
        base = prior_for(key)
        return ProviderCalibration(
            provider=base.provider,
            bias=base.bias,
            w_ascii=base.w_ascii,
            w_cjk=base.w_cjk,
            w_ws=base.w_ws,
            w_sym=base.w_sym,
            sigma=base.sigma,
            calibrated=False,
            sample_count=0,
            unknown_count=0,
            min_samples=self.min_samples,
            safety_k=self.safety_k,
            safety_multiplier=self.prior_safety_multiplier,
            calibrated_safety_floor=self.calibrated_safety_floor,
            status="prior",
        )

    def set_model(self, calibration: ProviderCalibration) -> None:
        if not isinstance(calibration, ProviderCalibration):
            raise InvalidRequest("Expected a ProviderCalibration instance.")
        self._models[normalize_provider(calibration.provider)] = calibration

    def calibrate_from_usage(
        self,
        provider: str,
        samples: Sequence[Any],
        *,
        min_samples: int | None = None,
        ridge_alpha: float | None = None,
    ) -> ProviderCalibration:
        key = normalize_provider(provider)
        fitted = calibrate_from_usage(
            key,
            samples,
            min_samples=self.min_samples if min_samples is None else min_samples,
            ridge_alpha=self.ridge_alpha if ridge_alpha is None else ridge_alpha,
            bias_ridge=self.bias_ridge,
            safety_k=self.safety_k,
            prior_safety_multiplier=self.prior_safety_multiplier,
            calibrated_safety_floor=self.calibrated_safety_floor,
            base_prior=prior_for(key),
        )
        if fitted.calibrated:
            self._models[key] = fitted
        return fitted

    def calibrate_from_store(
        self,
        store: Store,
        scope: Scope,
        *,
        provider: str,
        packet_texts: Mapping[str, str | CharClassCounts],
        min_samples: int | None = None,
    ) -> ProviderCalibration:
        """Calibrate a provider model directly from `request_usage` rows in `Store`.

        Rows with `input_units IS NULL` or non-token units are preserved as unknown
        and excluded from fitting (never coerced to 0).
        """
        key = normalize_provider(provider)
        rows = store.db.execute(
            "SELECT provider, packet_sha256, unit, input_units, usage_known "
            "FROM request_usage WHERE scope=? ORDER BY at ASC",
            (scope.key,),
        ).fetchall()
        samples: list[CalibrationSample] = []
        for row in rows:
            if normalize_provider(row["provider"]) != key:
                continue
            payload = packet_texts.get(row["packet_sha256"])
            if payload is None:
                continue
            if row["input_units"] is None or not _is_token_unit(row["unit"]):
                samples.append(CalibrationSample(actual_input_tokens=None, provider=key, unit=str(row["unit"])))
            else:
                counts = payload if isinstance(payload, CharClassCounts) else count_char_classes(payload)
                samples.append(
                    CalibrationSample(
                        actual_input_tokens=int(row["input_units"]),
                        counts=counts,
                        provider=key,
                        unit=str(row["unit"]),
                    )
                )
        return self.calibrate_from_usage(key, samples, min_samples=min_samples)

    def estimate_detail(
        self,
        text: str | CharClassCounts,
        provider: str | None = None,
        *,
        required: bool = False,
        hard_limit: int | None = None,
    ) -> TokenEstimate:
        return _estimate_detail(text, provider, self.get_model(provider), required, hard_limit)

    def estimate(
        self,
        text: str | CharClassCounts,
        provider: str | None = None,
        *,
        required: bool = False,
        hard_limit: int | None = None,
    ) -> int:
        return self.estimate_detail(text, provider, required=required, hard_limit=hard_limit).tokens

    def token_counter(
        self,
        provider: str | None = None,
        *,
        required: bool = False,
        unit: str = "estimated_tokens",
        hard_limit: int | None = None,
    ) -> Callable[[str], int]:
        """Return a `Compiler` / `RequestBudget`-compatible token counter callable."""
        identifier(unit)
        if type(required) is not bool:
            raise InvalidRequest("required must be a boolean.")
        prov_key = normalize_provider(provider)

        def _measure(text: str) -> int:
            return self.estimate(text, provider, required=required, hard_limit=hard_limit)

        _measure.unit = unit  # type: ignore[attr-defined]
        _measure.provider = prov_key  # type: ignore[attr-defined]
        _measure.required = required  # type: ignore[attr-defined]
        _measure.calibrator = self  # type: ignore[attr-defined]
        return _measure


def estimate(
    text: str | CharClassCounts,
    provider: str | None = None,
    *,
    required: bool = False,
    calibration: ProviderCalibration | None = None,
    hard_limit: int | None = None,
) -> int:
    """Estimate tokens for `text` under a provider prior or explicit `ProviderCalibration`."""
    model = calibration if calibration is not None else prior_for(provider)
    return _estimate_detail(text, provider, model, required, hard_limit).tokens


def token_counter(
    provider: str | None = None,
    *,
    required: bool = False,
    calibration: ProviderCalibration | None = None,
    unit: str = "estimated_tokens",
    hard_limit: int | None = None,
) -> Callable[[str], int]:
    """Build a standalone `Compiler(..., unit=..., counter=...)`-compatible token counter."""
    identifier(unit)
    if type(required) is not bool:
        raise InvalidRequest("required must be a boolean.")
    prov_key = normalize_provider(calibration.provider if calibration is not None else provider)
    calibrator = TokenCalibrator()
    if calibration is not None:
        calibrator.set_model(calibration)
    model_name = provider if normalize_provider(provider) == prov_key else prov_key
    return calibrator.token_counter(model_name, required=required, unit=unit, hard_limit=hard_limit)
