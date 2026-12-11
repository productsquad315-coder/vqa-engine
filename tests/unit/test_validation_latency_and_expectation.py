from vqa.execution.transport import Response
from vqa.validation.expectation import check_expectation, get_by_dotted_path
from vqa.validation.latency_check import check_latency


# -- G5 latency ---------------------------------------------------------


def test_latency_is_a_noop_with_no_threshold_configured():
    result = check_latency(5000, None)
    assert result.passed
    assert result.details["elapsed_ms"] == 5000


def test_latency_passes_under_threshold():
    result = check_latency(100, threshold_ms=200)
    assert result.passed


def test_latency_fails_over_threshold():
    result = check_latency(300, threshold_ms=200)
    assert not result.passed
    assert "300" in result.reason


# -- declared-case expectation matcher -------------------------------------


def _response(status, body):
    return Response(status=status, headers={}, body=body, elapsed_ms=1)


def test_status_mismatch_fails():
    result = check_expectation({"status": 409}, _response(200, {}))
    assert not result.passed
    assert result.expected == 409
    assert result.actual == 200


def test_simple_scalar_body_field_match():
    result = check_expectation(
        {"status": 409, "body": {"error_code": "CONFLICT_WIDGET_ALREADY_ACTIVE"}},
        _response(409, {"error_code": "CONFLICT_WIDGET_ALREADY_ACTIVE"}),
    )
    assert result.passed


def test_nested_dotted_path_field_match():
    result = check_expectation(
        {"status": 200, "body": {"code.status": "revoked"}},
        _response(200, {"code": {"status": "revoked"}}),
    )
    assert result.passed


def test_missing_field_fails():
    result = check_expectation({"status": 200, "body": {"nope": "x"}}, _response(200, {}))
    assert not result.passed
    assert "missing" in result.reason


def test_list_subset_matching_passes_when_every_expected_item_is_found():
    expect = {
        "status": 200,
        "body": {"events": [{"event_id": "e1"}, {"event_id": "e2"}]},
    }
    actual = _response(
        200,
        {"events": [{"event_id": "e0", "extra": 1}, {"event_id": "e1"}, {"event_id": "e2", "extra": 2}]},
    )
    result = check_expectation(expect, actual)
    assert result.passed


def test_list_subset_matching_fails_when_an_expected_item_is_absent():
    expect = {"status": 200, "body": {"events": [{"event_id": "e1"}, {"event_id": "e_missing"}]}}
    actual = _response(200, {"events": [{"event_id": "e1"}]})
    result = check_expectation(expect, actual)
    assert not result.passed


def test_get_by_dotted_path_helper():
    assert get_by_dotted_path({"a": {"b": 5}}, "a.b") == 5
    from vqa.validation.expectation import _MISSING

    assert get_by_dotted_path({"a": {}}, "a.b") is _MISSING


def test_expectation_does_not_treat_a_boolean_as_the_integer_it_equals_in_python():
    response = Response(status=200, headers={}, body={"active": 1, "n": True}, elapsed_ms=1)
    assert not check_expectation({"status": 200, "body": {"active": True}}, response).passed
    assert not check_expectation({"status": 200, "body": {"n": 1}}, response).passed
    assert check_expectation({"status": 200, "body": {"active": 1, "n": True}}, response).passed


def test_an_expectation_with_only_a_body_does_not_crash_on_the_missing_status():
    response = Response(status=200, headers={}, body={"a": 1}, elapsed_ms=1)
    assert check_expectation({"body": {"a": 1}}, response).passed
