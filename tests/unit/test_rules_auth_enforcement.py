"""G13 -- auth enforcement: does a declared security requirement actually
get checked. Inspired by Schemathesis's `ignored_auth` check; see
docs/SCHEMATHESIS_INTEGRATION.md."""

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract.model import Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response
from vqa.rules import auth_enforcement


def _op(auth_headers):
    return Operation(
        operation_id="getSecret",
        method="GET",
        path="/secret",
        responses={"200": ResponseSpec("200")},
        auth_headers=auth_headers,
    )


def _baseline(op, resources=None):
    return build_baseline(op, QAData(), resources or ResourcesConfig())


def test_no_auth_headers_produces_nothing():
    op = _op(())
    assert auth_enforcement.generate(op, _baseline(op)).tests == []


def test_two_variants_generated_for_an_operation_with_auth():
    op = _op(("X-API-Key",))
    result = auth_enforcement.generate(op, _baseline(op))
    assert [t.test_id for t in result.tests] == [
        "getSecret.auth.no_auth",
        "getSecret.auth.invalid_auth",
    ]
    assert all(t.rule == "G13" for t in result.tests)


def test_no_auth_variant_removes_the_header_rather_than_sending_a_value():
    op = _op(("X-API-Key",))
    test = auth_enforcement.generate(op, _baseline(op)).tests[0]
    assert test.metadata["remove_headers"] == ["X-API-Key"]
    assert "X-API-Key" not in test.request.get("headers", {})


def test_invalid_auth_variant_sets_a_garbage_value_not_the_real_one():
    op = _op(("X-API-Key",))
    test = auth_enforcement.generate(op, _baseline(op)).tests[1]
    assert test.request["headers"]["X-API-Key"] == "invalid-credential-for-testing"


def test_multiple_auth_headers_are_all_removed_or_all_corrupted_together():
    op = _op(("X-API-Key", "Authorization"))
    no_auth, invalid_auth = auth_enforcement.generate(op, _baseline(op)).tests
    assert set(no_auth.metadata["remove_headers"]) == {"X-API-Key", "Authorization"}
    assert invalid_auth.request["headers"]["X-API-Key"] == "invalid-credential-for-testing"
    assert invalid_auth.request["headers"]["Authorization"] == "invalid-credential-for-testing"


def test_expectation_is_401_or_403_not_one_exact_code():
    op = _op(("X-API-Key",))
    for test in auth_enforcement.generate(op, _baseline(op)).tests:
        assert test.metadata["expect"] == {"status_range": [401, 403]}
        assert test.expected_status is None
        assert test.metadata["expectation_trusted"] is False


def test_declared_auth_status_makes_the_expectation_trusted():
    op = Operation(
        operation_id="getSecret", method="GET", path="/secret",
        responses={"200": ResponseSpec("200"), "401": ResponseSpec("401")},
        auth_headers=("X-API-Key",),
    )
    tests = auth_enforcement.generate(op, _baseline(op)).tests
    assert all(test.metadata["expect"] == {"status": 401} for test in tests)
    assert all(test.metadata["expectation_trusted"] is True for test in tests)


def test_blocked_baseline_yields_nothing_not_blocked_tests():
    # Unlike G12, an operation whose baseline can't resolve (needs a bound
    # fixture) has no meaningful "remove auth and expect 401/403" test to
    # offer -- the request itself never resolves either way.
    op = Operation(
        operation_id="getSecret",
        method="GET",
        path="/secret/{id}",
        parameters=(),
        responses={"200": ResponseSpec("200")},
        auth_headers=("X-API-Key",),
    )
    from vqa.contract.model import Parameter

    op = Operation(**{**op.__dict__, "parameters": (Parameter(name="id", location="path", required=True),)})
    baseline = _baseline(op, ResourcesConfig())
    assert baseline.blocked
    assert auth_enforcement.generate(op, baseline).tests == []


# -- end to end through the runner, with a stub server ------------------------


class _StubTransport:
    def __init__(self, status, body=None):
        self.status = status
        self.body = body
        self.sent = []

    def send(self, method, path, *, headers=None, query=None, json_body=None, timeout_ms=30_000):
        self.sent.append({"method": method, "headers": headers or {}})
        return Response(status=self.status, headers={}, body=self.body, elapsed_ms=1.0)


def _loaded_op_with_auth(tmp_path):
    """A real, loaded ContractModel (openapi-core attached, needed for G4)
    whose one operation declares apiKey-in-header security."""
    import json

    from vqa.contract import load_contract

    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "security": [{"ApiKeyAuth": []}],
        "components": {"securitySchemes": {"ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}},
        "paths": {
            "/secret": {
                "get": {
                    "operationId": "getSecret",
                    "responses": {
                        "200": {"description": "ok"},
                        "401": {"description": "no credentials"},
                        "403": {"description": "invalid credentials"},
                    },
                }
            }
        },
    }
    p = tmp_path / "openapi.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    contract = load_contract(p)
    return contract, contract.get("getSecret")


def _run(tmp_path, status, variant_index=0, env_headers=None):
    contract, op = _loaded_op_with_auth(tmp_path)
    test_def = auth_enforcement.generate(op, _baseline(op)).tests[variant_index].to_json_dict()
    transport = _StubTransport(status)
    result = run_test(
        test_def, contract, ResourcesConfig(), QAData(), transport, "run1", [],
        extra_headers=env_headers or {"X-API-Key": "the-real-key"},
    )
    return result, transport


def test_a_server_that_rejects_without_auth_passes(tmp_path):
    result, transport = _run(tmp_path, 401, variant_index=0)
    assert result.status == "Pass", result.error
    assert "X-API-Key" not in transport.sent[0]["headers"]


def test_a_server_that_accepts_requests_with_no_auth_fails(tmp_path):
    result, _ = _run(tmp_path, 200, variant_index=0)
    assert result.status == "Fail"
    assert "between 401 and 403" in result.error


def test_a_server_that_crashes_instead_of_rejecting_is_a_fail(tmp_path):
    result, _ = _run(tmp_path, 500, variant_index=0)
    assert result.status == "Fail"


def test_a_server_that_rejects_invalid_credentials_passes(tmp_path):
    result, transport = _run(tmp_path, 403, variant_index=1)
    assert result.status == "Pass", result.error
    assert transport.sent[0]["headers"]["X-API-Key"] == "invalid-credential-for-testing"


def test_a_server_that_accepts_invalid_credentials_fails(tmp_path):
    result, _ = _run(tmp_path, 200, variant_index=1)
    assert result.status == "Fail"
