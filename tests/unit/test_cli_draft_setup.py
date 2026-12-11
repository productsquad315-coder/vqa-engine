"""`qa draft-setup` through the real CLI parser, with only the network
boundary mocked (vqa.draft.client.estimate_cost / .draft) -- spec loading,
the deterministic fixture pass, auth analysis, answer validation, and all
file writes run for real. The one fixture spec used throughout
(tests/fixtures/ambiguous_fixtures_api/openapi.json) has a genuine
ambiguous-create (two POSTs collapsing to collection "/widgets"), a genuine
low-confidence create/read link ("gadget"), and a globally required oauth2
scheme this engine's own deterministic resolver cannot turn into a header --
exactly the three shapes `qa draft-setup` exists to get a second opinion on.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import vqa.draft.client as draft_client
from vqa.cli import main
from vqa.draft.resources_schema import AuthHeaderSuggestionOut, FixtureResolutionOut, ResourcesDraftResponse

SPEC = str(Path(__file__).parent.parent / "fixtures" / "ambiguous_fixtures_api" / "openapi.json")


def _stub_estimate_cost(monkeypatch, input_tokens=100):
    monkeypatch.setattr(
        draft_client, "estimate_cost",
        lambda model, system, content: draft_client.CostEstimate(model=model, input_tokens=input_tokens, estimated_input_cost_usd=0.001),
    )


def _stub_draft(monkeypatch, response: ResourcesDraftResponse):
    monkeypatch.setattr(draft_client, "draft", lambda model, system, content, max_tokens=16000, output_format=None: response)


def _good_response() -> ResourcesDraftResponse:
    return ResourcesDraftResponse(
        fixture_resolutions=[
            FixtureResolutionOut(
                identifier="amb-0", resolvable=True, create_operation="createWidget",
                read_operation="getWidget", id_field="widgetId",
                reasoning="createWidget's response declares widgetId; importWidget's response is the same schema but it is the bulk-import path.",
            ),
            FixtureResolutionOut(
                identifier="fp-94cdd1d73c07", resolvable=False,
                reasoning="the schema gives no evidence serial and gadgetId are linked",
            ),
        ],
        auth_header_suggestions=[
            AuthHeaderSuggestionOut(
                identifier="auth-0", resolvable=True, header_name="Authorization",
                shape_hint="Authorization: Bearer <access_token>",
                reasoning="oauth2 access tokens are conventionally sent as a bearer Authorization header",
            ),
        ],
    )


def test_draft_setup_writes_qa_yaml_and_resources_proposed_with_yes(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())

    out_dir = tmp_path / "proj"
    exit_code = main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "qa.yaml" in out
    assert "resources.proposed.yaml" in out
    assert "AI-DRAFTED entries are never --accept-able" in out

    qa_yaml = (out_dir / "qa.yaml").read_text(encoding="utf-8")
    assert "Authorization: Bearer" in qa_yaml
    assert "openapi.json" in qa_yaml

    draft_text = (out_dir / "resources.proposed.yaml").read_text(encoding="utf-8")
    assert "[UNREVIEWED -- LOW CONFIDENCE]" in draft_text  # the deterministic "gadget" tier, unchanged
    assert "[AI-DRAFTED:" in draft_text  # the resolved "widget" ambiguous-create
    assert "needs a human decision from scratch" in draft_text  # the declined "gadget"


def test_draft_setup_writes_a_scrubbed_raw_response_audit_log(tmp_path, monkeypatch, capsys):
    """A human reviewer who wants to see exactly what the model said,
    verbatim, must be able to -- but it still must never carry an unscrubbed
    secret-shaped value to disk."""
    _stub_estimate_cost(monkeypatch)
    response = ResourcesDraftResponse(
        fixture_resolutions=[
            FixtureResolutionOut(
                identifier="amb-0", resolvable=True, create_operation="createWidget",
                read_operation="getWidget", id_field="widgetId", reasoning="createWidget's response declares widgetId.",
            ),
        ],
        auth_header_suggestions=[
            AuthHeaderSuggestionOut(
                identifier="auth-0", resolvable=True, header_name="Authorization",
                shape_hint="Authorization: Bearer sk-ABCDEFGHIJKLMNOPQRSTUVWX",
                reasoning="oauth2 bearer convention",
            ),
        ],
    )
    _stub_draft(monkeypatch, response)

    out_dir = tmp_path / "proj"
    exit_code = main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "resources.proposed.ai-response.json" in out

    log_path = out_dir / "resources.proposed.ai-response.json"
    assert log_path.is_file()
    import json

    raw_text = log_path.read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in raw_text
    assert parsed["fixture_resolutions"][0]["identifier"] == "amb-0"


def test_ai_drafted_fixture_is_never_acceptable_through_review_fixtures(tmp_path, monkeypatch):
    """The non-negotiable requirement: nothing this command drafts can become
    active without a human explicitly promoting it through the SAME gate
    `qa suggest-fixtures` / `qa review-fixtures` already enforce."""
    from vqa.fixture_review import accept_proposals

    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    out_dir = tmp_path / "proj"
    main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])

    # "widget" only exists in the AI-DRAFTED section -- suggest_fixtures() never produced it,
    # so review-fixtures has no record of it at all.
    result = accept_proposals(out_dir, ["widget"], dry_run=False)
    assert not result.ok
    assert "no such proposal" in result.refused["widget"]
    assert not result.wrote

    # "gadget" is a real (low-confidence) deterministic proposal, and is still refused.
    result = accept_proposals(out_dir, ["gadget"], dry_run=False)
    assert not result.ok
    assert "UNREVIEWED (low confidence)" in result.refused["gadget"]
    assert not result.wrote
    assert not (out_dir / "resources.yaml").exists()


def test_draft_setup_skips_the_model_entirely_when_nothing_is_ambiguous(tmp_path, monkeypatch, capsys):
    def must_not_run(*args, **kwargs):
        raise AssertionError("no AI call should happen when there is nothing ambiguous to resolve")

    monkeypatch.setattr(draft_client, "estimate_cost", must_not_run)
    monkeypatch.setattr(draft_client, "draft", must_not_run)

    # tests/fixtures/sample_api/openapi.json has no POST-derived fixture candidates and no
    # declared security at all -- genuinely nothing for this command's AI step to do.
    spec = str(Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json")
    out_dir = tmp_path / "proj"
    exit_code = main(["draft-setup", spec, "--dir", str(out_dir), "--url", "https://api.example.test", "--yes"])
    assert exit_code == 0
    assert "Nothing needed an AI second opinion" in capsys.readouterr().out
    assert (out_dir / "qa.yaml").is_file()


def test_draft_setup_declines_without_yes_still_writes_the_deterministic_equivalent(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    out_dir = tmp_path / "proj"
    exit_code = main(["draft-setup", SPEC, "--dir", str(out_dir)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "Not sent" in out
    assert (out_dir / "qa.yaml").is_file()
    assert (out_dir / "resources.proposed.yaml").is_file()
    # No AI section at all -- the model was never called.
    assert "[AI-DRAFTED:" not in (out_dir / "resources.proposed.yaml").read_text(encoding="utf-8")


def test_draft_setup_fails_clearly_and_points_at_the_deterministic_fallback_when_ai_is_unavailable(tmp_path, monkeypatch, capsys):
    def boom(model, system, content):
        raise draft_client.DraftModelError("no Anthropic credentials found. Set ANTHROPIC_API_KEY ...")

    monkeypatch.setattr(draft_client, "estimate_cost", boom)

    out_dir = tmp_path / "proj"
    exit_code = main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])
    assert exit_code == 1
    out = capsys.readouterr().out
    assert "no Anthropic credentials found" in out
    assert "qa new" in out and "qa suggest-fixtures" in out
    # Never silently degrade: the deterministic equivalent is still written and usable.
    assert (out_dir / "qa.yaml").is_file()
    assert (out_dir / "resources.proposed.yaml").is_file()


def test_draft_setup_refuses_to_overwrite_an_existing_project_without_force(tmp_path, monkeypatch, capsys):
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    out_dir = tmp_path / "proj"
    assert main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"]) == 0
    capsys.readouterr()

    exit_code = main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])
    assert exit_code == 1
    assert "already exists" in capsys.readouterr().out


def test_draft_setup_rerun_with_force_cleanly_overwrites_rather_than_duplicating(tmp_path, monkeypatch):
    """A flaky first attempt, or a rerun after fixing a config issue, must
    cleanly replace the previous output -- never append a second copy of the
    auth header-hint comment to qa.yaml or duplicate the AI-DRAFTED section
    in resources.proposed.yaml."""
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    out_dir = tmp_path / "proj"

    assert main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"]) == 0
    assert main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes", "--force"]) == 0

    qa_yaml = (out_dir / "qa.yaml").read_text(encoding="utf-8")
    assert qa_yaml.count("Authorization: Bearer") == 1

    draft_text = (out_dir / "resources.proposed.yaml").read_text(encoding="utf-8")
    assert draft_text.count("[AI-DRAFTED:") == 1

    log_text = (out_dir / "resources.proposed.ai-response.json").read_text(encoding="utf-8")
    assert log_text.count('"identifier": "amb-0"') == 1


def test_draft_setup_resources_proposed_yaml_is_never_loaded_by_qa_lint(tmp_path, monkeypatch):
    """resources.proposed.yaml must stay a pure review artifact: qa lint/plan
    must not notice or load it."""
    _stub_estimate_cost(monkeypatch)
    _stub_draft(monkeypatch, _good_response())
    out_dir = tmp_path / "proj"
    main(["draft-setup", SPEC, "--dir", str(out_dir), "--yes"])

    from vqa.config import load_qa_project

    project = load_qa_project(out_dir)
    assert project.resources.resources == {}


def test_building_the_cli_parser_never_imports_the_draft_extras():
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
    assert result.stdout.strip() == "", f"draft-setup extras leaked into module load: {result.stdout.strip()}"
