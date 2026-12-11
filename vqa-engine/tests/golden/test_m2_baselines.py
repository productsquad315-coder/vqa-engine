"""Golden M2 check: baselines for every operation in the generic sample spec,
using tests/fixtures/sample_project's data/common.yaml and empty
resources.yaml (no fixtures/bind configured yet -- mirrors the M2 build-doc
instruction to test the baseline builder before resources.yaml exists).

Expected BLOCKED operations at this stage: every operation with a path
parameter (getWidget, patchWidget, deleteWidget, getWidgetAudit) all key off
`widget_id`, which needs a fixture per the locked rule that path parameters
always need one, and resources.yaml here declares no fixtures/bind at all.
healthCheck and createWidget have no path parameters, so both resolve fully.
"""

from pathlib import Path

from vqa.baseline import build_baseline, load_qa_data
from vqa.config import ResourcesConfig
from vqa.contract import load_contract

PROJECT_DIR = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"

EXPECTED_BLOCKED = {"getWidget", "patchWidget", "deleteWidget", "getWidgetAudit"}
EXPECTED_RESOLVED = {"healthCheck", "createWidget"}


def test_every_operation_either_resolves_or_reports_exact_missing_source():
    contract = load_contract(SAMPLE_SPEC)
    qa_data = load_qa_data(PROJECT_DIR, "local")
    resources = ResourcesConfig()  # empty, as in the M2-stage project

    seen_blocked = set()
    seen_resolved = set()
    for op in contract.operations:
        baseline = build_baseline(op, qa_data, resources)
        if baseline.blocked:
            seen_blocked.add(op.operation_id)
            assert "needs a bound fixture" in baseline.blocked_reason
        else:
            seen_resolved.add(op.operation_id)

    assert seen_blocked == EXPECTED_BLOCKED
    assert seen_resolved == EXPECTED_RESOLVED
