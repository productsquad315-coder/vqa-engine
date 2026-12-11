"""Golden M3 check: `qa plan` against the generic sample project produces a
checked-in, byte-identical plan.json (tests/golden/expected/sample_project_plan.json).

This mirrors the build doc's M3 golden-test instruction, using the sample
project (see tests/golden/test_m1_contract_and_lint.py for why: the real
ScendQR spec has not been supplied yet).
"""

import json
from pathlib import Path

import pytest

from vqa.config import load_qa_project
from vqa.plan import build_plan, write_plan_json

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
EXPECTED_PLAN = Path(__file__).parent / "expected" / "sample_project_plan.json"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def test_plan_matches_checked_in_golden_file(tmp_path):
    project = load_qa_project(SAMPLE_PROJECT)
    plan = build_plan(project, "local")

    out_path = tmp_path / "plan.json"
    write_plan_json(plan, out_path)

    actual = out_path.read_text(encoding="utf-8")
    expected = EXPECTED_PLAN.read_text(encoding="utf-8")
    assert actual == expected


def test_golden_plan_has_the_expected_shape():
    data = json.loads(EXPECTED_PLAN.read_text(encoding="utf-8"))
    assert len(data["tests"]) == 58
    counts = {}
    for t in data["tests"]:
        counts[t["rule"]] = counts.get(t["rule"], 0) + 1
    # 6 declared-case rows: the expandable "missing API key" auth case across
    # the 5 non-health operations, plus the "activate an already active
    # widget" workflow case (see tests/fixtures/sample_project/cases/auth.yaml).
    # G6 (V2 M8): 25 invalid-value cases across createWidget/patchWidget's
    # constrained fields (wrong_type/invalid_enum/null/empty variants).
    assert counts == {"G1": 6, "G2": 8, "G3": 9, "G6": 25, "G12": 4, "declared_case": 6}
    assert all(not t["blocked"] for t in data["tests"])
