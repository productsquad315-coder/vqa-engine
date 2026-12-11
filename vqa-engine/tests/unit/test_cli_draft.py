"""`qa draft` / `qa draft-promote` through the real CLI parser, with only the
network boundary mocked (vqa.draft.client.estimate_cost / .draft). Everything
else -- file collection, prompt building, case validation, writing the plan
and the YAML -- runs for real, so this is the actual wiring, not a stub."""

import json

import pytest

import vqa.draft.client as draft_client
from vqa.cli import main
from vqa.draft.schema import DraftCaseOut, DraftResponse, ScenarioOut


def _stub_estimate_cost(monkeypatch, input_tokens=100):
    monkeypatch.setattr(
        draft_client,
        "estimate_cost",
        lambda model, system, content: draft_client.CostEstimate(model=model, input_tokens=input_tokens, estimated_input_cost_usd=0.001),
    )


def _stub_draft(monkeypatch, response: DraftResponse):
    monkeypatch.setattr(draft_client, "draft", lambda model, system, content, max_tokens=16000: response)


def _good_response(blocking=None):
    return DraftResponse(
        tier="1_full",
        tier_reason="clear ticket",
        acceptance_criteria=["the form submits on valid input"],
        assumptions=["assuming English locale"],
        blocking_questions=blocking or [],
        scenarios=[ScenarioOut(index=1, name="submit", description="submits the form", source="ticket", expressible=True)],
        cases=[
            DraftCaseOut(
                scenario_index=1, name="submit works", page="/",
                steps_yaml='- fill: { selector: "#q", value: "hi" }\n- click: "#send"\n',
                source="ticket, paragraph 1",
            )
        ] if not blocking else [],
    )


def test_qa_draft_writes_plan_and_cases_with_yes(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())

    exit_code = main([
        "draft", "add a search box", "--project-dir", str(tmp_path), "--yes",
    ])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "plan written to" in out
    assert "cases written to" in out
    assert "qa draft promote" in out

    drafts = list((tmp_path / "drafts").iterdir())
    assert len(drafts) == 1
    assert (drafts[0] / "PLAN.md").is_file()
    assert (drafts[0] / "ui_cases" / "drafted.yaml").is_file()


def test_qa_draft_stops_on_blocking_questions_without_writing_cases(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response(blocking=["can guests use this feature?"]))

    exit_code = main(["draft", "add a thing", "--project-dir", str(tmp_path), "--yes"])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "BLOCKING" in out
    assert "can guests use this feature?" in out

    drafts = list((tmp_path / "drafts").iterdir())
    assert (drafts[0] / "PLAN.md").is_file()
    assert not (drafts[0] / "ui_cases").exists()


def test_qa_draft_reads_a_ticket_file_and_context_files(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())

    ticket = tmp_path / "ticket.md"
    ticket.write_text("As a user I want a search box", encoding="utf-8")
    prd = tmp_path / "PRD.md"
    prd.write_text("The search box filters results live", encoding="utf-8")

    exit_code = main([
        "draft", str(ticket), "--context", str(prd), "--project-dir", str(tmp_path), "--yes",
    ])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert str(ticket) in out
    assert str(prd) in out


def test_qa_draft_declines_without_yes_when_input_says_no(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    exit_code = main(["draft", "add a thing", "--project-dir", str(tmp_path)])
    assert exit_code == 0
    assert "Not sent." in capsys.readouterr().out
    assert not (tmp_path / "drafts").exists()


def test_qa_draft_promote_copies_into_ui_cases(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    main(["draft", "add a search box", "--project-dir", str(tmp_path), "--yes"])
    capsys.readouterr()

    drafts = list((tmp_path / "drafts").iterdir())
    draft_dir = drafts[0]

    exit_code = main(["draft-promote", str(draft_dir), "--project-dir", str(tmp_path)])
    assert exit_code == 0
    promoted = list((tmp_path / "ui_cases").iterdir())
    assert len(promoted) == 1
    assert "submit works" in promoted[0].read_text(encoding="utf-8")


def test_qa_draft_promote_without_force_refuses_a_second_time(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    main(["draft", "add a search box", "--project-dir", str(tmp_path), "--yes"])
    capsys.readouterr()
    draft_dir = list((tmp_path / "drafts").iterdir())[0]

    assert main(["draft-promote", str(draft_dir), "--project-dir", str(tmp_path)]) == 0
    assert main(["draft-promote", str(draft_dir), "--project-dir", str(tmp_path)]) == 1
    assert "already exists" in capsys.readouterr().out


def test_building_the_cli_parser_never_imports_the_draft_extras():
    """qa lint/plan/run/describe must stay free of anthropic/pypdf/python-docx
    even though qa draft needs them -- this is what makes `pip install
    vqa-engine` (no extras) a complete, working deterministic engine."""
    import subprocess
    import sys

    probe = (
        "import vqa.cli; vqa.cli.build_parser(); "
        "import sys; "
        "leaked = [m for m in ('anthropic', 'pypdf', 'docx') if m in sys.modules]; "
        "print(','.join(leaked))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"draft extras leaked into module load: {result.stdout.strip()}"
