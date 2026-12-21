"""Tests for reproducible experiment execution and benchmark reporting."""

import json
from types import SimpleNamespace

import pytest

from forge.core.schemas import (
    AgentConfig,
    FailureCategory,
    RunConfig,
    RunResult,
    RunStatus,
    TaskCategory,
    TaskSpec,
    Trajectory,
)
from forge.evaluation.metrics import compute_metrics_summary, proportion_confidence_interval
from forge.experiments.manager import ExperimentConfig, ExperimentManager
from forge.experiments.runner import ExperimentRunner
from forge.experiments.statistics import StatisticalAnalyzer


def _run_result(
    run_id: str,
    passed: bool,
    duration: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cost_usd: float | None = None,
) -> RunResult:
    result = RunResult(run_id=run_id, task_id="task-1", agent_id="agent-1", status=RunStatus.COMPLETED)
    result.passed = passed
    result.duration_seconds = duration
    result.diagnosis = SimpleNamespace(primary_category=FailureCategory.AGENT_FAILURE)
    result.trajectory = Trajectory(run_id=run_id, task_id="task-1", agent_id="agent-1")
    result.trajectory.total_token_usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }
    result.metadata = {}
    if cost_usd is not None:
        result.metadata["cost_usd"] = cost_usd
    return result


def test_proportion_confidence_interval_uses_wilson_score_bounds():
    interval = proportion_confidence_interval(50, 100)

    assert interval["n"] == 100
    assert interval["confidence_level"] == 0.95
    assert interval["lower_bound"] == pytest.approx(0.4038, abs=0.0001)
    assert interval["upper_bound"] == pytest.approx(0.5962, abs=0.0001)


def test_proportion_confidence_interval_handles_empty_and_boundary_samples():
    empty = proportion_confidence_interval(0, 0)
    all_passed = proportion_confidence_interval(10, 10)

    assert empty["lower_bound"] is None
    assert empty["upper_bound"] is None
    assert all_passed["lower_bound"] < 1.0
    assert all_passed["upper_bound"] == 1.0


@pytest.mark.parametrize(
    ("successes", "total"),
    [(1.5, 2), (float("nan"), 2), (float("inf"), 2), (True, 2), (1, 2.0)],
)
def test_proportion_confidence_interval_rejects_non_integer_counts(successes, total):
    with pytest.raises(ValueError, match="successes and total must be integers"):
        proportion_confidence_interval(successes, total)


@pytest.mark.parametrize("alpha", [0.0, 1.0, -0.1, 1.1, float("nan"), float("inf"), float("-inf")])
def test_statistical_analyzer_rejects_invalid_alpha(alpha):
    with pytest.raises(ValueError, match="alpha must be a finite value between 0 and 1"):
        StatisticalAnalyzer(alpha=alpha)


@pytest.mark.parametrize("alpha", [0.001, 0.05, 0.5, 0.999])
def test_statistical_analyzer_accepts_valid_alpha(alpha):
    assert StatisticalAnalyzer(alpha=alpha).alpha == alpha


@pytest.mark.parametrize(
    ("group_a", "group_b"),
    [([], [1.0, 2.0]), ([1.0], [1.0, 2.0]), ([1.0, 2.0], []), ([1.0, 2.0], [1.0])],
)
def test_effect_size_rejects_groups_with_fewer_than_two_samples(group_a, group_b):
    result = StatisticalAnalyzer().effect_size(group_a, group_b)

    assert result.test_name == "cohens_d"
    assert result.details == {"error": "Each group needs at least 2 samples"}


@pytest.mark.parametrize(
    ("group_a", "group_b"),
    [([1.0, 1.0], [1.0, 1.0]), ([1.0, 1.0], [2.0, 2.0])],
)
def test_effect_size_rejects_zero_pooled_variance(group_a, group_b):
    result = StatisticalAnalyzer().effect_size(group_a, group_b)

    assert result.test_name == "cohens_d"
    assert result.details == {"error": "Pooled standard deviation must be greater than zero"}


@pytest.mark.parametrize("use_scipy", [False, True])
def test_one_tailed_ttest_checks_group_a_greater_than_group_b(use_scipy):
    if use_scipy:
        pytest.importorskip("scipy")

    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = use_scipy
    group_a = [1.0, 2.0, 3.0]
    group_b = [0.0, 1.0, 2.0]

    two_tailed = analyzer.ttest(group_a, group_b)
    greater = analyzer.ttest(group_a, group_b, two_tailed=False)
    lesser = analyzer.ttest(group_b, group_a, two_tailed=False)

    assert greater.p_value == pytest.approx(two_tailed.p_value / 2)
    assert lesser.p_value == pytest.approx(1 - two_tailed.p_value / 2)


def test_manual_ttest_uses_student_t_distribution_for_p_value():
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False

    result = analyzer.ttest([1.0, 2.0], [3.0, 4.0])

    assert result.statistic == pytest.approx(-2.82842712474619)
    assert result.details["df"] == 2.0
    assert result.p_value == pytest.approx(0.10557280900008414)


@pytest.mark.parametrize("use_scipy", [False, True])
@pytest.mark.parametrize(
    ("group_a", "group_b"),
    [([2.0, 2.0], [2.0, 2.0]), ([3.0, 3.0], [1.0, 1.0])],
)
def test_ttest_rejects_zero_standard_error_groups(use_scipy, group_a, group_b):
    if use_scipy:
        pytest.importorskip("scipy")

    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = use_scipy

    result = analyzer.ttest(group_a, group_b)

    assert result.details == {"error": "Zero standard error"}


def test_confidence_interval_uses_requested_confidence_for_large_samples():
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False
    result = analyzer.confidence_interval(list(range(100)), confidence=0.90)

    assert result.details["confidence"] == 0.90
    assert result.details["ci_lower"] == pytest.approx(44.7280, abs=0.0001)
    assert result.details["ci_upper"] == pytest.approx(54.2720, abs=0.0001)


def test_confidence_interval_uses_t_critical_value_for_small_samples():
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False
    result = analyzer.confidence_interval([0.0, 2.0], confidence=0.90)

    assert result.details["ci_lower"] == pytest.approx(-5.3138, abs=0.0001)
    assert result.details["ci_upper"] == pytest.approx(7.3138, abs=0.0001)


def test_confidence_interval_rejects_single_sample():
    result = StatisticalAnalyzer().confidence_interval([1.0])

    assert result.test_name == "confidence_interval"
    assert result.details == {"error": "At least 2 samples are required"}


def test_confidence_interval_handles_large_equal_finite_samples():
    result = StatisticalAnalyzer().confidence_interval([1e308, 1e308])

    assert result.statistic == 1e308
    assert result.details["std"] == 0
    assert result.details["ci_lower"] == 1e308
    assert result.details["ci_upper"] == 1e308


def test_confidence_interval_handles_large_finite_spread():
    result = StatisticalAnalyzer().confidence_interval([1e200, -1e200])

    assert result.statistic == 0.0
    assert result.details["std"] == pytest.approx(1.4142135623730951e200)
    assert result.details["ci_lower"] < 0 < result.details["ci_upper"]


def test_ttest_handles_large_equal_finite_samples():
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False

    result = analyzer.ttest([1e308, 1e308], [0.0, 0.0])

    assert result.details == {"error": "Zero standard error"}


def test_ttest_handles_large_mean_with_finite_variance_in_other_group():
    result = StatisticalAnalyzer().ttest([1e307] * 20, list(range(20)))

    assert result.statistic > 1e300
    assert result.p_value == 0.0
    assert result.details["df"] == 19.0
    assert result.details["method"] == "manual_welch"


def test_ttest_handles_large_finite_variance_in_welch_degrees_of_freedom():
    result = StatisticalAnalyzer().ttest([1e200, -1e200], [1e200, -1e200])

    assert result.statistic == 0.0
    assert result.p_value == 1.0
    assert result.details["df"] == 2.0


def test_ttest_handles_finite_statistic_when_opposite_mean_difference_overflows():
    result = StatisticalAnalyzer().ttest([1.7e308, 1.69e308], [-1.69e308, -1.7e308])

    assert result.statistic == pytest.approx(480, rel=0.01)
    assert result.details["method"] == "manual_welch"


def test_effect_size_handles_large_equal_finite_samples():
    result = StatisticalAnalyzer().effect_size([1e308, 1e308], [0.0, 0.0])

    assert result.details == {"error": "Pooled standard deviation must be greater than zero"}


def test_effect_size_handles_finite_result_when_opposite_mean_difference_overflows():
    result = StatisticalAnalyzer().effect_size([1.7e308, 1.69e308], [-1.69e308, -1.7e308])

    assert result.statistic == pytest.approx(480, rel=0.01)
    assert result.details["interpretation"] == "large"


def test_effect_size_handles_large_mean_with_finite_variance_in_other_group():
    result = StatisticalAnalyzer().effect_size([1e307] * 20, list(range(20)))

    assert result.statistic > 1e300


def test_effect_size_handles_large_finite_spread():
    result = StatisticalAnalyzer().effect_size([1e200, -1e200], [1e200, -1e200])

    assert result.statistic == 0.0
    assert result.details["pooled_std"] == pytest.approx(1.4142135623730951e200)


def test_generate_report_handles_large_equal_finite_samples():
    report = StatisticalAnalyzer().generate_report([1e308, 1e308], [0.0, 0.0])

    assert report["groups"]["Group A"]["mean"] == 1e308
    assert report["groups"]["Group A"]["std"] == 0


def test_generate_report_handles_large_finite_spread():
    report = StatisticalAnalyzer().generate_report([1e200, -1e200], [1e200, -1e200])

    assert report["groups"]["Group A"]["mean"] == 0.0
    assert report["groups"]["Group A"]["std"] == pytest.approx(1.4142135623730951e200)
    assert report["tests"]["ttest"]["statistic"] == 0.0


def test_generate_report_does_not_emit_unrepresentable_standard_deviation():
    report = StatisticalAnalyzer().generate_report([1.7e308, -1.7e308], [1.0, 2.0])

    assert report["groups"]["Group A"]["std"] is None
    assert report["groups"]["Group A"]["confidence_interval"] == {"error": "Sample standard deviation must be finite"}


def test_generate_report_is_strict_json_safe_for_non_finite_samples():
    report = StatisticalAnalyzer().generate_report([1.0, float("nan")], [2.0, 3.0])

    assert report["groups"]["Group A"]["mean"] is None
    assert report["groups"]["Group A"]["std"] is None
    json.dumps(report, allow_nan=False)


def test_generate_report_does_not_claim_no_difference_when_analysis_fails():
    report = StatisticalAnalyzer().generate_report([1.0, float("nan")], [2.0, 3.0])

    assert "Sample values must all be finite" in report["summary"]
    assert "No statistically significant difference detected" not in report["summary"]


def test_confidence_interval_handles_confidence_close_to_one():
    result = StatisticalAnalyzer().confidence_interval(list(range(100)), confidence=0.9999999999999999)

    assert result.details["ci_lower"] < result.statistic < result.details["ci_upper"]


@pytest.mark.parametrize("confidence", [0.0, 1.0, -0.1, 1.1, float("nan")])
def test_confidence_interval_rejects_invalid_confidence(confidence):
    result = StatisticalAnalyzer().confidence_interval([1.0, 2.0], confidence=confidence)

    assert result.details == {"error": "Confidence level must be between 0 and 1"}


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_ttest_rejects_non_finite_samples(invalid_value):
    result = StatisticalAnalyzer().ttest([1.0, 2.0], [3.0, invalid_value])

    assert result.details == {"error": "Sample values must all be finite"}


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_effect_size_rejects_non_finite_samples(invalid_value):
    result = StatisticalAnalyzer().effect_size([1.0, 2.0], [3.0, invalid_value])

    assert result.details == {"error": "Sample values must all be finite"}


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_confidence_interval_rejects_non_finite_samples(invalid_value):
    result = StatisticalAnalyzer().confidence_interval([1.0, invalid_value])

    assert result.details == {"error": "Sample values must all be finite"}


def test_statistical_analyzer_rejects_unrepresentable_integer_samples():
    analyzer = StatisticalAnalyzer()
    oversized_value = 10**400

    results = (
        analyzer.ttest([oversized_value, oversized_value], [0.0, 1.0]),
        analyzer.effect_size([oversized_value, oversized_value], [0.0, 1.0]),
        analyzer.confidence_interval([oversized_value, oversized_value]),
    )

    assert all(result.details == {"error": "Sample values must all be finite"} for result in results)


def test_generate_report_handles_unrepresentable_integer_samples():
    oversized_value = 10**400
    report = StatisticalAnalyzer().generate_report([oversized_value, oversized_value], [0.0, 1.0])

    assert report["groups"]["Group A"]["mean"] is None
    assert report["groups"]["Group A"]["std"] is None
    json.dumps(report, allow_nan=False)


def test_chi_square_rejects_negative_observed_frequencies():
    result = StatisticalAnalyzer().chi_square([-1, 3])

    assert result.details == {"error": "Observed frequencies must be non-negative"}


def test_chi_square_rejects_zero_total_observed_frequency():
    result = StatisticalAnalyzer().chi_square([0, 0])

    assert result.details == {"error": "Observed frequencies must sum to more than zero"}


def test_chi_square_rejects_non_positive_expected_frequencies():
    result = StatisticalAnalyzer().chi_square([1, 1], expected=[0, 2])

    assert result.details == {"error": "Expected frequencies must be greater than zero"}


def test_chi_square_rejects_expected_frequencies_with_different_total():
    result = StatisticalAnalyzer().chi_square([10, 10], expected=[5, 5])

    assert result.details == {"error": "Expected frequencies must sum to observed total"}


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_chi_square_rejects_non_finite_observed_frequencies(invalid_value):
    result = StatisticalAnalyzer().chi_square([1, invalid_value])

    assert result.details == {"error": "Observed frequencies must all be finite"}


def test_chi_square_rejects_unrepresentable_integer_frequency():
    result = StatisticalAnalyzer().chi_square([10**400, 1])

    assert result.details == {"error": "Observed frequencies must all be finite"}


def test_chi_square_rejects_unrepresentable_integer_frequency_total():
    result = StatisticalAnalyzer().chi_square([10**308, 10**308])

    assert result.details == {"error": "Frequency totals must be finite"}


def test_chi_square_rejects_unrepresentable_integer_expected_total():
    result = StatisticalAnalyzer().chi_square([10, 10], expected=[10**308, 10**308])

    assert result.details == {"error": "Frequency totals must be finite"}


@pytest.mark.parametrize("invalid_value", [float("nan"), float("inf"), float("-inf")])
def test_chi_square_rejects_non_finite_expected_frequencies(invalid_value):
    result = StatisticalAnalyzer().chi_square([1, 1], expected=[1, invalid_value])

    assert result.details == {"error": "Expected frequencies must all be finite"}


def test_chi_square_rejects_a_single_category():
    result = StatisticalAnalyzer().chi_square([5])

    assert result.details == {"error": "At least 2 categories are required"}


def test_chi_square_accepts_valid_frequencies():
    result = StatisticalAnalyzer().chi_square([10, 10], expected=[10, 10])

    assert result.statistic == 0
    assert result.p_value == 1
    assert result.details == {"df": 1, "observed": [10, 10], "expected": [10, 10]}


def test_chi_square_avoids_overflow_for_large_finite_frequencies():
    result = StatisticalAnalyzer().chi_square([1e308, 0], expected=[5e307, 5e307])

    assert result.statistic == pytest.approx(1e308)


def test_chi_square_rejects_unrepresentable_statistic():
    result = StatisticalAnalyzer().chi_square([1e308, 0], expected=[1e-300, 1e308])

    assert result.details == {"error": "Chi-square statistic must be finite"}


def test_chi_square_p_value_is_accurate_near_the_expected_fit():
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False

    result = analyzer.chi_square([12, 8], expected=[10, 10])

    assert result.p_value == pytest.approx(0.3711, abs=0.01)


@pytest.mark.parametrize(
    ("observed", "expected", "expected_p_value"),
    [
        ([10, 0], [5, 5], 0.00156540225800255),
        ([10, 0, 0], [5, 2.5, 2.5], 0.006737946999085467),
    ],
)
def test_chi_square_fallback_uses_accurate_low_degrees_of_freedom_tail(observed, expected, expected_p_value):
    analyzer = StatisticalAnalyzer()
    analyzer._has_scipy = False

    result = analyzer.chi_square(observed, expected=expected)

    assert result.statistic == pytest.approx(10.0)
    assert result.p_value == pytest.approx(expected_p_value)


def test_chi_square_accepts_expected_totals_with_floating_point_rounding():
    result = StatisticalAnalyzer().chi_square([0, 0, 1], expected=[0.1, 0.2, 0.6999999999999999])

    assert result.statistic is not None
    assert result.details["expected"] == [0.1, 0.2, 0.7]


def test_metrics_summary_reports_latency_tokens_and_observed_cost():
    results = [
        _run_result("run-1", True, 1.0, prompt_tokens=10, completion_tokens=5, cost_usd=0.02),
        _run_result("run-2", False, 2.0, prompt_tokens=30, completion_tokens=10),
    ]

    metrics = compute_metrics_summary(results)

    assert metrics["success_rate_confidence_interval"]["n"] == 2
    assert metrics["median_duration_seconds"] == 1.5
    assert metrics["p95_duration_seconds"] == 2.0
    assert metrics["total_prompt_tokens"] == 40
    assert metrics["total_completion_tokens"] == 15
    assert metrics["average_prompt_tokens"] == 20.0
    assert metrics["token_usage_runs"] == 2
    assert metrics["total_cost_usd"] == 0.02
    assert metrics["average_cost_usd"] == 0.02
    assert metrics["cost_observations"] == 1


def test_experiment_runner_supports_repeats_and_respects_max_runs():
    manager = ExperimentManager()
    runner = ExperimentRunner(manager)
    calls = []

    def run_task(task_id: str, agent_type: str) -> RunResult:
        calls.append((task_id, agent_type))
        return _run_result(f"agent-run-{len(calls)}", True, 0.5)

    config = ExperimentConfig(
        name="repeatable benchmark",
        hypothesis="repeat runs improve confidence",
        agent_model="test-model",
        task_source="heldout",
        max_runs=3,
        repetitions_per_task=2,
        seed=17,
    )
    result = runner.run_experiment(config, ["task-1", "task-2"], orchestrator_run=run_task)
    runs = manager.get_runs(result.experiment_id)

    assert calls == [("task-1", "mock"), ("task-1", "mock"), ("task-2", "mock")]
    assert len({run.run_id for run in runs}) == 3
    assert [run.result.metadata["repeat_index"] for run in runs] == [1, 2, 1]
    assert all(run.result.metadata["experiment_seed"] == 17 for run in runs)
    assert result.metrics["agent_model"] == "test-model"
    assert result.metrics["task_source"] == "heldout"
    assert result.metrics["repetitions_per_task"] == 2


def test_openai_agent_token_usage_is_scoped_to_each_execution():
    from forge.agents.openai_compatible import OpenAICompatibleAgent

    class FakeToolCall:
        id = "call-1"
        function = SimpleNamespace(name="finish_task", arguments=json.dumps({"success": True}))

        def model_dump(self):
            return {"id": self.id, "function": {"name": self.function.name}}

    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[FakeToolCall()], content=None))],
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: response)))
    agent = OpenAICompatibleAgent(AgentConfig(agent_type="openai_compatible", model="test-model"))
    agent._get_client = lambda: client
    task = TaskSpec(world_id="world-1", category=TaskCategory.BUG_REPAIR, description="fix a bug")

    first = agent.execute(task, None, RunConfig(task_id=task.task_id, agent_id=agent.agent_id))
    second = agent.execute(task, None, RunConfig(task_id=task.task_id, agent_id=agent.agent_id))

    assert first.total_token_usage == {"prompt_tokens": 7, "completion_tokens": 3}
    assert second.total_token_usage == {"prompt_tokens": 7, "completion_tokens": 3}
