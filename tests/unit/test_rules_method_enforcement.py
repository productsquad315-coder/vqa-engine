from vqa.config import MethodEnforcementDef
from vqa.config.models import QAConfig
from vqa.rules.method_enforcement import generate


def test_generates_one_stateless_check_for_each_declared_method_probe():
    result = generate([MethodEnforcementDef(operation="getWidget", method="POST")])

    [test] = result.tests
    assert test.test_id == "getWidget.method_enforcement.post"
    assert test.rule == "G20"
    assert test.expected_status == 405
    assert test.metadata["kind"] == "method_enforcement"


def test_method_enforcement_only_accepts_real_http_status_codes():
    import pytest

    with pytest.raises(ValueError, match="valid HTTP status"):
        MethodEnforcementDef(operation="getWidget", method="POST", expected_status=700)

    assert QAConfig.model_validate({
        "environments": {"local": {"url": "http://localhost"}},
        "method_enforcement": [{"operation": "getWidget", "method": "POST"}],
    }).method_enforcement[0].expected_status == 405


def test_a_probe_configured_twice_gets_distinct_stable_ids():
    twice = [MethodEnforcementDef(operation="getWidget", method="POST")] * 2

    ids = [test.test_id for test in generate(twice).tests]

    assert ids == ["getWidget.method_enforcement.post", "getWidget.method_enforcement.post.2"]
