"""Root-cause classification (reporting/classification.py) -- pilot
feedback Part 2: the report must separate auth/credential and
environment/config failures from real application defects, not flatten
everything into one undifferentiated Fail bucket."""

from vqa.reporting.classification import (
    APPLICATION_DEFECT,
    AUTH_CREDENTIAL,
    ENVIRONMENT_CONFIG,
    blocked_root_cause,
    classify_root_cause,
    default_priority,
    default_severity,
)


def _fail_result(status, body=None, test_id="op.happy", metadata=None):
    return {
        "test_id": test_id,
        "operation_id": "op",
        "status": "Fail",
        "actual_status": status,
        "response": {"status": status, "headers": {}, "body": body or {}},
        "error": "boom",
        "metadata": metadata or {},
    }


def test_pass_results_are_not_classified():
    result = _fail_result(200)
    result["status"] = "Pass"
    assert classify_root_cause(result) is None


def test_401_and_403_default_to_auth_credential():
    assert classify_root_cause(_fail_result(401)) == AUTH_CREDENTIAL
    assert classify_root_cause(_fail_result(403)) == AUTH_CREDENTIAL


def test_5xx_defaults_to_environment_config():
    assert classify_root_cause(_fail_result(500)) == ENVIRONMENT_CONFIG
    assert classify_root_cause(_fail_result(503)) == ENVIRONMENT_CONFIG


def test_other_statuses_default_to_application_defect():
    assert classify_root_cause(_fail_result(422)) == APPLICATION_DEFECT
    assert classify_root_cause(_fail_result(409)) == APPLICATION_DEFECT


def test_status_override_wins_over_the_heuristic():
    overrides = {"status": {"500": APPLICATION_DEFECT}}
    assert classify_root_cause(_fail_result(500), overrides) == APPLICATION_DEFECT


def test_error_code_override_wins_over_the_status_heuristic():
    overrides = {"error_code": {"DYNAMODB_TABLE_MISSING": ENVIRONMENT_CONFIG}}
    body = {"error_code": "DYNAMODB_TABLE_MISSING"}
    # 422 would default to application defect without the override.
    assert classify_root_cause(_fail_result(422, body=body), overrides) == ENVIRONMENT_CONFIG


def test_default_severity_and_priority_follow_category():
    auth_result = _fail_result(401)
    assert default_severity(auth_result, AUTH_CREDENTIAL) == "High"
    assert default_priority(auth_result, AUTH_CREDENTIAL) == "P1"

    defect_result = _fail_result(422)
    assert default_priority(defect_result, APPLICATION_DEFECT) == "P2"


def test_security_relevant_case_names_always_escalate_to_p1():
    result = _fail_result(422, test_id="case.auth.cross_tenant_isolation")
    result["metadata"] = {"case_name": "cross-tenant isolation is enforced"}
    assert default_priority(result, APPLICATION_DEFECT) == "P1"
    assert default_severity(result, APPLICATION_DEFECT) == "High"


def test_blocked_root_cause_groups_identical_causes_despite_a_changing_trace_id():
    reason_template = (
        "could not build a required fixture: Path '$.license_id': no key 'license_id' in "
        "{{'error_code': 'AUTH_APP_NOT_REGISTERED', 'trace_id': '{trace}'}}"
    )
    result_a = {"error": reason_template.format(trace="trace_aaa")}
    result_b = {"error": reason_template.format(trace="trace_bbb")}
    assert blocked_root_cause(result_a) == blocked_root_cause(result_b)
    assert "AUTH_APP_NOT_REGISTERED" in blocked_root_cause(result_a)


def test_blocked_root_cause_falls_back_to_a_capped_prefix_without_an_error_code():
    result = {"error": "x" * 500}
    cause = blocked_root_cause(result)
    assert len(cause) <= 140


# -- 5xx on a deliberately-bad request is an application defect, not environment --------


def test_5xx_on_a_test_that_expected_a_single_client_error_status_is_an_application_defect():
    result = _fail_result(500)
    result["expected_status"] = 422  # e.g. G3/G6's validation_error_status
    assert classify_root_cause(result) == APPLICATION_DEFECT


def test_5xx_on_a_test_that_expected_a_client_error_range_is_an_application_defect():
    result = _fail_result(500, metadata={"expect": {"status_range": [400, 499]}})
    assert classify_root_cause(result) == APPLICATION_DEFECT


def test_5xx_on_a_happy_path_expectation_stays_environment_config():
    # G1 expects a 2xx -- an unexpected 500 here is NOT "a deliberately bad
    # request crashed the app", so the original, broader heuristic still applies.
    result = _fail_result(500)
    result["expected_status"] = 201
    assert classify_root_cause(result) == ENVIRONMENT_CONFIG


def test_5xx_with_a_range_that_includes_5xx_itself_stays_environment_config():
    # A range that isn't entirely within 400-499 wasn't "expecting a clean
    # client-error rejection" in the first place -- no reclassification.
    result = _fail_result(500, metadata={"expect": {"status_range": [400, 599]}})
    assert classify_root_cause(result) == ENVIRONMENT_CONFIG


def test_5xx_with_no_expectation_recorded_stays_environment_config():
    result = _fail_result(503)
    assert classify_root_cause(result) == ENVIRONMENT_CONFIG


def test_an_override_still_wins_over_the_client_error_reclassification():
    overrides = {"status": {"500": ENVIRONMENT_CONFIG}}
    result = _fail_result(500)
    result["expected_status"] = 422
    assert classify_root_cause(result, overrides) == ENVIRONMENT_CONFIG
