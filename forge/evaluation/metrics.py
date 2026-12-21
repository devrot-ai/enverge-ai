"""Evaluation metrics computation.

Provides functions to compute success rate, pass@k, verifier quality,
and other evaluation metrics from run results.
"""

from __future__ import annotations

import math
from numbers import Integral
from statistics import NormalDist, median
from typing import Any

from forge.core.schemas import FailureCategory, RunResult


def compute_success_rate(results: list[RunResult]) -> float:
    """Compute the overall success rate.

    Only counts valid completed runs (excludes infrastructure failures
    and invalid tasks from the denominator).

    Args:
        results: List of run results.

    Returns:
        Success rate between 0.0 and 1.0.
    """
    valid_runs = _valid_runs_for_success_rate(results)

    if not valid_runs:
        return 0.0

    successes = sum(1 for r in valid_runs if r.passed)
    return successes / len(valid_runs)


def _valid_runs_for_success_rate(results: list[RunResult]) -> list[RunResult]:
    valid_runs = []
    excluded_categories = {
        category.value for category in (FailureCategory.ENVIRONMENT_FAILURE, FailureCategory.INFRASTRUCTURE_FAILURE)
    }
    for result in results:
        status = getattr(result.status, "value", result.status)
        diagnosis = result.diagnosis
        category = getattr(diagnosis, "primary_category", None) if diagnosis is not None else None
        category = getattr(category, "value", category)
        if status in ("completed", "failed") and diagnosis is not None and category not in excluded_categories:
            valid_runs.append(result)
    return valid_runs


def proportion_confidence_interval(
    successes: int,
    total: int,
    confidence: float = 0.95,
) -> dict[str, float | int | None]:
    """Calculate a Wilson score confidence interval for a binomial proportion."""
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    if any(not isinstance(value, Integral) or isinstance(value, bool) for value in (successes, total)):
        raise ValueError("successes and total must be integers")
    if total < 0 or successes < 0 or successes > total:
        raise ValueError("successes and total must satisfy 0 <= successes <= total")
    if total == 0:
        return {
            "lower_bound": None,
            "upper_bound": None,
            "n": 0,
            "confidence_level": confidence,
        }

    proportion = successes / total
    z_score = NormalDist().inv_cdf((1 + confidence) / 2)
    z_squared = z_score**2
    denominator = 1 + z_squared / total
    center = (proportion + z_squared / (2 * total)) / denominator
    margin = z_score * math.sqrt(proportion * (1 - proportion) / total + z_squared / (4 * total**2)) / denominator
    return {
        "lower_bound": round(max(0.0, center - margin), 6),
        "upper_bound": round(min(1.0, center + margin), 6),
        "n": total,
        "confidence_level": confidence,
    }


def compute_pass_at_k(results: list[RunResult], k: int = 1) -> float:
    """Compute pass@k metric.

    pass@k estimates the probability that at least k independent
    attempts at the same task would succeed.

    Args:
        results: List of run results.
        k: Number of attempts.

    Returns:
        pass@k value between 0.0 and 1.0.
    """
    # Group results by task
    task_results: dict[str, list[bool]] = {}
    for r in results:
        if r.task_id not in task_results:
            task_results[r.task_id] = []
        task_results[r.task_id].append(r.passed)

    if not task_results:
        return 0.0

    pass_at_k_values = []
    for task_id, passed_list in task_results.items():
        n = len(passed_list)
        c = sum(passed_list)
        # Probability that none of k samples are correct
        if n >= k:
            # Estimate: (1 - c/n)^k approximates failure probability

            fail_prob = max(0.0, 1.0 - c / n)
            pass_at_k_values.append(1.0 - fail_prob**k)
        elif c > 0:
            pass_at_k_values.append(1.0)
        else:
            pass_at_k_values.append(0.0)

    return sum(pass_at_k_values) / len(pass_at_k_values)


def compute_verifier_quality(results: list[RunResult]) -> dict[str, float]:
    """Compute verifier quality metrics.

    Measures false positive and false negative rates of the verifier.

    Args:
        results: List of run results.

    Returns:
        Dictionary with verifier quality metrics.
    """
    verified = [r for r in results if r.verification is not None]

    if not verified:
        return {
            "false_positive_rate": 0.0,
            "false_negative_rate": 0.0,
            "verification_rate": 0.0,
        }

    # Verifications where agent believed success but verifier said fail
    false_positives = sum(
        1
        for r in verified
        if bool(r.agent_believes_success) and r.verification is not None and not r.verification.passed
    )

    # Verifications where agent believed failure but verifier said pass
    false_negatives = sum(
        1 for r in verified if not r.agent_believes_success and r.verification is not None and r.verification.passed
    )

    total_believed_success = sum(1 for r in verified if bool(r.agent_believes_success))
    total_believed_failure = sum(1 for r in verified if not r.agent_believes_success)

    return {
        "false_positive_rate": (false_positives / total_believed_success if total_believed_success > 0 else 0.0),
        "false_negative_rate": (false_negatives / total_believed_failure if total_believed_failure > 0 else 0.0),
        "verification_rate": len(verified) / len(results) if results else 0.0,
    }


def compute_failure_distribution(results: list[RunResult]) -> dict[str, int]:
    """Compute the distribution of failure categories.

    Args:
        results: List of run results.

    Returns:
        Dictionary mapping failure category to count.
    """
    distribution = {
        "agent_failure": 0,
        "environment_failure": 0,
        "invalid_task": 0,
        "verifier_failure": 0,
        "infrastructure_failure": 0,
        "uncertain": 0,
        "success": 0,
    }

    for r in results:
        if r.passed:
            distribution["success"] += 1
        elif r.diagnosis:
            category = r.diagnosis.primary_category.value
            if category in distribution:
                distribution[category] += 1

    return distribution


def compute_average_duration(results: list[RunResult]) -> float:
    """Compute average run duration.

    Args:
        results: List of run results.

    Returns:
        Average duration in seconds.
    """
    durations = [r.duration_seconds for r in results if r.duration_seconds > 0]
    if not durations:
        return 0.0
    return sum(durations) / len(durations)


def compute_metrics_summary(results: list[RunResult]) -> dict[str, Any]:
    """Compute a comprehensive metrics summary.

    Args:
        results: List of run results.

    Returns:
        Dictionary with all key metrics.
    """
    valid_runs = _valid_runs_for_success_rate(results)
    success_count = sum(1 for result in valid_runs if result.passed)
    success_interval = proportion_confidence_interval(success_count, len(valid_runs))
    durations = [result.duration_seconds for result in results if result.duration_seconds > 0]
    token_usage = [usage for result in results if (usage := _extract_token_usage(result)) is not None]
    prompt_tokens = sum(usage["prompt_tokens"] for usage in token_usage)
    completion_tokens = sum(usage["completion_tokens"] for usage in token_usage)
    total_tokens = sum(usage["total_tokens"] for usage in token_usage)
    costs = [cost for result in results if (cost := _extract_cost(result)) is not None]

    return {
        "total_runs": len(results),
        "success_rate": compute_success_rate(results),
        "success_rate_confidence_interval": success_interval,
        "pass_at_1": compute_pass_at_k(results, 1),
        "pass_at_3": compute_pass_at_k(results, 3),
        "verifier_quality": compute_verifier_quality(results),
        "failure_distribution": compute_failure_distribution(results),
        "average_duration_seconds": compute_average_duration(results),
        "median_duration_seconds": round(median(durations), 2) if durations else 0.0,
        "p95_duration_seconds": round(_percentile(durations, 0.95), 2) if durations else 0.0,
        "token_usage_runs": len(token_usage),
        "total_prompt_tokens": prompt_tokens,
        "total_completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "average_prompt_tokens": round(prompt_tokens / len(token_usage), 2) if token_usage else 0.0,
        "average_completion_tokens": round(completion_tokens / len(token_usage), 2) if token_usage else 0.0,
        "average_total_tokens": round(total_tokens / len(token_usage), 2) if token_usage else 0.0,
        "cost_observations": len(costs),
        "total_cost_usd": round(sum(costs), 6) if costs else None,
        "average_cost_usd": round(sum(costs) / len(costs), 6) if costs else None,
    }


def _extract_token_usage(result: RunResult) -> dict[str, int] | None:
    usage = getattr(result.trajectory, "total_token_usage", None) if result.trajectory else None
    if not usage:
        usage = result.metadata.get("token_usage") if result.metadata else None
    if not isinstance(usage, dict):
        return None

    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")
    if prompt is None and completion is None and total is None:
        return None
    prompt_count = _nonnegative_int(prompt)
    completion_count = _nonnegative_int(completion)
    total_count = _nonnegative_int(total) if total is not None else prompt_count + completion_count
    return {
        "prompt_tokens": prompt_count,
        "completion_tokens": completion_count,
        "total_tokens": total_count,
    }


def _extract_cost(result: RunResult) -> float | None:
    metadata_cost = result.metadata.get("cost_usd") if result.metadata else None
    usage_cost = None
    if result.trajectory and result.trajectory.total_token_usage:
        usage_cost = result.trajectory.total_token_usage.get("cost_usd")
    value = metadata_cost if metadata_cost is not None else usage_cost
    if not isinstance(value, (int, float, str)):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _percentile(values: list[float], percentile: float) -> float:
    """Return a nearest-rank percentile for a non-empty sample."""
    ordered = sorted(values)
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[rank - 1]
