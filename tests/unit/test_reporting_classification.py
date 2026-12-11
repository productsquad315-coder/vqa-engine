"""Root-cause classification (reporting/classification.py) -- pilot
feedback Part 2: the report must separate auth/credential and
environment/config failures from real application defects, not flatten
everything into one undifferentiated Fail bucket."""

from vqa.reporting.classification import (
    APPLICATION_DEFECT,
    API_PRODUCT_DEFECT,
    AUTH_CREDENTIAL,
    CONFIGURATION_ERROR,
    ENVIRONMENT_CONFIG,
    INVALID_TEST_DATA,
    TARGET_ENVIRONMENT_FAILURE,
    VQA_ENGINE_ERROR,
    classify_failure,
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


def test_recorded_cause_takes_precedence_over_status_guess():
    result = _fail_result(500)
    result["cause"] = "contract mismatch"
    assert classify_root_cause(result) == "contract mismatch"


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


def test_sarif_severity_controls_bug_tracking_defaults():
    error = _fail_result(0, metadata={"external_format": "sarif", "severity": "error"})
    warning = _fail_result(0, metadata={"external_format": "sarif", "severity": "warning"})
    assert default_severity(error, APPLICATION_DEFECT) == "High"
    assert default_priority(error, APPLICATION_DEFECT) == "P1"
    assert default_severity(warning, APPLICATION_DEFECT) == "Medium"
    assert default_priority(warning, APPLICATION_DEFECT) == "P2"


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


# -- explicit project overrides outrank the recorded cause -------------------


def test_status_override_wins_over_a_recorded_cause():
    result = _fail_result(500)
    result["cause"] = "contract mismatch"  # every new run records one
    overrides = {"status": {"500": ENVIRONMENT_CONFIG}}
    assert classify_root_cause(result, overrides) == ENVIRONMENT_CONFIG


def test_error_code_override_wins_over_a_recorded_cause():
    result = _fail_result(422, body={"error_code": "DYNAMODB_TABLE_MISSING"})
    result["cause"] = "API behavior"
    overrides = {"error_code": {"DYNAMODB_TABLE_MISSING": ENVIRONMENT_CONFIG}}
    assert classify_root_cause(result, overrides) == ENVIRONMENT_CONFIG


def test_recorded_cause_is_kept_when_no_override_matches():
    result = _fail_result(500)
    result["cause"] = "contract mismatch"
    assert classify_root_cause(result, {"status": {"503": ENVIRONMENT_CONFIG}}) == "contract mismatch"


# -- operator-facing five-way classification ---------------------------------


def test_failure_classification_preserves_pass_and_not_executed_as_non_failures():
    assert classify_failure({"status": "Pass"}) is None
    assert classify_failure({"status": "Not Executed"}) is None


def test_failure_classification_maps_runner_recorded_causes():
    cases = {
        "API behavior": API_PRODUCT_DEFECT,
        "contract mismatch": API_PRODUCT_DEFECT,
        "test data": INVALID_TEST_DATA,
        "needs review": INVALID_TEST_DATA,
        "configuration": CONFIGURATION_ERROR,
        "request construction": CONFIGURATION_ERROR,
        "environment": TARGET_ENVIRONMENT_FAILURE,
        "cleanup": TARGET_ENVIRONMENT_FAILURE,
        "engine": VQA_ENGINE_ERROR,
    }
    for cause, expected in cases.items():
        classified = classify_failure({"status": "Fail", "cause": cause})
        assert classified is not None
        assert classified.category == expected


def test_engine_error_is_never_reported_as_a_target_defect():
    classified = classify_failure({"status": "EngineError", "error": "unexpected bug"})
    assert classified is not None
    assert classified.category == VQA_ENGINE_ERROR
    assert classified.confidence == "high"


def test_status_only_legacy_rows_have_safe_five_way_fallbacks():
    assert classify_failure(_fail_result(422)).category == API_PRODUCT_DEFECT
    assert classify_failure(_fail_result(503)).category == TARGET_ENVIRONMENT_FAILURE
    assert classify_failure(_fail_result(401)).category == CONFIGURATION_ERROR


def test_explicit_override_outranks_a_recorded_cause_for_five_way_classification():
    result = _fail_result(500)
    result["cause"] = "API behavior"
    override = {"status": {"500": CONFIGURATION_ERROR}}
    classified = classify_failure(result, override)
    assert classified is not None
    assert classified.category == CONFIGURATION_ERROR
    assert classified.confidence == "high"


def test_blocked_result_without_recorded_cause_is_configuration_not_api_defect():
    classified = classify_failure({"status": "Blocked", "error": "missing fixture"})
    assert classified is not None
    assert classified.category == CONFIGURATION_ERROR
