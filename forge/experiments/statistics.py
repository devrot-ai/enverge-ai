"""Statistical analysis for experiment results.

Provides t-tests, effect sizes, confidence intervals, and chi-square
tests for comparing experiment outcomes. Falls back to manual calculations
when scipy is not available.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from typing import Any


@dataclass
class StatisticalResult:
    """Result of a statistical test."""

    test_name: str
    statistic: float = 0.0
    p_value: float = 1.0
    significant: bool = False
    alpha: float = 0.05
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "test_name": self.test_name,
            "statistic": round(self.statistic, 6),
            "p_value": round(self.p_value, 6),
            "significant": self.significant,
            "alpha": self.alpha,
            "details": self.details,
        }


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    """Evaluate the continued fraction used by the incomplete beta function."""
    max_iterations = 200
    epsilon = 3e-14
    minimum = 1e-300
    sum_ab = a + b
    d = 1.0 - sum_ab * x / (a + 1.0)
    if abs(d) < minimum:
        d = minimum
    d = 1.0 / d
    result = d
    c = 1.0

    for iteration in range(1, max_iterations + 1):
        twice_iteration = 2 * iteration
        coefficient = iteration * (b - iteration) * x / ((a + twice_iteration - 1.0) * (a + twice_iteration))
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        result *= d * c

        coefficient = (
            -(a + iteration) * (sum_ab + iteration) * x / ((a + twice_iteration) * (a + twice_iteration + 1.0))
        )
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        delta = d * c
        result *= delta
        if abs(delta - 1.0) < epsilon:
            break

    return result


def _regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Evaluate the regularized incomplete beta function."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0

    factor = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return factor * _beta_continued_fraction(a, b, x) / a
    return 1.0 - factor * _beta_continued_fraction(b, a, 1.0 - x) / b


def _regularized_gamma_q(a: float, x: float) -> float:
    """Evaluate the regularized upper incomplete gamma function."""
    if x <= 0.0:
        return 1.0
    if math.isinf(x):
        return 0.0

    epsilon = 3e-14
    minimum = 1e-300
    log_factor = a * math.log(x) - x - math.lgamma(a)

    if x < a + 1.0:
        term = total = 1.0 / a
        current_a = a
        for _ in range(10000):
            current_a += 1.0
            term *= x / current_a
            total += term
            if abs(term) <= abs(total) * epsilon:
                break
        lower_tail = total * math.exp(log_factor)
        return max(0.0, min(1.0, 1.0 - lower_tail))

    b = x + 1.0 - a
    c = 1.0 / minimum
    d = 1.0 / max(abs(b), minimum)
    if b < 0.0:
        d = -d
    fraction = d
    for iteration in range(1, 10001):
        coefficient = -iteration * (iteration - a)
        b += 2.0
        d = coefficient * d + b
        if abs(d) < minimum:
            d = minimum
        c = b + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        delta = d * c
        fraction *= delta
        if abs(delta - 1.0) <= epsilon:
            break

    return max(0.0, min(1.0, math.exp(log_factor) * fraction))


def _normal_critical_value(confidence: float) -> float:
    """Find the positive two-sided normal critical value by bisection."""
    tail_probability = (1.0 - confidence) / 2.0
    lower = 0.0
    upper = 1.0
    while 0.5 * math.erfc(upper / math.sqrt(2.0)) > tail_probability:
        upper *= 2.0

    for _ in range(100):
        midpoint = (lower + upper) / 2.0
        if 0.5 * math.erfc(midpoint / math.sqrt(2.0)) > tail_probability:
            lower = midpoint
        else:
            upper = midpoint
    return (lower + upper) / 2.0


def _student_t_survival(value: float, degrees_of_freedom: float) -> float:
    """Return the upper-tail probability for a positive Student's t value."""
    x = degrees_of_freedom / (degrees_of_freedom + value * value)
    return 0.5 * _regularized_incomplete_beta(x, degrees_of_freedom / 2.0, 0.5)


def _student_t_critical_value(confidence: float, degrees_of_freedom: int) -> float:
    """Find the positive two-sided Student's t critical value by bisection."""
    tail_probability = (1.0 - confidence) / 2.0
    lower = 0.0
    upper = 1.0
    while _student_t_survival(upper, degrees_of_freedom) > tail_probability:
        upper *= 2.0

    for _ in range(100):
        midpoint = (lower + upper) / 2.0
        if _student_t_survival(midpoint, degrees_of_freedom) > tail_probability:
            lower = midpoint
        else:
            upper = midpoint
    return (lower + upper) / 2.0


def _is_finite_number(value: int | float) -> bool:
    """Check whether a number can be represented as a finite float."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _sample_values_are_finite(*groups: list[float]) -> bool:
    """Check that every sample value is finite."""
    return all(_is_finite_number(value) for group in groups for value in group)


def _sample_mean(values: list[float]) -> float:
    """Calculate a mean without overflowing while summing finite values."""
    scale = max(abs(value) for value in values)
    if scale == 0.0:
        return 0.0
    return scale * (math.fsum(value / scale for value in values) / len(values))


def _sample_standard_deviation(values: list[float]) -> float:
    """Calculate the sample standard deviation without squaring large values."""
    scale = max(abs(value) for value in values)
    if scale == 0.0:
        return 0.0

    normalized_values = [value / scale for value in values]
    mean = math.fsum(normalized_values) / len(values)
    normalized_variance = math.fsum((value - mean) ** 2 for value in normalized_values) / (len(values) - 1)
    return scale * math.sqrt(normalized_variance)


def _difference_over_divisor(value_a: float, value_b: float, divisor: float) -> float:
    """Divide a difference without overflowing when finite values have opposite signs."""
    difference = value_a - value_b
    if math.isfinite(difference):
        return difference / divisor

    scale = max(abs(value_a), abs(value_b), divisor)
    scaled_divisor = divisor / scale
    scaled_difference = value_a / scale - value_b / scale
    if scaled_divisor == 0.0:
        return math.copysign(math.inf, scaled_difference)
    return scaled_difference / scaled_divisor


class StatisticalAnalyzer:
    """Perform statistical analysis on experiment results.

    Uses scipy if available, falls back to manual calculations.
    """

    def __init__(self, alpha: float = 0.05):
        """Initialize the analyzer.

        Args:
            alpha: Significance level for hypothesis tests.
        """
        if not math.isfinite(alpha) or not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be a finite value between 0 and 1")

        self.alpha = alpha
        self._has_scipy = False
        try:
            from scipy import stats  # noqa: F401

            self._has_scipy = True
        except ImportError:
            pass

    def ttest(
        self,
        group_a: list[float],
        group_b: list[float],
        two_tailed: bool = True,
    ) -> StatisticalResult:
        """Perform an independent two-sample t-test.

        Args:
            group_a: First group of values.
            group_b: Second group of values.
            two_tailed: Whether to perform a two-tailed test. If False, tests whether group A is greater than group B.

        Returns:
            StatisticalResult with t-statistic and p-value.
        """
        if len(group_a) < 2 or len(group_b) < 2:
            return StatisticalResult(
                test_name="t-test",
                details={"error": "Each group needs at least 2 samples"},
            )

        if not _sample_values_are_finite(group_a, group_b):
            return StatisticalResult(
                test_name="t-test",
                details={"error": "Sample values must all be finite"},
            )

        std_a = _sample_standard_deviation(group_a)
        std_b = _sample_standard_deviation(group_b)
        if not math.isfinite(std_a) or not math.isfinite(std_b):
            return StatisticalResult(
                test_name="t-test",
                details={"error": "Sample standard deviation must be finite"},
            )

        if math.hypot(std_a / math.sqrt(len(group_a)), std_b / math.sqrt(len(group_b))) == 0:
            return StatisticalResult(
                test_name="t-test",
                details={"error": "Zero standard error"},
            )

        scipy_safe_limit = math.sqrt(sys.float_info.max / (4 * (len(group_a) + len(group_b))))
        sample_scale = max(max(abs(value) for value in group_a), max(abs(value) for value in group_b))
        if self._has_scipy and sample_scale <= scipy_safe_limit:
            result = self._ttest_scipy(group_a, group_b, two_tailed)
        else:
            result = self._ttest_manual(group_a, group_b, two_tailed)

        if not two_tailed and "error" not in result.details:
            half_p_value = result.p_value / 2
            result.p_value = half_p_value if result.statistic > 0 else 1 - half_p_value
            result.significant = result.p_value < self.alpha

        return result

    def effect_size(
        self,
        group_a: list[float],
        group_b: list[float],
    ) -> StatisticalResult:
        """Calculate Cohen's d effect size.

        Args:
            group_a: First group of values.
            group_b: Second group of values.

        Returns:
            StatisticalResult with effect size and interpretation.
        """
        if len(group_a) < 2 or len(group_b) < 2:
            return StatisticalResult(
                test_name="cohens_d",
                details={"error": "Each group needs at least 2 samples"},
            )

        if not _sample_values_are_finite(group_a, group_b):
            return StatisticalResult(
                test_name="cohens_d",
                details={"error": "Sample values must all be finite"},
            )

        mean_a = _sample_mean(group_a)
        mean_b = _sample_mean(group_b)

        std_a = _sample_standard_deviation(group_a)
        std_b = _sample_standard_deviation(group_b)
        if not math.isfinite(std_a) or not math.isfinite(std_b):
            return StatisticalResult(
                test_name="cohens_d",
                details={"error": "Sample standard deviation must be finite"},
            )

        n_a = len(group_a)
        n_b = len(group_b)

        # Pooled standard deviation
        degrees_of_freedom = n_a + n_b - 2
        std_scale = max(std_a, std_b)
        if std_scale == 0:
            return StatisticalResult(
                test_name="cohens_d",
                details={"error": "Pooled standard deviation must be greater than zero"},
            )

        pooled_std = std_scale * math.sqrt(
            ((n_a - 1) / degrees_of_freedom) * (std_a / std_scale) ** 2
            + ((n_b - 1) / degrees_of_freedom) * (std_b / std_scale) ** 2
        )

        d = _difference_over_divisor(mean_a, mean_b, pooled_std)
        if not math.isfinite(d):
            return StatisticalResult(
                test_name="cohens_d",
                details={"error": "Effect size must be finite"},
            )

        # Interpret effect size
        abs_d = abs(d)
        if abs_d < 0.2:
            interpretation = "negligible"
        elif abs_d < 0.5:
            interpretation = "small"
        elif abs_d < 0.8:
            interpretation = "medium"
        else:
            interpretation = "large"

        return StatisticalResult(
            test_name="cohens_d",
            statistic=d,
            details={
                "interpretation": interpretation,
                "mean_a": round(mean_a, 4),
                "mean_b": round(mean_b, 4),
                "pooled_std": round(pooled_std, 4),
            },
        )

    def confidence_interval(
        self,
        values: list[float],
        confidence: float = 0.95,
    ) -> StatisticalResult:
        """Calculate a confidence interval for the mean.

        Args:
            values: Sample values.
            confidence: Confidence level (0.0-1.0).

        Returns:
            StatisticalResult with confidence interval bounds.
        """
        if not math.isfinite(confidence) or not 0.0 < confidence < 1.0:
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "Confidence level must be between 0 and 1"},
            )

        if not values:
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "No values provided"},
            )

        if not _sample_values_are_finite(values):
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "Sample values must all be finite"},
            )

        if len(values) < 2:
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "At least 2 samples are required"},
            )

        n = len(values)
        mean = _sample_mean(values)
        std = _sample_standard_deviation(values)
        if not math.isfinite(std):
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "Sample standard deviation must be finite"},
            )

        se = std / math.sqrt(n)

        # Use a normal approximation for large samples and Student's t otherwise.
        if n >= 30:
            z = _normal_critical_value(confidence)
        else:
            z = _student_t_critical_value(confidence, n - 1)

        margin = z * se
        ci_lower = mean - margin
        ci_upper = mean + margin
        if not all(math.isfinite(value) for value in (mean, std, se, margin, ci_lower, ci_upper)):
            return StatisticalResult(
                test_name="confidence_interval",
                details={"error": "Confidence interval must be finite"},
            )

        return StatisticalResult(
            test_name="confidence_interval",
            statistic=mean,
            details={
                "ci_lower": round(ci_lower, 4),
                "ci_upper": round(ci_upper, 4),
                "margin_of_error": round(margin, 4),
                "std": round(std, 4),
                "se": round(se, 4),
                "n": n,
                "confidence": confidence,
            },
        )

    def chi_square(
        self,
        observed: list[int | float],
        expected: list[int | float] | None = None,
    ) -> StatisticalResult:
        """Perform a chi-square goodness-of-fit test.

        Args:
            observed: Observed frequencies.
            expected: Expected frequencies. If None, assumes uniform distribution.

        Returns:
            StatisticalResult with chi-square statistic and p-value.
        """
        if not observed:
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "No observed values"},
            )

        if not all(_is_finite_number(value) for value in observed):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Observed frequencies must all be finite"},
            )

        if any(value < 0 for value in observed):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Observed frequencies must be non-negative"},
            )

        observed_total = sum(observed)
        if observed_total <= 0:
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Observed frequencies must sum to more than zero"},
            )

        if not _is_finite_number(observed_total):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Frequency totals must be finite"},
            )

        if expected is None:
            expected = [observed_total / len(observed)] * len(observed)

        if len(observed) != len(expected):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Observed and expected must have same length"},
            )

        if len(observed) < 2:
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "At least 2 categories are required"},
            )

        if not all(_is_finite_number(value) for value in expected):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Expected frequencies must all be finite"},
            )

        if any(value <= 0 for value in expected):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Expected frequencies must be greater than zero"},
            )

        expected_total = sum(expected)
        if not _is_finite_number(expected_total):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Frequency totals must be finite"},
            )

        if not math.isclose(observed_total, expected_total, rel_tol=1e-9, abs_tol=1e-9):
            return StatisticalResult(
                test_name="chi_square",
                details={"error": "Expected frequencies must sum to observed total"},
            )

        # Calculate chi-square statistic
        chi2 = 0.0
        for o, e in zip(observed, expected):
            try:
                contribution = ((o - e) / math.sqrt(e)) ** 2
            except OverflowError:
                contribution = math.inf

            chi2 += contribution
            if not math.isfinite(chi2):
                return StatisticalResult(
                    test_name="chi_square",
                    details={"error": "Chi-square statistic must be finite"},
                )

        # Degrees of freedom
        df = len(observed) - 1

        # Calculate the p-value using the regularized gamma function.
        p_value = self._chi_square_p_value(chi2, df)

        return StatisticalResult(
            test_name="chi_square",
            statistic=chi2,
            p_value=p_value,
            significant=p_value < self.alpha,
            alpha=self.alpha,
            details={
                "df": df,
                "observed": observed,
                "expected": [round(e, 2) for e in expected],
            },
        )

    def generate_report(
        self,
        group_a: list[float],
        group_b: list[float],
        name_a: str = "Group A",
        name_b: str = "Group B",
    ) -> dict[str, Any]:
        """Generate a comprehensive statistical comparison report.

        Args:
            group_a: First group of values.
            group_b: Second group of values.
            name_a: Name for group A.
            name_b: Name for group B.

        Returns:
            Report dictionary with all statistical tests.
        """
        ttest_result = self.ttest(group_a, group_b)
        effect_result = self.effect_size(group_a, group_b)
        ci_a = self.confidence_interval(group_a)
        ci_b = self.confidence_interval(group_b)

        def summarize_group(values: list[float], confidence_interval: StatisticalResult) -> dict[str, Any]:
            if not values:
                mean: float | None = 0.0
                std: float | None = 0.0
            elif not _sample_values_are_finite(values):
                mean = None
                std = None
            else:
                sample_mean = _sample_mean(values)
                sample_std = _sample_standard_deviation(values) if len(values) >= 2 else 0.0
                mean = round(sample_mean, 4) if math.isfinite(sample_mean) else None
                std = round(sample_std, 4) if math.isfinite(sample_std) else None

            return {
                "n": len(values),
                "mean": mean,
                "std": std,
                "confidence_interval": confidence_interval.details,
            }

        return {
            "groups": {
                name_a: summarize_group(group_a, ci_a),
                name_b: summarize_group(group_b, ci_b),
            },
            "tests": {
                "ttest": ttest_result.to_dict(),
                "effect_size": effect_result.to_dict(),
            },
            "summary": self._generate_summary(ttest_result, effect_result),
        }

    def _generate_summary(
        self,
        ttest_result: StatisticalResult,
        effect_result: StatisticalResult,
    ) -> str:
        """Generate a human-readable summary of the statistical tests.

        Args:
            ttest_result: T-test result.
            effect_result: Effect size result.

        Returns:
            Markdown-formatted summary.
        """
        lines = []
        lines.append("## Statistical Analysis Summary")
        lines.append("")

        analysis_incomplete = False
        ttest_error = ttest_result.details.get("error")
        if ttest_error:
            lines.append(f"- **T-test**: Unavailable ({ttest_error})")
            analysis_incomplete = True
        elif ttest_result.p_value < self.alpha:
            lines.append(
                f"- **T-test**: Statistically significant (t={ttest_result.statistic:.4f}, "
                f"p={ttest_result.p_value:.4f})"
            )
        else:
            lines.append(
                f"- **T-test**: Not statistically significant (t={ttest_result.statistic:.4f}, "
                f"p={ttest_result.p_value:.4f})"
            )

        effect_error = effect_result.details.get("error")
        if effect_error:
            lines.append(f"- **Effect size**: Unavailable ({effect_error})")
            analysis_incomplete = True
        else:
            interpretation = effect_result.details.get("interpretation", "unknown")
            lines.append(f"- **Effect size**: Cohen's d = {effect_result.statistic:.4f} ({interpretation})")
        lines.append("")

        if analysis_incomplete:
            lines.append("Conclusion: Statistical analysis is incomplete; no overall conclusion can be drawn.")
        elif ttest_result.significant and abs(effect_result.statistic) >= 0.5:
            lines.append("Conclusion: There is a statistically significant difference between groups.")
        elif ttest_result.significant:
            lines.append(
                "Conclusion: There is a statistically significant difference, " "but the effect size is small."
            )
        else:
            lines.append("Conclusion: No statistically significant difference detected between groups.")

        return "\n".join(lines)

    def _ttest_scipy(
        self,
        group_a: list[float],
        group_b: list[float],
        two_tailed: bool = True,
    ) -> StatisticalResult:
        """T-test using scipy."""
        from scipy import stats

        stat, p_value = stats.ttest_ind(group_a, group_b, equal_var=False)
        return StatisticalResult(
            test_name="t-test",
            statistic=stat,
            p_value=p_value,
            significant=p_value < self.alpha,
            alpha=self.alpha,
            details={
                "two_tailed": two_tailed,
                "n_a": len(group_a),
                "n_b": len(group_b),
                "method": "scipy",
            },
        )

    def _ttest_manual(
        self,
        group_a: list[float],
        group_b: list[float],
        two_tailed: bool = True,
    ) -> StatisticalResult:
        """Manual t-test calculation (Welch's t-test)."""
        mean_a = _sample_mean(group_a)
        mean_b = _sample_mean(group_b)

        std_component_a = _sample_standard_deviation(group_a) / math.sqrt(len(group_a))
        std_component_b = _sample_standard_deviation(group_b) / math.sqrt(len(group_b))
        se = math.hypot(std_component_a, std_component_b)
        if se == 0:
            return StatisticalResult(
                test_name="t-test",
                statistic=0.0,
                p_value=1.0,
                details={"error": "Zero standard error"},
            )

        t_stat = _difference_over_divisor(mean_a, mean_b, se)
        if not math.isfinite(t_stat):
            return StatisticalResult(
                test_name="t-test",
                details={"error": "T statistic must be finite"},
            )

        # Welch-Satterthwaite degrees of freedom
        standard_error_scale = max(std_component_a, std_component_b)
        scaled_a = (std_component_a / standard_error_scale) ** 2
        scaled_b = (std_component_b / standard_error_scale) ** 2
        numerator = (scaled_a + scaled_b) ** 2
        denominator = scaled_a**2 / (len(group_a) - 1) + scaled_b**2 / (len(group_b) - 1)
        df = numerator / denominator if denominator > 0 else len(group_a) + len(group_b) - 2

        # Approximate p-value using t-distribution approximation
        p_value = self._t_distribution_p_value(abs(t_stat), df)

        return StatisticalResult(
            test_name="t-test",
            statistic=t_stat,
            p_value=p_value,
            significant=p_value < self.alpha,
            alpha=self.alpha,
            details={
                "two_tailed": two_tailed,
                "n_a": len(group_a),
                "n_b": len(group_b),
                "df": round(df, 2),
                "method": "manual_welch",
            },
        )

    def _t_distribution_p_value(self, t: float, df: float) -> float:
        """Calculate the two-tailed p-value from a Student's t statistic.

        Args:
            t: Absolute t-statistic.
            df: Degrees of freedom.

        Returns:
            Two-tailed p-value.
        """
        return max(0.0, min(1.0, 2.0 * _student_t_survival(t, df)))

    def _normal_cdf(self, x: float) -> float:
        """Calculate the standard normal CDF.

        Args:
            x: Z-score.

        Returns:
            Cumulative probability.
        """
        return 0.5 * math.erfc(-x / math.sqrt(2.0))

    def _chi_square_p_value(self, chi2: float, df: int) -> float:
        """Calculate the upper-tail p-value for a chi-square statistic.

        Args:
            chi2: Chi-square statistic.
            df: Degrees of freedom.

        Returns:
            Upper-tail p-value.
        """
        if chi2 <= 0:
            return 1.0

        if df <= 0:
            return 1.0

        return _regularized_gamma_q(df / 2.0, chi2 / 2.0)
