"""output.py -- PLAN.md and the drafted ui_cases/*.yaml file, plus promotion
into a project's real ui_cases/. The written YAML must round-trip through the
same loader a hand-written ui_cases/*.yaml file goes through -- otherwise a
draft that "validated" still wouldn't lint."""

import yaml

from vqa.draft.cases import RejectedCase, ValidatedCase
from vqa.draft.output import DraftRun, draft_folder_name, promote, write_cases, write_plan
from vqa.draft.schema import DraftResponse, ScenarioOut
from vqa.ui.steps import normalize_step


def _run(tmp_path, valid_cases=None, rejected_cases=None, blocking=None):
    response = DraftResponse(
        tier="2_partial",
        tier_reason="thin ticket",
        acceptance_criteria=["the form submits"],
        assumptions=["assuming INR"],
        blocking_questions=blocking or [],
        scenarios=[ScenarioOut(index=1, name="submit", description="d", source="ticket", expressible=True)],
        cases=[],
    )
    return DraftRun(
        draft_dir=tmp_path / "drafts" / "run1",
        response=response,
        valid_cases=valid_cases or [],
        rejected_cases=rejected_cases or [],
        files_read=[],
        model="claude-opus-5-5",
    )


def test_draft_folder_name_is_stable_shaped():
    from datetime import datetime

    name = draft_folder_name(datetime(2026, 1, 2, 3, 4, 5), username="alex")
    assert name == "2026-01-02_030405_alex"


def test_write_plan_creates_the_file_and_mentions_key_facts(tmp_path):
    run = _run(tmp_path, blocking=["can guests use this?"])
    path = write_plan(run)
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "2 partial" in text
    assert "the form submits" in text
    assert "assuming INR" in text
    assert "can guests use this?" in text
    assert "BLOCKING" in text


def test_write_cases_returns_none_when_nothing_valid(tmp_path):
    run = _run(tmp_path)
    write_plan(run)
    assert write_cases(run) is None


def test_write_cases_produces_yaml_that_round_trips_through_normalize_step(tmp_path):
    case = ValidatedCase(
        scenario_index=1,
        name="submit works",
        page="/clean",
        step_count=2,
        steps_yaml='- fill: { selector: "#q", value: "hi" }\n- click: "#send"\n',
        source="ticket, paragraph 1",
        assumptions=["assuming the default locale"],
    )
    run = _run(tmp_path, valid_cases=[case])
    write_plan(run)
    path = write_cases(run)
    assert path.is_file()

    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert len(loaded) == 1
    entry = loaded[0]
    assert entry["name"] == "submit works"
    assert entry["page"] == "/clean"
    for step in entry["steps"]:
        normalize_step(step)  # must not raise -- same parser a hand-written case goes through


def test_write_cases_includes_provenance_comments(tmp_path):
    case = ValidatedCase(
        scenario_index=1, name="c", page="/", step_count=1,
        steps_yaml="- click: '#x'\n", source="PRD.pdf, section 2", assumptions=["assuming X"],
    )
    run = _run(tmp_path, valid_cases=[case])
    path = write_cases(run)
    text = path.read_text(encoding="utf-8")
    assert "# Source: PRD.pdf, section 2" in text
    assert "# Assumption: assuming X" in text


def test_promote_copies_the_drafted_file_into_the_target_directory(tmp_path):
    case = ValidatedCase(
        scenario_index=1, name="c", page="/", step_count=1,
        steps_yaml="- click: '#x'\n", source="ticket",
    )
    run = _run(tmp_path, valid_cases=[case])
    write_cases(run)

    into = tmp_path / "ui_cases"
    written = promote(run.draft_dir, into)
    assert len(written) == 1
    assert written[0].is_file()
    assert "click" in written[0].read_text(encoding="utf-8")


def test_promote_refuses_to_overwrite_without_force(tmp_path):
    import pytest

    case = ValidatedCase(scenario_index=1, name="c", page="/", step_count=1, steps_yaml="- click: '#x'\n", source="t")
    run = _run(tmp_path, valid_cases=[case])
    write_cases(run)
    into = tmp_path / "ui_cases"
    promote(run.draft_dir, into)
    with pytest.raises(FileExistsError):
        promote(run.draft_dir, into)
    promote(run.draft_dir, into, force=True)  # does not raise


def test_promote_without_a_drafted_file_raises_a_clear_error(tmp_path):
    import pytest

    run = _run(tmp_path)
    write_plan(run)  # no write_cases() call -- nothing drafted
    with pytest.raises(FileNotFoundError):
        promote(run.draft_dir, tmp_path / "ui_cases")
