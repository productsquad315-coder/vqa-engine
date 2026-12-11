from vqa.config.models import CaseDef
from vqa.plan.declared_cases import _management_metadata


def test_case_management_metadata_is_accepted_and_preserved():
    case = CaseDef.model_validate({
        "name": "create widget preserves audit metadata", "operation": "createWidget",
        "expect": {"status": 201}, "severity": "high", "priority": "P1",
        "preconditions": ["valid API credential"], "expected_state": "widget is persisted",
        "failure_assertions": ["must not return 5xx"], "evidence": ["request_response"],
    })
    assert _management_metadata(case) == {
        "severity": "high", "priority": "P1", "preconditions": ["valid API credential"],
        "expected_state": "widget is persisted", "failure_assertions": ["must not return 5xx"],
        "evidence_requirements": ["request_response"],
    }
