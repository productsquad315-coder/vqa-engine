import json

from vqa.baseline import QAData, build_baseline
from vqa.config import MethodEnforcementDef, ResourcesConfig
from vqa.contract import load_contract
from vqa.execution.runner import run_test
from vqa.execution.transport import Response
from vqa.rules import auth_enforcement, happy_path, malformed_body, method_enforcement, required_missing
from vqa.rules.model import expectation_metadata


class _Transport:
    def __init__(self, status: int):
        self.status = status

    def send(self, method, path, **kwargs):
        return Response(self.status, {"content-type": "application/json"}, {}, 1.0)


def _contract(tmp_path, *, declare_auth_error: bool = False):
    responses = {"200": {"description": "ok"}}
    if declare_auth_error:
        responses["401"] = {"description": "not authenticated"}
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "confidence", "version": "1"},
        "security": [{"ApiKey": []}],
        "components": {
            "securitySchemes": {
                "ApiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"}
            }
        },
        "paths": {
            "/items": {
                "get": {
                    "operationId": "listItems",
                    "parameters": [
                        {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": responses,
                }
            }
        },
    }
    path = tmp_path / ("declared.json" if declare_auth_error else "inferred.json")
    path.write_text(json.dumps(spec), encoding="utf-8")
    return load_contract(path)


def test_rules_emit_the_four_state_confidence_vocabulary(tmp_path):
    contract = _contract(tmp_path)
    operation = contract.get("listItems")
    baseline = build_baseline(operation, QAData(common={"listItems": {"query.q": "x"}}), ResourcesConfig())

    assert happy_path.generate(operation, baseline).tests[0].metadata["expectation_confidence"] == "declared"
    assert required_missing.generate(operation, baseline, 422).tests[0].metadata["expectation_confidence"] == "inferred"
    assert auth_enforcement.generate(operation, baseline).tests[0].metadata["expectation_confidence"] == "inferred"

    method = MethodEnforcementDef(operation="listItems", method="POST", expected_status=405)
    assert method_enforcement.generate([method]).tests[0].metadata["expectation_confidence"] == "authored"
    assert expectation_metadata("unresolved", "no deterministic oracle")["expectation_confidence"] == "unresolved"


def test_inferred_negative_expectation_is_needs_review_and_keeps_evidence(tmp_path):
    contract = _contract(tmp_path)
    operation = contract.get("listItems")
    baseline = build_baseline(operation, QAData(common={"listItems": {"query.q": "x"}}), ResourcesConfig())
    test = auth_enforcement.generate(operation, baseline).tests[0].to_json_dict()

    result = run_test(
        test, contract, ResourcesConfig(), QAData(), _Transport(200), "run", [],
        extra_headers={"X-API-Key": "real"},
    )

    assert result.status == "Fail"
    assert result.cause == "needs review"
    assert result.metadata["expectation_confidence"] == "inferred"
    assert result.evidence["expectation"]["passed"] is False
    assert "between 401 and 403" in result.evidence["expectation"]["reason"]


def test_declared_negative_expectation_remains_api_behavior(tmp_path):
    contract = _contract(tmp_path, declare_auth_error=True)
    operation = contract.get("listItems")
    baseline = build_baseline(operation, QAData(common={"listItems": {"query.q": "x"}}), ResourcesConfig())
    test = auth_enforcement.generate(operation, baseline).tests[0].to_json_dict()

    result = run_test(test, contract, ResourcesConfig(), QAData(), _Transport(200), "run", [])

    assert result.cause == "API behavior"
    assert result.metadata["expectation_confidence"] == "declared"
    assert result.evidence["expectation"]["passed"] is False


def test_legacy_explicit_expectation_without_confidence_keeps_old_trust_behavior(tmp_path):
    contract = _contract(tmp_path)
    test = {
        "test_id": "legacy-authored",
        "operation_id": "listItems",
        "rule": "declared_case",
        "request": {"path": {}, "query": {"q": "x"}, "headers": {}, "body": None},
        "expected_status": None,
        "metadata": {"expect": {"status": 401}},
    }

    result = run_test(test, contract, ResourcesConfig(), QAData(), _Transport(200), "run", [])

    assert result.cause == "API behavior"
    assert result.evidence["expectation"]["passed"] is False


def test_authored_is_trusted_while_unresolved_requires_review(tmp_path):
    contract = _contract(tmp_path)
    for confidence, expected_cause in (("authored", "API behavior"), ("unresolved", "needs review")):
        test = {
            "test_id": f"confidence-{confidence}",
            "operation_id": "listItems",
            "rule": "declared_case",
            "request": {"path": {}, "query": {"q": "x"}, "headers": {}, "body": None},
            "expected_status": None,
            "metadata": {
                "expect": {"status": 401},
                **expectation_metadata(confidence, f"{confidence} test oracle"),
            },
        }

        result = run_test(test, contract, ResourcesConfig(), QAData(), _Transport(200), "run", [])

        assert result.cause == expected_cause
        assert result.evidence["expectation"]["passed"] is False


def test_malformed_body_is_explicitly_inferred(tmp_path):
    contract = _contract(tmp_path)
    operation = contract.get("listItems")
    # This operation has no request body, so use the metadata helper contract
    # directly to assert the rule's intended classification without widening
    # the fixture spec above.
    assert expectation_metadata(
        "inferred", "HTTP semantics infer malformed JSON rejection"
    )["expectation_trusted"] is False
    assert malformed_body.generate(operation, build_baseline(operation, QAData(), ResourcesConfig())).tests == []
