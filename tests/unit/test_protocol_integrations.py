"""Focused contract tests for the data-only protocol adapter foundations."""

from __future__ import annotations

from vqa.integrations.protocols import (
    normalize_asyncapi_results,
    normalize_grpc_results,
    normalize_message_contract_results,
    normalize_pact_results,
)
from vqa.results import TestResult as ResultRecord


RESULT_KEYS = {
    "test_id", "operation_id", "rule", "status", "expected_status", "actual_status",
    "elapsed_ms", "request", "response", "error", "metadata", "cause", "evidence",
}


def _assert_compatible(result, protocol):
    assert set(result) == RESULT_KEYS
    assert result["rule"] == "EXT"
    assert result["metadata"]["api_protocol"] == protocol
    assert result["metadata"]["adapter_schema_version"] == 1
    assert result["request"] == {}
    assert result["response"] is None


def test_pact_json_outcomes_are_normalized_and_sorted_deterministically():
    payload = {
        "version": "2",
        "interactions": [
            {"description": "z failure", "providerState": "ready", "status": "failed",
             "mismatches": [{"type": "BodyMismatch", "message": "body differs"}]},
            {"description": "a success", "providerState": "ready", "status": "passed", "duration_ms": 7},
        ],
    }
    forward = normalize_pact_results(payload)
    reverse = normalize_pact_results({**payload, "interactions": list(reversed(payload["interactions"]))})

    assert [item["test_id"] for item in forward] == [item["test_id"] for item in reverse]
    assert [item["status"] for item in forward] == ["Pass", "Fail"]
    assert forward[1]["cause"] == "contract mismatch"
    assert forward[1]["error"] == "body differs"
    assert forward[0]["elapsed_ms"] == 7
    _assert_compatible(forward[0], "pact")


def test_test_identity_survives_outcome_and_timing_changes():
    passing = normalize_pact_results({
        "interactions": [{"providerState": "ready", "description": "get pet", "status": "passed", "elapsed_ms": 2}]
    })[0]
    failing = normalize_pact_results({
        "interactions": [{"providerState": "ready", "description": "get pet", "status": "failed", "elapsed_ms": 900}]
    })[0]
    assert passing["test_id"] == failing["test_id"]
    assert ResultRecord(**passing).to_json_dict() == passing


def test_pact_accepts_parsed_junit_style_outcomes():
    results = normalize_pact_results({
        "testsuites": [{"name": "provider", "testcases": [
            {"name": "interaction one", "status": "passed", "duration": "0.25"},
            {"name": "interaction two", "failure": {"message": "wrong status"}},
            {"name": "interaction three", "skipped": True},
        ]}]
    })
    by_name = {result["metadata"]["identity"].split(":")[-1]: result for result in results}
    assert by_name["interaction one"]["status"] == "Pass"
    assert by_name["interaction two"]["status"] == "Fail"
    assert by_name["interaction three"]["status"] == "Not Executed"
    assert by_name["interaction one"]["elapsed_ms"] == 250


def test_asyncapi_channel_and_message_results_are_normalized():
    results = normalize_asyncapi_results({
        "version": "3.0.0",
        "validations": [
            {"channel": "orders", "operation": "subscribe", "message_name": "OrderCreated", "valid": True},
            {"channel": "orders", "operation": "publish", "message_name": "OrderRejected", "valid": False,
             "violations": [{"message": "amount must be positive"}]},
        ],
    })
    assert [result["status"] for result in results] == ["Fail", "Pass"]
    assert results[0]["error"] == "amount must be positive"
    _assert_compatible(results[0], "asyncapi")


def test_grpcurl_codes_and_protobuf_checks_are_normalized():
    results = normalize_grpc_results({
        "tool_version": "1.9.3",
        "checks": {
            "shop.Catalog/Get": {"grpc_code": "OK", "kind": "response-schema"},
            "shop.Catalog/Put": {"grpc_code": 3, "kind": "response-schema", "message": "invalid response"},
        },
    })
    assert [result["status"] for result in results] == ["Pass", "Fail"]
    assert results[1]["error"] == "invalid response"
    assert results[0]["metadata"]["tool_version"] == "1.9.3"
    _assert_compatible(results[0], "grpc")


def test_websocket_and_sse_observations_have_distinct_protocols():
    websocket = normalize_message_contract_results({
        "observations": [{"stream": "/socket", "message_type": "welcome", "sequence": 1, "status": "passed"}]
    }, protocol="websocket")
    sse = normalize_message_contract_results({
        "observations": [{"stream": "/events", "event": "update", "sequence": 1, "status": "failed"}]
    }, protocol="sse")
    assert websocket[0]["status"] == "Pass"
    assert sse[0]["status"] == "Fail"
    _assert_compatible(websocket[0], "websocket")
    _assert_compatible(sse[0], "sse")


def test_timeout_tool_error_and_unsupported_version_remain_distinct():
    timed_out = normalize_grpc_results({"timed_out": True, "message": "deadline reached"})[0]
    tool_error = normalize_asyncapi_results({"tool_error": "validator crashed"})[0]
    unsupported = normalize_pact_results(
        {"version": "99", "interactions": []}, supported_versions={"1", "2"}
    )[0]

    assert (timed_out["status"], timed_out["cause"]) == ("EngineError", "timeout")
    assert (tool_error["status"], tool_error["cause"]) == ("EngineError", "tool error")
    assert (unsupported["status"], unsupported["cause"]) == ("Blocked", "unsupported version")


def test_evidence_and_errors_are_bounded_and_redaction_safe():
    secret = "top-secret-credential"
    result = normalize_message_contract_results({
        "observations": [{
            "url": "wss://host/ws?api_key=unknown-secret",
            "status": "failed",
            "message": f"Authorization: {secret}",
            "payload": {"password": "plain-password", "custom_pin": "1234", "data": secret},
            "long": "x" * 5000,
        }]
    }, protocol="websocket", secrets=[secret], sensitive_fields=["custom_pin"])[0]
    rendered = str(result)

    assert secret not in rendered
    assert "unknown-secret" not in rendered
    assert "plain-password" not in rendered
    assert "1234" not in rendered
    assert rendered.count("***REDACTED***") >= 4
    assert result["evidence"]["observation"]["long"].endswith("...<truncated>")


def test_invalid_payload_and_message_protocol_fail_clearly():
    try:
        normalize_pact_results([])  # type: ignore[arg-type]
    except TypeError as exc:
        assert "mapping" in str(exc)
    else:
        raise AssertionError("non-mapping input was accepted")

    try:
        normalize_message_contract_results({}, protocol="mqtt")
    except ValueError as exc:
        assert "websocket" in str(exc)
    else:
        raise AssertionError("unsupported message protocol was accepted")


def test_missing_native_outcome_is_a_tool_error_not_a_product_failure():
    async_result = normalize_asyncapi_results({"validations": [{"channel": "orders"}]})[0]
    message_result = normalize_message_contract_results(
        {"observations": [{"stream": "/events"}]}, protocol="sse"
    )[0]
    assert (async_result["status"], async_result["cause"]) == ("EngineError", "tool error")
    assert (message_result["status"], message_result["cause"]) == ("EngineError", "tool error")


def test_empty_valid_tool_output_is_deterministically_empty():
    assert normalize_pact_results({"interactions": []}) == []
    assert normalize_asyncapi_results({"validations": []}) == []
    assert normalize_grpc_results({"checks": []}) == []
    assert normalize_message_contract_results({"observations": []}, protocol="sse") == []


# -- JUnit-style reports: a passing case has no verdict field ----------------


def test_a_junit_style_case_without_a_failure_is_a_pass_not_a_tool_error():
    from vqa.integrations.protocols import normalize_pact_results

    results = normalize_pact_results({"testsuites": [{"name": "provider", "testcases": [
        {"name": "returns a pet"},
        {"name": "returns 404", "failure": {"message": "status mismatch"}},
        {"name": "legacy", "skipped": True},
    ]}]})

    by_status = sorted(result["status"] for result in results)
    assert by_status == ["Fail", "Not Executed", "Pass"]


def test_a_native_pact_interaction_with_no_verdict_is_still_a_tool_error():
    from vqa.integrations.protocols import normalize_pact_results

    [result] = normalize_pact_results({"interactions": [{"description": "no outcome recorded"}]})

    assert result["status"] == "EngineError"
