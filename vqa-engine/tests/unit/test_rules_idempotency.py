"""G8 -- idempotency/repeat-action rule generation (plan time only -- the
actual "send it twice and compare" happens in execution/runner.py's
_run_idempotency_case)."""

from pathlib import Path

from vqa.baseline import QAData, build_baseline
from vqa.config import ResourcesConfig
from vqa.contract import load_contract
from vqa.rules import idempotency

FIXTURE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _baseline(op_id, qa_data=None, resources=None):
    contract = load_contract(FIXTURE_SPEC)
    op = contract.get(op_id)
    return op, build_baseline(op, qa_data or QAData(), resources or ResourcesConfig())


def test_get_operations_are_never_targeted():
    op, baseline = _baseline("healthCheck")
    result = idempotency.generate(op, baseline, ResourcesConfig(), top_level_conflict_status=409)
    assert result.tests == []
    assert result.skips == []  # not even a skip -- GET is simply not a candidate


def test_no_conflict_status_configured_anywhere_skips_with_a_reason():
    op, baseline = _baseline("createWidget")
    result = idempotency.generate(op, baseline, ResourcesConfig(), top_level_conflict_status=None)
    assert result.tests == []
    assert len(result.skips) == 1
    assert result.skips[0].rule == "G8"
    assert "never guessed" in result.skips[0].reason


def test_top_level_default_is_used_when_no_per_resource_override_exists():
    op, baseline = _baseline("createWidget")
    result = idempotency.generate(op, baseline, ResourcesConfig(), top_level_conflict_status=409)
    assert len(result.tests) == 1
    assert result.tests[0].expected_status == 409
    assert result.tests[0].test_id == "createWidget.repeat_call"
    assert result.tests[0].metadata["first_call_expected_status"] == 201


def test_per_resource_override_wins_over_the_top_level_default():
    resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    "idempotency_conflict_status": 409,
                }
            }
        }
    )
    op, baseline = _baseline("createWidget", resources=resources)
    result = idempotency.generate(op, baseline, resources, top_level_conflict_status=422)
    assert result.tests[0].expected_status == 409  # per-resource, not the top-level 422


def test_override_only_applies_to_the_resources_own_created_by_operation():
    # patchWidget doesn't create the "widget" resource -- the per-resource
    # override must NOT leak onto it; only the top-level default applies.
    resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    "idempotency_conflict_status": 409,
                }
            },
            "fixtures": {"widget": ["createWidget"]},
            "bind": {"path.widget_id": "widget"},
        }
    )
    op, baseline = _baseline("patchWidget", resources=resources)
    result = idempotency.generate(op, baseline, resources, top_level_conflict_status=422)
    assert result.tests[0].expected_status == 422


def test_multiple_2xx_is_skipped_same_as_g1():
    from vqa.baseline import Baseline
    from vqa.contract.model import Operation, ResponseSpec

    op = Operation(
        operation_id="weird",
        method="POST",
        path="/weird",
        responses={"200": ResponseSpec("200"), "201": ResponseSpec("201")},
    )
    baseline = Baseline(operation_id="weird")
    result = idempotency.generate(op, baseline, ResourcesConfig(), top_level_conflict_status=409)
    assert result.tests == []
    assert len(result.skips) == 1
    assert "no single declared 2xx" in result.skips[0].reason


def test_blocked_baseline_still_produces_a_blocked_test_not_a_silent_skip():
    op, baseline = _baseline("getWidget")  # DELETE isn't this one, but patchWidget/deleteWidget need a fixture too
    # getWidget is GET so it wouldn't be targeted at all -- use patchWidget instead, unbound.
    op, baseline = _baseline("patchWidget")
    assert baseline.blocked
    result = idempotency.generate(op, baseline, ResourcesConfig(), top_level_conflict_status=409)
    assert len(result.tests) == 1
    assert result.tests[0].blocked is True
