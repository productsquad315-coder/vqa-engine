"""`qa draft-setup`'s domain logic (vqa.draft.resources): collecting what the
deterministic fixture pass could not resolve, validating a model's answers
at the same "no special trust" boundary every other AI output in this engine
goes through, and rendering the always-review-only draft text. No network
call happens anywhere in this file -- the model's answers are plain
`ResourcesDraftResponse` objects built by hand.
"""

from __future__ import annotations

import yaml

from vqa.contract.model import ContractModel, Operation, Parameter, ResponseSpec
from vqa.draft import resources as setup
from vqa.draft.resources_schema import AuthHeaderSuggestionOut, FixtureResolutionOut, ResourcesDraftResponse
from vqa.plan.fixture_proposals import suggest_fixtures_report


def _ambiguous_create_contract() -> ContractModel:
    """Two POSTs that both resolve to collection path "/widgets" (one of them
    via a trailing slash, exactly how this ambiguity arises from a real
    spec -- see `_suggest_fixtures_report`'s own `path.rstrip("/")`), plus one
    low-confidence GET/POST pair (`gadget`) whose response never confirms an
    id field."""
    widget_schema = {"type": "object", "properties": {"widgetId": {"type": "integer"}, "label": {"type": "string"}}, "required": ["widgetId", "label"]}
    create_a = Operation(
        "createWidget", "POST", "/widgets",
        request_body_schema={"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
        responses={"201": ResponseSpec("201", "application/json", widget_schema)},
    )
    create_b = Operation(
        "importWidget", "POST", "/widgets/",
        request_body_schema={"type": "object", "properties": {"source_id": {"type": "string"}}, "required": ["source_id"]},
        responses={"201": ResponseSpec("201", "application/json", widget_schema)},
    )
    read = Operation(
        "getWidget", "GET", "/widgets/{widgetId}",
        parameters=(Parameter("widgetId", "path", True, {"type": "integer"}),),
        responses={"200": ResponseSpec("200", "application/json", widget_schema), "404": ResponseSpec("404")},
    )
    delete = Operation(
        "deleteWidget", "DELETE", "/widgets/{widgetId}",
        parameters=(Parameter("widgetId", "path", True, {"type": "integer"}),),
        responses={"404": ResponseSpec("404")},
    )

    gadget_create = Operation(
        "createGadget", "POST", "/gadgets",
        request_body_schema={"type": "object", "properties": {"serial": {"type": "string"}}, "required": ["serial"]},
        responses={"201": ResponseSpec("201", "application/json", {
            "type": "object", "properties": {"gadgetId": {"type": "integer"}, "serial": {"type": "string"}}, "required": ["serial"],
        })},
    )
    gadget_read = Operation(
        "getGadget", "GET", "/gadgets/{gadgetId}",
        parameters=(Parameter("gadgetId", "path", True, {"type": "integer"}),),
        responses={"200": ResponseSpec("200", "application/json", {"type": "object", "properties": {"gadgetId": {"type": "integer"}}, "required": []}), "404": ResponseSpec("404")},
    )
    gadget_delete = Operation(
        "deleteGadget", "DELETE", "/gadgets/{gadgetId}",
        parameters=(Parameter("gadgetId", "path", True, {"type": "integer"}),),
        responses={"404": ResponseSpec("404")},
    )
    return ContractModel("spec.json", (create_a, create_b, read, delete, gadget_create, gadget_read, gadget_delete))


def _document_with_oauth2() -> dict:
    return {
        "security": [{"oauth2": ["read"]}],
        "components": {"securitySchemes": {"oauth2": {"type": "oauth2", "flows": {"authorizationCode": {}}}}},
        "paths": {
            "/widgets": {"post": {"operationId": "createWidget"}},
            "/widgets/": {"post": {"operationId": "importWidget"}},
            "/widgets/{widgetId}": {
                "get": {"operationId": "getWidget"}, "delete": {"operationId": "deleteWidget"},
            },
            "/gadgets": {"post": {"operationId": "createGadget"}},
            "/gadgets/{gadgetId}": {
                "get": {"operationId": "getGadget"}, "delete": {"operationId": "deleteGadget"},
            },
        },
    }


def test_collect_fixture_candidates_finds_the_ambiguous_create_and_the_low_confidence_guess():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    by_kind = {c.kind: c for c in candidates}

    assert by_kind["ambiguous_create"].name == "widget"
    assert set(by_kind["ambiguous_create"].candidate_creates) == {"createWidget", "importWidget"}
    assert by_kind["ambiguous_create"].read_operation == "getWidget"

    assert by_kind["low_confidence"].name == "gadget"
    assert by_kind["low_confidence"].candidate_creates == ("createGadget",)
    assert by_kind["low_confidence"].current_guess_id_field == "gadgetId"


def test_collect_unresolved_auth_groups_by_requirement_and_skips_resolved_operations():
    contract = _ambiguous_create_contract()
    document = _document_with_oauth2()
    requirements = setup.collect_unresolved_auth(contract, document)
    assert len(requirements) == 1
    assert requirements[0].scheme_names == ("oauth2",)
    assert set(requirements[0].operation_ids) == {
        "createWidget", "importWidget", "getWidget", "deleteWidget", "createGadget", "getGadget", "deleteGadget",
    }


def test_deterministic_header_hints_needs_no_ai_for_a_resolved_bearer_scheme():
    widget_schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    op = Operation(
        "listThings", "GET", "/things", auth_headers=("Authorization",),
        responses={"200": ResponseSpec("200", "application/json", widget_schema)},
    )
    contract = ContractModel("spec.json", (op,))
    document = {
        "security": [{"bearerAuth": []}],
        "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
        "paths": {"/things": {"get": {"operationId": "listThings"}}},
    }
    hints = setup.deterministic_header_hints(contract, document)
    assert hints == ["Authorization: Bearer ${secret:API_TOKEN}"]
    # And a resolved scheme is never offered to the model as "unresolved".
    assert setup.collect_unresolved_auth(contract, document) == []


def test_validate_fixture_resolutions_accepts_a_sound_answer_and_tags_it_unreviewed():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="amb-0", resolvable=True, create_operation="createWidget",
            read_operation="getWidget", id_field="widgetId", reasoning="createWidget's response declares widgetId.",
        ),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    assert len(accepted) == 1
    resolved = accepted[0]
    assert resolved.proposal.create_operation == "createWidget"
    assert resolved.proposal.id_field == "widgetId"
    # An AI guess, however sound, never outranks the engine's own lowest-confidence tier.
    assert resolved.proposal.tier == "unreviewed_low_confidence"
    assert resolved.proposal.confidence == "low"
    assert "AI-DRAFTED:" in resolved.proposal.low_confidence_reason
    # The low-confidence "gadget" candidate was never answered -> declined, not silently dropped.
    assert any(d.candidate.name == "gadget" for d in declined)


def test_validate_fixture_resolutions_rejects_an_invented_operation():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="amb-0", resolvable=True, create_operation="totallyMadeUpOperation",
            read_operation="getWidget", id_field="widgetId", reasoning="invented",
        ),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    assert accepted == []
    reasons = [d.reasoning for d in declined if d.candidate.identifier == "amb-0"]
    assert reasons and "was not one of the operations offered" in reasons[0]


def test_validate_fixture_resolutions_rejects_an_id_field_absent_from_the_schema():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="amb-0", resolvable=True, create_operation="createWidget",
            read_operation="getWidget", id_field="not_a_real_field", reasoning="guess",
        ),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    assert accepted == []
    reasons = [d.reasoning for d in declined if d.candidate.identifier == "amb-0"]
    assert reasons and "is not a property of" in reasons[0]


def test_validate_fixture_resolutions_rejects_an_id_field_typed_as_an_object():
    """A field that exists by name but is typed `object`/`array` would
    silently break `$.field`-style binding once a human copies the AI's
    answer into resources.yaml -- it must be declined, not accepted on name
    alone, the same way an absent field already is."""
    widget_schema = {
        "type": "object",
        "properties": {
            "widgetId": {"type": "integer"},
            "label": {"type": "string"},
            "metadata": {"type": "object", "properties": {"source": {"type": "string"}}},
        },
        "required": ["widgetId", "label"],
    }
    create = Operation(
        "createWidget", "POST", "/widgets",
        request_body_schema={"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]},
        responses={"201": ResponseSpec("201", "application/json", widget_schema)},
    )
    read = Operation(
        "getWidget", "GET", "/widgets/{widgetId}",
        parameters=(Parameter("widgetId", "path", True, {"type": "integer"}),),
        responses={"200": ResponseSpec("200", "application/json", widget_schema), "404": ResponseSpec("404")},
    )
    contract = ContractModel("spec.json", (create, read))
    candidate = setup.FixtureCandidate(
        identifier="low-0", kind="low_confidence", name="widget", read_operation="getWidget",
        path_parameter="widgetId", collection_path="/widgets", candidate_creates=("createWidget",),
        current_guess_id_field=None, reason="no confirmed id field",
    )
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="low-0", resolvable=True, create_operation="createWidget",
            read_operation="getWidget", id_field="metadata", reasoning="metadata looks like it could identify the widget",
        ),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, [candidate], response)
    assert accepted == []
    reasons = [d.reasoning for d in declined if d.candidate.identifier == "low-0"]
    assert reasons and "is typed 'object'" in reasons[0] and "not usable as a resource identifier" in reasons[0]


def test_validate_fixture_resolutions_declines_a_candidate_the_model_answered_twice():
    """Two entries for the same identifier in one response is an internally
    inconsistent answer -- it must be declined outright, never resolved by
    silently picking whichever entry happens to come first."""
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="amb-0", resolvable=True, create_operation="createWidget",
            read_operation="getWidget", id_field="widgetId", reasoning="first answer",
        ),
        FixtureResolutionOut(identifier="amb-0", resolvable=False, reasoning="second, contradictory answer"),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    assert accepted == []
    reasons = [d.reasoning for d in declined if d.candidate.identifier == "amb-0"]
    assert reasons and "answered this candidate 2 times" in reasons[0]


def test_validate_fixture_resolutions_honors_a_genuine_decline():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(identifier="amb-0", resolvable=False, reasoning="the schema gives no real signal"),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    assert accepted == []
    assert any(d.candidate.identifier == "amb-0" and d.reasoning == "the schema gives no real signal" for d in declined)


def test_validate_auth_suggestions_scrubs_a_secret_shaped_value_defensively():
    requirement = setup.AuthRequirement(
        identifier="auth-0", scheme_names=("oauth2",), schemes={"oauth2": {"type": "oauth2"}},
        operation_ids=("createWidget",),
    )
    response = ResourcesDraftResponse(auth_header_suggestions=[
        AuthHeaderSuggestionOut(
            identifier="auth-0", resolvable=True, header_name="Authorization",
            shape_hint="Authorization: Bearer sk-ABCDEFGHIJKLMNOPQRSTUVWX",
            reasoning="oauth2 bearer convention",
        ),
    ])
    accepted, declined = setup.validate_auth_suggestions([requirement], response)
    assert declined == []
    assert len(accepted) == 1
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in accepted[0].shape_hint
    assert "REDACTED" in accepted[0].shape_hint


def test_validate_auth_suggestions_declines_a_requirement_the_model_answered_twice():
    requirement = setup.AuthRequirement(
        identifier="auth-0", scheme_names=("oauth2",), schemes={"oauth2": {"type": "oauth2"}},
        operation_ids=("createWidget",),
    )
    response = ResourcesDraftResponse(auth_header_suggestions=[
        AuthHeaderSuggestionOut(identifier="auth-0", resolvable=True, header_name="Authorization", shape_hint="Authorization: Bearer <token>", reasoning="first"),
        AuthHeaderSuggestionOut(identifier="auth-0", resolvable=False, reasoning="second, contradictory answer"),
    ])
    accepted, declined = setup.validate_auth_suggestions([requirement], response)
    assert accepted == []
    assert "answered this requirement 2 times" in declined[0].reasoning


def test_validate_auth_suggestions_falls_back_to_a_placeholder_when_shape_hint_is_empty():
    """`resolvable: true` with no actual resolution data (an empty
    shape_hint) must not produce a draft that LOOKS resolved but carries no
    usable content -- it falls back to a generic placeholder, never a blank
    hint."""
    requirement = setup.AuthRequirement(
        identifier="auth-0", scheme_names=("oauth2",), schemes={"oauth2": {"type": "oauth2"}},
        operation_ids=("createWidget",),
    )
    response = ResourcesDraftResponse(auth_header_suggestions=[
        AuthHeaderSuggestionOut(identifier="auth-0", resolvable=True, header_name="Authorization", shape_hint="", reasoning="bearer convention"),
    ])
    accepted, declined = setup.validate_auth_suggestions([requirement], response)
    assert declined == []
    assert len(accepted) == 1
    assert accepted[0].shape_hint == "Authorization: <value>"


def test_validate_auth_suggestions_honors_a_decline_for_a_non_header_scheme():
    requirement = setup.AuthRequirement(
        identifier="auth-0", scheme_names=("apiKeyInQuery",), schemes={"apiKeyInQuery": {"type": "apiKey", "in": "query", "name": "api_key"}},
        operation_ids=("createWidget",),
    )
    response = ResourcesDraftResponse(auth_header_suggestions=[
        AuthHeaderSuggestionOut(identifier="auth-0", resolvable=False, reasoning="this is a query parameter, not a header"),
    ])
    accepted, declined = setup.validate_auth_suggestions([requirement], response)
    assert accepted == []
    assert declined[0].reasoning == "this is a query parameter, not a header"


def test_render_ai_fixture_section_and_still_unresolved_round_trip_as_yaml():
    contract = _ambiguous_create_contract()
    report = suggest_fixtures_report(contract)
    candidates = setup.collect_fixture_candidates(contract, report)
    low_confidence_id = next(c.identifier for c in candidates if c.kind == "low_confidence")
    response = ResourcesDraftResponse(fixture_resolutions=[
        FixtureResolutionOut(
            identifier="amb-0", resolvable=True, create_operation="createWidget",
            read_operation="getWidget", id_field="widgetId", reasoning="createWidget's response declares widgetId.",
        ),
        FixtureResolutionOut(identifier=low_confidence_id, resolvable=False, reasoning="no real signal"),
    ])
    accepted, declined = setup.validate_fixture_resolutions(contract, candidates, response)
    draft = setup.ResourcesDraft(
        deterministic_proposals=report.proposals, deterministic_rejections=report.rejections,
        ai_resolved=accepted, ai_declined_fixtures=declined, ai_resolved_auth=[], ai_declined_auth=[],
        model="claude-opus-5-5",
    )
    section = setup.render_ai_fixture_section(draft)
    assert "[AI-DRAFTED:" in section
    # Strip comments before parsing -- this file is comments-then-yaml, same convention as render_fixture_draft.
    yaml_only = "\n".join(line for line in section.splitlines() if not line.lstrip().startswith("#"))
    parsed = yaml.safe_load(yaml_only)
    assert parsed["resources"]["widget"]["created_by"] == ["createWidget"]
    assert parsed["bind"]["getWidget"] == {"path.widgetId": "widget"}

    unresolved = setup.render_still_unresolved(draft)
    assert "gadget" in unresolved
    assert "needs a human decision from scratch" in unresolved


def test_dump_raw_response_scrubbed_is_valid_json_and_scrubs_secret_shaped_values():
    """The raw-response audit log is a pure diagnostic artifact, but it still
    must never carry an unscrubbed secret to disk -- same boundary as the
    validated shape_hint already crosses."""
    import json

    response = ResourcesDraftResponse(
        fixture_resolutions=[
            FixtureResolutionOut(identifier="amb-0", resolvable=False, reasoning="no real signal"),
        ],
        auth_header_suggestions=[
            AuthHeaderSuggestionOut(
                identifier="auth-0", resolvable=True, header_name="Authorization",
                shape_hint="Authorization: Bearer sk-ABCDEFGHIJKLMNOPQRSTUVWX",
                reasoning="oauth2 bearer convention",
            ),
        ],
    )
    text = setup.dump_raw_response_scrubbed(response)
    parsed = json.loads(text)  # must be valid JSON
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in text
    assert "REDACTED" in text
    assert parsed["fixture_resolutions"][0]["identifier"] == "amb-0"
    assert parsed["auth_header_suggestions"][0]["header_name"] == "Authorization"
