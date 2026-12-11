from vqa.results.classifier import classify, safe_check
from vqa.validation.model import CheckResult, FailureCategory


def test_all_pass_is_pass():
    v = classify(CheckResult.ok(), CheckResult.ok(), CheckResult.ok())
    assert v.status == "Pass"


def test_contract_failure_wins_over_others():
    contract_fail = CheckResult.fail(FailureCategory.CONTRACT, "contract broke")
    expectation_fail = CheckResult.fail(FailureCategory.EXPECTATION, "expectation broke")
    v = classify(contract_fail, expectation_fail, CheckResult.ok())
    assert v.status == "Fail"
    assert v.reason == "contract broke"


def test_expectation_failure_wins_over_latency():
    expectation_fail = CheckResult.fail(FailureCategory.EXPECTATION, "expectation broke")
    latency_fail = CheckResult.fail(FailureCategory.LATENCY, "too slow")
    v = classify(CheckResult.ok(), expectation_fail, latency_fail)
    assert v.status == "Fail"
    assert v.reason == "expectation broke"


def test_latency_only_failure_reported_when_alone():
    latency_fail = CheckResult.fail(FailureCategory.LATENCY, "too slow")
    v = classify(CheckResult.ok(), CheckResult.ok(), latency_fail)
    assert v.status == "Fail"
    assert v.reason == "too slow"


def test_blocked_takes_priority_and_skips_checks_entirely():
    v = classify(CheckResult.fail(FailureCategory.CONTRACT, "irrelevant"), blocked_reason="needs a fixture")
    assert v.status == "Blocked"
    assert v.reason == "needs a fixture"


def test_not_executed_reported():
    v = classify(not_executed_reason="smoke gate failed")
    assert v.status == "Not Executed"


def test_engine_error_takes_top_priority():
    v = classify(
        CheckResult.fail(FailureCategory.CONTRACT, "irrelevant"),
        blocked_reason="irrelevant too",
        engine_error="a bug in this engine",
    )
    assert v.status == "EngineError"
    assert v.reason == "a bug in this engine"


def test_safe_check_returns_result_on_success():
    result, error = safe_check(lambda: CheckResult.ok())
    assert error is None
    assert result.passed


def test_safe_check_converts_exception_to_engine_error_not_a_fail():
    def bad_check():
        raise ValueError("bug!")

    result, error = safe_check(bad_check)
    assert result is None
    assert error is not None
    assert "ValueError" in error
    assert "bug!" in error
