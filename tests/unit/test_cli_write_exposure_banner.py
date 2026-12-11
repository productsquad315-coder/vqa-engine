"""`qa run`'s final summary must make an absent/partial write-coverage gap
LOUD, not just inferable from plan.json or `preview-run`'s own output.

Earlier live test context: a run against the petstore3 API never exercised a
single write (0 of 102 write operations ran -- correctly blocked by the
mutation-safety gate, since no resources.yaml ownership/cleanup policy was
configured), but the final `qa run` summary said nothing about it. These
tests pin the one-line banner that now surfaces that gap."""

import json

import pytest
import yaml

from vqa.cli import _write_exposure_banner, main

SAMPLE_SPEC = __import__("pathlib").Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def _write_plan(path, tests):
    path.write_text(json.dumps({"tests": tests}), encoding="utf-8")


def _write_test(operation_id, *, blocked, is_write=True, test_id=None):
    metadata = {"mutation_policy": "operation has no reviewed ownership and cleanup policy"} if is_write else {}
    return {
        "test_id": test_id or f"{operation_id}-happy",
        "operation_id": operation_id,
        "rule": "G1",
        "request": {},
        "expected_status": 201,
        "blocked": blocked,
        "blocked_reason": "blocked" if blocked else None,
        "metadata": metadata,
    }


def test_no_writes_in_plan_prints_no_banner(tmp_path):
    plan_path = tmp_path / "plan.json"
    _write_plan(plan_path, [_write_test("getThing", blocked=False, is_write=False)])
    assert _write_exposure_banner(plan_path) is None


def test_all_writes_blocked_shows_zero_percent_banner_with_count(tmp_path):
    plan_path = tmp_path / "plan.json"
    _write_plan(plan_path, [
        _write_test("createThing", blocked=True),
        _write_test("deleteThing", blocked=True),
        _write_test("getThing", blocked=False, is_write=False),
    ])
    banner = _write_exposure_banner(plan_path)
    assert banner is not None
    assert "0% of write operations exercised" in banner
    assert "2 operation(s)" in banner
    assert "--approve-writes" in banner
    assert "qa preview-run" in banner


def test_some_writes_exercised_shows_partial_banner_not_a_false_zero(tmp_path):
    plan_path = tmp_path / "plan.json"
    _write_plan(plan_path, [
        _write_test("createThing", blocked=False),
        _write_test("deleteThing", blocked=True),
    ])
    banner = _write_exposure_banner(plan_path)
    assert banner is not None
    assert "0%" not in banner
    assert "1 of 2 write operations exercised" in banner


def test_all_writes_exercised_shows_no_banner(tmp_path):
    plan_path = tmp_path / "plan.json"
    _write_plan(plan_path, [
        _write_test("createThing", blocked=False),
        _write_test("deleteThing", blocked=False),
    ])
    assert _write_exposure_banner(plan_path) is None


def test_missing_or_unreadable_plan_is_never_fatal(tmp_path):
    assert _write_exposure_banner(tmp_path / "nope.json") is None


@pytest.fixture()
def project(tmp_path):
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump({
            "spec": str(SAMPLE_SPEC),
            "environments": {"local": {"url": "http://127.0.0.1:8000"}},
            "validation_error_status": 422,
        }),
        encoding="utf-8",
    )
    return tmp_path


def _fake_run_result(run_dir, counts, *, plan_tests, exit_code=0):
    from vqa.orchestrate import RunFolderResult

    plan_path = run_dir / "plan.json"
    _write_plan(plan_path, plan_tests)
    return RunFolderResult(
        run_dir=run_dir, plan_path=plan_path, results_path=run_dir / "results.json",
        report_path=run_dir / "r.xlsx", manifest_path=run_dir / "m.json",
        pytest_exit_code=exit_code, counts=counts,
    )


def test_qa_run_prints_the_banner_when_writes_were_never_exercised(project, monkeypatch, capsys):
    import vqa.orchestrate as orch

    monkeypatch.setattr(
        orch, "qa_run_full",
        lambda *a, **k: _fake_run_result(
            project, {"Pass": 1},
            plan_tests=[
                _write_test("createThing", blocked=True),
                _write_test("getThing", blocked=False, is_write=False),
            ],
        ),
    )
    assert main(["run", str(project)]) == 0
    out = capsys.readouterr().out
    assert "0% of write operations exercised -- 1 operation(s)" in out


def test_qa_run_prints_no_banner_for_a_read_only_api(project, monkeypatch, capsys):
    import vqa.orchestrate as orch

    monkeypatch.setattr(
        orch, "qa_run_full",
        lambda *a, **k: _fake_run_result(
            project, {"Pass": 1},
            plan_tests=[_write_test("getThing", blocked=False, is_write=False)],
        ),
    )
    assert main(["run", str(project)]) == 0
    out = capsys.readouterr().out
    assert "write operations exercised" not in out


def test_qa_run_does_not_show_a_false_zero_percent_when_writes_ran(project, monkeypatch, capsys):
    import vqa.orchestrate as orch

    monkeypatch.setattr(
        orch, "qa_run_full",
        lambda *a, **k: _fake_run_result(
            project, {"Pass": 2},
            plan_tests=[
                _write_test("createThing", blocked=False),
                _write_test("deleteThing", blocked=False),
            ],
        ),
    )
    assert main(["run", str(project)]) == 0
    out = capsys.readouterr().out
    assert "0% of write operations exercised" not in out
    assert "write operations exercised" not in out  # fully exercised -- no gap to report
