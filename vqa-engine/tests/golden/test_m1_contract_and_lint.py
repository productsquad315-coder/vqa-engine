"""Golden-style M1 checks against the generic sample fixture spec/project.

NOTE: the real ScendQR openapi.json has not been supplied yet (per the build
document, the QA engineer provides it before M1's pilot work). Per the
instruction to build the reusable engine first, these golden tests exercise
the *generic* engine mechanics against a small hand-written sample API
(`tests/fixtures/sample_api/openapi.json`) instead of ScendQR. Once the real
spec is dropped in, an equivalent golden test should be added under
`fixtures/scendqr/` asserting the 11 ScendQR operationIds, mirroring this one.
"""

from pathlib import Path

from vqa.cli import main
from vqa.contract import load_contract

SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"

EXPECTED_OPERATION_IDS = {
    "healthCheck",
    "createWidget",
    "getWidget",
    "patchWidget",
    "deleteWidget",
    "getWidgetAudit",
}


def test_sample_spec_has_exactly_the_expected_operations():
    contract = load_contract(SAMPLE_SPEC)
    ids = {op.operation_id for op in contract.operations}
    assert ids == EXPECTED_OPERATION_IDS
    assert len(contract.operations) == len(EXPECTED_OPERATION_IDS)


def test_qa_lint_reports_zero_errors_against_sample_project(monkeypatch, capsys):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    exit_code = main(["lint", str(SAMPLE_PROJECT)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out.strip() == "OK: 6 operations, 2 cases declared"
