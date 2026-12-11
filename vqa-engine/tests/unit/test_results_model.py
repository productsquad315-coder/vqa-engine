"""results/model.py's write path: one non-JSON-safe value anywhere in one
test's result must never take down results.json for the WHOLE run. This is
the defense-in-depth layer -- execution/transport.py already decodes a
non-JSON response body to text at the source, but this is the backstop for
anything else that might slip a non-serializable value in."""

from __future__ import annotations

import json

from vqa.results.model import TestResult, write_results_json


def _result(**overrides) -> TestResult:
    base = dict(
        test_id="x.happy",
        operation_id="x",
        rule="happy",
        status="Pass",
        expected_status=200,
        actual_status=200,
        elapsed_ms=1.0,
        request={},
        response=None,
        error=None,
        metadata={},
    )
    base.update(overrides)
    return TestResult(**base)


def test_write_results_json_survives_a_stray_bytes_value(tmp_path):
    bad = _result(response={"status": 400, "body": b"No Order provided. Try again?"}, status="Fail")
    good = _result(test_id="y.happy")
    path = tmp_path / "results.json"

    write_results_json([bad, good], path)

    data = json.loads(path.read_text(encoding="utf-8"))["results"]
    assert len(data) == 2  # neither result was lost
    by_id = {r["test_id"]: r for r in data}
    assert by_id["x.happy"]["response"]["body"] == "No Order provided. Try again?"
    assert by_id["y.happy"]["status"] == "Pass"


def test_write_results_json_marks_an_unexpected_type_rather_than_crashing(tmp_path):
    class _Weird:
        def __repr__(self):
            return "Weird()"

    bad = _result(metadata={"thing": _Weird()})
    path = tmp_path / "results.json"

    write_results_json([bad], path)

    data = json.loads(path.read_text(encoding="utf-8"))["results"]
    assert "not JSON-serializable" in data[0]["metadata"]["thing"]
    assert "Weird()" in data[0]["metadata"]["thing"]


def test_write_results_json_normal_case_is_unaffected(tmp_path):
    path = tmp_path / "results.json"
    write_results_json([_result()], path)
    data = json.loads(path.read_text(encoding="utf-8"))["results"]
    assert data[0]["status"] == "Pass"
