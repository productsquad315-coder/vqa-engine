"""G9 -- partial-failure/transactional integrity rule generation (plan time
only -- the actual multi-call sequence happens in execution/runner.py's
_run_partial_failure_case)."""

from vqa.config import ResourcesConfig
from vqa.rules import partial_failure


def _resources() -> ResourcesConfig:
    return ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            },
            "fixtures": {
                "active_widget": [
                    "createWidget",
                    {"operation": "patchWidget", "path": {"widget_id": "<fixture:widget>"}, "body": {"action": "activate"}},
                ]
            },
            "transactional_integrity": {
                "active_widget": {
                    "after_step": 0,
                    "override": {"body": {"action": "not_a_real_action"}},
                }
            },
        }
    )


def test_no_transactional_integrity_configured_generates_nothing():
    resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            },
            "fixtures": {"active_widget": ["createWidget"]},
        }
    )
    result = partial_failure.generate(resources)
    assert result.tests == []
    assert result.skips == []


def test_configured_fixture_generates_one_test_targeting_the_failing_step():
    resources = _resources()
    result = partial_failure.generate(resources)
    assert len(result.tests) == 1
    test = result.tests[0]
    assert test.test_id == "active_widget.partial_failure_after_step_0"
    assert test.rule == "G9"
    assert test.operation_id == "patchWidget"  # the step AFTER after_step -- the one being injected
    assert test.metadata == {"kind": "partial_failure", "fixture_name": "active_widget"}
