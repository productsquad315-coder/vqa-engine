"""results/model.py's write path: one non-JSON-safe value anywhere in one
test's result must never take down results.json for the WHOLE run. This is
the defense-in-depth layer -- execution/transport.py already decodes a
non-JSON response body to text at the source, but this is the backstop for
anything else that might slip a non-serializable value in."""

from __future__ import annotations

import json

from vqa.results.model import TestResult as ResultRecord, write_results_json


def _result(**overrides) -> ResultRecord:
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
    return ResultRecord(**base)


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


def test_merge_worker_results_keeps_results_the_plan_does_not_list(tmp_path):
    import json

    from vqa.results.model import merge_worker_results_json

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tests": [{"test_id": "a"}, {"test_id": "b"}]}), encoding="utf-8")
    results = tmp_path / "results.json"
    (tmp_path / "results.worker-gw0.json").write_text(
        json.dumps({"results": [{"test_id": "b"}, {"test_id": "unplanned"}]}), encoding="utf-8")
    (tmp_path / "results.worker-gw1.json").write_text(json.dumps({"results": [{"test_id": "a"}]}), encoding="utf-8")

    merge_worker_results_json(results, plan)

    assert [r["test_id"] for r in json.loads(results.read_text(encoding="utf-8"))["results"]] == ["a", "b", "unplanned"]


def test_a_killed_workers_finished_results_survive_via_its_journal(tmp_path):
    import json

    from vqa.results.model import merge_worker_results_json

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tests": [{"test_id": t} for t in "abcd"]}), encoding="utf-8")
    results = tmp_path / "results.json"
    # gw0 finished cleanly; gw1 was killed after two tests (and mid-way through writing a third line).
    (tmp_path / "results.worker-gw0.json").write_text(json.dumps({"results": [{"test_id": "a"}]}), encoding="utf-8")
    (tmp_path / "results.worker-gw0.journal.jsonl").write_text(json.dumps({"test_id": "a"}) + "\n", encoding="utf-8")
    (tmp_path / "results.worker-gw1.journal.jsonl").write_text(
        json.dumps({"test_id": "c", "status": "Pass"}) + "\n" + json.dumps({"test_id": "b"}) + "\n" + '{"test_id": "d", "sta',
        encoding="utf-8",
    )

    merge_worker_results_json(results, plan)

    assert [r["test_id"] for r in json.loads(results.read_text(encoding="utf-8"))["results"]] == ["a", "b", "c"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.json", "results.json"]


def test_a_stale_journal_never_overrides_a_complete_results_file(tmp_path):
    import json

    from vqa.results.model import merge_worker_results_json

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"tests": [{"test_id": "a"}]}), encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"results": [{"test_id": "a", "status": "Pass"}]}), encoding="utf-8")
    (tmp_path / "results.journal.jsonl").write_text(json.dumps({"test_id": "a", "status": "Fail"}) + "\n", encoding="utf-8")

    merge_worker_results_json(results, plan)

    assert json.loads(results.read_text(encoding="utf-8"))["results"][0]["status"] == "Pass"
    assert not (tmp_path / "results.journal.jsonl").exists()
