"""Phase 8 proposal extensions: update, proposal_id, confidence, warnings."""

import yaml

from vqa.config.models import ResourcesConfig
from vqa.contract.model import ContractModel, Operation, Parameter, ResponseSpec
from vqa.plan.fixture_proposals import render_fixture_draft, suggest_fixtures

ID = Parameter("widget_id", "path", True, {"type": "string"})


def _contract(*, update_body=None, read_props=None, methods=("PATCH",), delete=True, not_found=True,
              update_statuses=("200",)):
    schema = {"type": "object", "properties": {"widget_id": {"type": "string"}}, "required": ["widget_id"]}
    read_schema = {"type": "object", "properties": {"widget_id": {"type": "string"},
                                                    **(read_props if read_props is not None else {"label": {"type": "string"}})}}
    ops = [
        Operation("createWidget", "POST", "/widgets", responses={"201": ResponseSpec("201", "application/json", schema)}),
        Operation("getWidget", "GET", "/widgets/{widget_id}", parameters=(ID,), responses={
            "200": ResponseSpec("200", "application/json", read_schema),
            **({"404": ResponseSpec("404")} if not_found else {}),
        }),
    ]
    if delete:
        ops.append(Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", parameters=(ID,)))
    for method in methods:
        ops.append(Operation(
            f"update{method.title()}Widget", method, "/widgets/{widget_id}", parameters=(ID,),
            request_body_schema=update_body if update_body is not None else {
                "type": "object", "properties": {"label": {"type": "string"}, "quantity": {"type": "integer"}},
            },
            request_body_content_type="application/json", request_body_required=True,
            responses={s: ResponseSpec(s) for s in update_statuses},
        ))
    return ContractModel("c.yaml", tuple(ops))


def test_update_is_proposed_only_with_a_string_field_declared_by_body_and_read():
    proposal = suggest_fixtures(_contract())[0]
    assert (proposal.update_operation, proposal.update_field) == ("updatePatchWidget", "label")
    assert proposal.update_proven
    parsed = yaml.safe_load(render_fixture_draft((proposal,)))
    lifecycle = parsed["resources"]["widget"]["lifecycle"]
    assert lifecycle["update"] == {
        "operation": "updatePatchWidget", "path": {"widget_id": "{id}"},
        "body": {"label": "vqa-updated"}, "expect": {"status": 200},
    }
    assert lifecycle["final_expect"] == {"status": 200, "body": {"label": "vqa-updated"}}
    ResourcesConfig.model_validate(parsed)


def test_update_field_never_guessed():
    # Field absent from the read response, an enum, or two plausible candidates: no update.
    cases = [
        _contract(read_props={"other": {"type": "string"}}),
        _contract(update_body={"type": "object", "properties": {"label": {"type": "string", "enum": ["a", "b"]}}}),
        _contract(
            update_body={"type": "object", "properties": {"label": {"type": "string"}, "note": {"type": "string"}}},
            read_props={"label": {"type": "string"}, "note": {"type": "string"}},
        ),
        _contract(methods=("PUT", "PATCH")),  # two update operations on the item route
        _contract(update_statuses=("200", "204")),  # ambiguous success status
    ]
    for contract in cases:
        proposal = suggest_fixtures(contract)[0]
        assert proposal.update_field is None and not proposal.update_proven
        assert "update" not in (yaml.safe_load(render_fixture_draft((proposal,)))["resources"]["widget"].get("lifecycle") or {})


def test_unproven_update_is_still_surfaced_as_a_warning():
    proposal = suggest_fixtures(_contract(read_props={"other": {"type": "string"}}))[0]
    assert any("no provable string field" in w for w in proposal.warnings)


def test_required_candidate_breaks_a_tie_between_two_fields():
    contract = _contract(
        update_body={"type": "object", "required": ["note"],
                     "properties": {"label": {"type": "string"}, "note": {"type": "string"}}},
        read_props={"label": {"type": "string"}, "note": {"type": "string"}},
    )
    assert suggest_fixtures(contract)[0].update_field == "note"


def test_confidence_levels_and_warnings():
    high = suggest_fixtures(_contract())[0]
    medium = suggest_fixtures(_contract(not_found=False))[0]
    low = suggest_fixtures(_contract(delete=False, methods=()))[0]
    assert (high.confidence, medium.confidence, low.confidence) == ("high", "medium", "low")
    assert not high.warnings or all("update" in w for w in high.warnings)
    assert any("404/410" in w for w in medium.warnings)
    assert any("no single DELETE" in w for w in low.warnings)


def test_proposal_id_is_stable_and_tracks_identity():
    first = suggest_fixtures(_contract())[0]
    again = suggest_fixtures(_contract())[0]
    assert first.proposal_id == again.proposal_id and first.proposal_id.startswith("fp-")
    assert suggest_fixtures(_contract(delete=False, methods=()))[0].proposal_id != first.proposal_id


def test_draft_header_carries_confidence_and_warnings_as_comments():
    proposal = suggest_fixtures(_contract(not_found=False))[0]
    draft = render_fixture_draft((proposal,))
    assert f"# widget: proposal {proposal.proposal_id}, confidence medium" in draft
    assert "#   warning:" in draft
    assert "REVIEW_REQUIRED" not in yaml.safe_load(draft)["resources"]["widget"]["cleanup"]["operation"]
