"""Fixture suggestions must remain conservative and offline."""

from pathlib import Path

import yaml

from vqa.cli import main
from vqa.config.models import ResourcesConfig
from vqa.contract.model import ContractModel, Operation, Parameter, ResponseSpec
from vqa.plan.fixture_proposals import render_fixture_draft, suggest_fixtures, suggest_fixtures_report


def _contract(*, id_required=True, duplicate_create=False, id_type="string",
              with_delete=False, with_not_found=False):
    schema = {
        "type": "object",
        "properties": {"widget_id": {"type": id_type}},
        "required": ["widget_id"] if id_required else [],
    }
    create = Operation("createWidget", "POST", "/widgets", responses={
        "201": ResponseSpec("201", "application/json", schema),
    })
    read = Operation(
        "getWidget", "GET", "/widgets/{widget_id}",
        parameters=(Parameter("widget_id", "path", True, {"type": "string"}),),
        responses={"404": ResponseSpec("404")} if with_not_found else {},
    )
    operations = (create, read)
    if with_delete:
        operations += (Operation(
            "deleteWidget", "DELETE", "/widgets/{widget_id}",
            parameters=(Parameter("widget_id", "path", True, {"type": "string"}),),
        ),)
    if duplicate_create:
        operations += (Operation("createWidgetAgain", "POST", "/widgets", responses=create.responses),)
    return ContractModel("reviewed.yaml", operations)


def test_high_confidence_link_renders_non_active_review_draft():
    proposals = suggest_fixtures(_contract())
    assert len(proposals) == 1
    assert proposals[0].create_operation == "createWidget"
    draft = render_fixture_draft(proposals)
    parsed = yaml.safe_load(draft)
    assert parsed["resources"]["widget"]["id"] == "$.widget_id"
    assert parsed["resources"]["widget"]["read"]["operation"] == "getWidget"
    assert parsed["resources"]["widget"]["cleanup"]["operation"] == "REVIEW_REQUIRED"
    assert "lifecycle" not in parsed["resources"]["widget"]
    assert parsed["bind"]["getWidget"] == {"path.widget_id": "widget"}
    assert parsed["bind"] == {"getWidget": {"path.widget_id": "widget"}}


def test_matching_delete_and_explicit_not_found_propose_cleanup_and_lifecycle():
    proposal = suggest_fixtures(_contract(with_delete=True, with_not_found=True))[0]
    assert proposal.cleanup_operation == "deleteWidget"
    assert proposal.not_found_status == 404

    parsed = yaml.safe_load(render_fixture_draft((proposal,)))
    widget = parsed["resources"]["widget"]
    assert widget["cleanup"] == {
        "operation": "deleteWidget", "path": {"widget_id": "{id}"},
    }
    assert widget["lifecycle"] == {"not_found_status": 404}
    assert parsed["bind"] == {
        "deleteWidget": {"path.widget_id": "widget"},
        "getWidget": {"path.widget_id": "widget"},
    }


def test_reuse_is_limited_to_the_exact_item_route_and_id_type():
    contract = _contract(with_delete=True, with_not_found=True)
    operations = contract.operations + (
        Operation("archiveWidget", "POST", "/widgets/{widget_id}/archive",
                  parameters=(Parameter("widget_id", "path", True, {"type": "string"}),)),
        Operation("getWidgetEvent", "GET", "/widgets/{widget_id}/events/{event_id}", parameters=(
            Parameter("widget_id", "path", True, {"type": "string"}),
            Parameter("event_id", "path", True, {"type": "string"}),
        )),
    )
    proposal = suggest_fixtures(ContractModel("widgets.yaml", operations))[0]
    assert proposal.reusable_operations == ("deleteWidget", "getWidget")


def _petstore_contract():
    def resource_operations(name, collection, create_id, read_id):
        schema = {
            "type": "object",
            "properties": {create_id: {"type": "integer"}},
            "required": [create_id],
        }
        item_path = f"{collection}/{{{read_id}}}"
        parameter = Parameter(read_id, "path", True, {"type": "integer"})
        title = name.capitalize()
        return (
            Operation(f"create{title}", "POST", collection, responses={
                "200": ResponseSpec("200", "application/json", schema),
            }),
            Operation(f"get{title}ById", "GET", item_path, parameters=(parameter,), responses={
                "200": ResponseSpec("200", "application/json", schema),
                "404": ResponseSpec("404"),
            }),
            Operation(f"delete{title}", "DELETE", item_path, parameters=(parameter,)),
        )

    return ContractModel("petstore.yaml", (
        *resource_operations("pet", "/pet", "id", "petId"),
        *resource_operations("order", "/store/order", "id", "orderId"),
    ))


def test_petstore_shaped_pet_and_order_proposals_are_deterministic():
    proposals = suggest_fixtures(_petstore_contract())
    assert [proposal.name for proposal in proposals] == ["order", "pet"]
    assert [(proposal.id_field, proposal.path_parameter) for proposal in proposals] == [
        ("id", "orderId"), ("id", "petId"),
    ]
    assert [proposal.cleanup_operation for proposal in proposals] == ["deleteOrder", "deletePet"]
    assert all(proposal.not_found_status == 404 for proposal in proposals)

    parsed = yaml.safe_load(render_fixture_draft(proposals))
    assert list(parsed["resources"]) == ["order", "pet"]
    assert parsed["resources"]["pet"]["id"] == "$.id"
    assert parsed["resources"]["pet"]["read"]["path"] == {"petId": "{id}"}
    assert parsed["resources"]["order"]["lifecycle"] == {"not_found_status": 404}
    ResourcesConfig.model_validate(parsed)


def test_cleanup_without_declared_not_found_does_not_enable_lifecycle():
    proposal = suggest_fixtures(_contract(with_delete=True))[0]
    assert proposal.cleanup_operation == "deleteWidget"
    assert proposal.not_found_status is None
    parsed = yaml.safe_load(render_fixture_draft((proposal,)))
    assert "lifecycle" not in parsed["resources"]["widget"]


def test_ambiguous_cleanup_is_not_proposed_or_used_for_lifecycle():
    contract = _contract(with_delete=True, with_not_found=True)
    operations = contract.operations + (Operation(
        "purgeWidget", "DELETE", "/widgets/{widget_id}",
        parameters=(Parameter("widget_id", "path", True, {"type": "string"}),),
    ),)
    proposal = suggest_fixtures(ContractModel("ambiguous.yaml", operations))[0]
    assert proposal.cleanup_operation is None
    assert proposal.not_found_status is None
    parsed = yaml.safe_load(render_fixture_draft((proposal,)))
    assert parsed["resources"]["widget"]["cleanup"]["operation"] == "REVIEW_REQUIRED"
    assert "lifecycle" not in parsed["resources"]["widget"]


def test_uncertain_links_are_not_suggested():
    # Multiple POST operations on the same collection: structurally
    # impossible to know which one a later GET would read back, so this
    # stays a plain rejection with no draft at all (Part 2 only drafts a
    # candidate that has a single, known create operation to point at).
    assert not suggest_fixtures(_contract(duplicate_create=True))


def test_unconfirmed_response_id_still_drafts_a_low_confidence_guess():
    """Part 2: when neither a server-confirmed response field NOR a
    client-settable body field (Part 1) explains the id, the engine must
    still draft something -- a maximally-flagged, best-effort guess -- never
    go back to reporting nothing."""
    for contract in (_contract(id_required=False), _contract(id_type="integer")):
        proposals = suggest_fixtures(contract)
        assert len(proposals) == 1
        proposal = proposals[0]
        assert proposal.tier == "unreviewed_low_confidence"
        assert proposal.confidence == "low"
        assert proposal.low_confidence_reason is not None
        assert any("UNREVIEWED" in w for w in proposal.warnings)


def test_optional_generic_petstore_id_is_not_treated_as_high_confidence():
    operations = list(_petstore_contract().operations)
    create = operations[0]
    response = create.responses["200"]
    optional_schema = {**response.schema, "required": []}
    operations[0] = Operation(
        create.operation_id, create.method, create.path,
        responses={"200": ResponseSpec("200", "application/json", optional_schema)},
    )
    report = suggest_fixtures_report(ContractModel("petstore.yaml", tuple(operations)))
    by_name = {proposal.name: proposal for proposal in report.proposals}
    assert set(by_name) == {"order", "pet"}
    assert by_name["order"].tier == "standard"
    # The optional id is no longer server-confirmed, and this create's own
    # request body schema declares no id-shaped field either (so Part 1
    # cannot apply) -- Part 2 still drafts a flagged, low-confidence guess
    # for pet rather than silently dropping it, but it is never treated as
    # confirmed/high-confidence.
    assert by_name["pet"].tier == "unreviewed_low_confidence"
    assert by_name["pet"].confidence == "low"


def test_cli_suggests_from_spec_without_touching_active_resources(tmp_path, capsys):
    spec = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"
    active = tmp_path / "resources.yaml"
    active.write_text("resources: {}\n", encoding="utf-8")
    draft = tmp_path / "resources.proposed.yaml"
    assert main(["suggest-fixtures", str(spec), "--out", str(draft)]) == 0
    assert yaml.safe_load(draft.read_text(encoding="utf-8"))["fixtures"]["widget"] == ["createWidget"]
    assert active.read_text(encoding="utf-8") == "resources: {}\n"
    assert main(["suggest-fixtures", str(spec), "--out", str(draft)]) == 1
    assert "Could not create" in capsys.readouterr().out


def test_client_settable_id_gets_a_vqa_generated_id_proposal():
    """Part 1: Petstore-shaped gap -- the client sets `id` on create, so a
    later GET succeeding never proves it read back what this create just
    made. Rather than reject the link, Govi Testing Engine generates and controls that id
    itself: the ambiguity disappears because Govi Testing Engine chose the value."""
    request_body_schema = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": []}
    response_schema = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": []}
    create = Operation(
        "createWidget", "POST", "/widgets", request_body_schema=request_body_schema,
        request_body_content_type="application/json",
        responses={"201": ResponseSpec("201", "application/json", response_schema)},
    )
    read = Operation(
        "getWidget", "GET", "/widgets/{widget_id}",
        parameters=(Parameter("widget_id", "path", True, {"type": "integer"}),),
    )
    contract = ContractModel("widgets.yaml", (create, read))

    report = suggest_fixtures_report(contract)
    assert report.rejections == ()
    assert len(report.proposals) == 1
    proposal = report.proposals[0]
    assert proposal.tier == "vqa_generated_id"
    assert proposal.generated_id_field == "id"
    assert proposal.generated_id_kind == "integer"
    assert any("GOVI-GENERATED ID" in w and "'id'" in w for w in proposal.warnings)

    parsed = yaml.safe_load(render_fixture_draft(report.proposals))
    assert parsed["resources"]["widget"]["generated_id"] == {"field": "id", "kind": "integer"}
    assert "[GOVI-GENERATED ID]" in render_fixture_draft(report.proposals)
    # The normal review gate still applies: the dataclass having a generated
    # id does not by itself make it high-confidence or auto-acceptable.
    ResourcesConfig.model_validate(parsed)


def test_ambiguous_response_id_fields_get_a_flagged_low_confidence_guess():
    response_schema = {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "widget_id": {"type": "integer"}},
        "required": ["id", "widget_id"],
    }
    create = Operation("createWidget", "POST", "/widgets", responses={
        "201": ResponseSpec("201", "application/json", response_schema),
    })
    read = Operation(
        "getWidget", "GET", "/widgets/{widget_id}",
        parameters=(Parameter("widget_id", "path", True, {"type": "integer"}),),
    )
    report = suggest_fixtures_report(ContractModel("widgets.yaml", (create, read)))
    assert report.rejections == ()
    assert len(report.proposals) == 1
    proposal = report.proposals[0]
    assert proposal.tier == "unreviewed_low_confidence"
    assert "ambiguous" in proposal.low_confidence_reason


def test_multiple_creates_on_one_collection_are_explained():
    contract = _contract(duplicate_create=True)
    report = suggest_fixtures_report(contract)
    assert report.proposals == ()
    assert len(report.rejections) == 1
    rejection = report.rejections[0]
    assert rejection.create_operation is None
    assert rejection.read_operation == "getWidget"
    assert "createWidget" in rejection.reason and "createWidgetAgain" in rejection.reason


def test_cli_writes_a_vqa_generated_id_draft_for_a_client_settable_id(tmp_path, capsys):
    """The exact Petstore-shaped gap (client sets `id` on create) must now
    produce a draft -- never just a rejection message -- clearly tagged as
    GOVI-generated-id, still subject to the normal review gate."""
    spec = tmp_path / "openapi.yaml"
    spec.write_text(yaml.safe_dump({
        "openapi": "3.0.3",
        "info": {"title": "Petstore-shaped", "version": "1"},
        "paths": {
            "/widgets": {
                "post": {
                    "operationId": "createWidget",
                    "requestBody": {"content": {"application/json": {"schema": {
                        "type": "object", "properties": {"id": {"type": "integer"}},
                    }}}},
                    "responses": {"201": {"description": "ok", "content": {"application/json": {"schema": {
                        "type": "object", "properties": {"id": {"type": "integer"}},
                    }}}}},
                },
            },
            "/widgets/{widget_id}": {
                "get": {
                    "operationId": "getWidget",
                    "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "ok"}},
                },
            },
        },
    }), encoding="utf-8")
    draft = tmp_path / "resources.proposed.yaml"
    assert main(["suggest-fixtures", str(spec), "--out", str(draft)]) == 0
    out = capsys.readouterr().out
    assert draft.exists()
    assert "GOVI-generated-id" in out
    parsed = yaml.safe_load(draft.read_text(encoding="utf-8"))
    assert parsed["resources"]["widget"]["generated_id"] == {"field": "id", "kind": "integer"}


def test_cli_drafts_what_it_can_and_still_lists_what_remains_undraftable(tmp_path, capsys):
    """One resource is confirmed (standard tier); a second collection has two
    competing POST operations, which stays a genuinely undraftable rejection
    (there is no safe way to pick which create produced the resource). The
    CLI must write the draft for the first AND still explain the second,
    never silently drop either."""
    spec = tmp_path / "openapi.yaml"
    spec.write_text(yaml.safe_dump({
        "openapi": "3.0.3",
        "info": {"title": "Mixed", "version": "1"},
        "paths": {
            "/widgets": {
                "post": {
                    "operationId": "createWidget",
                    "responses": {"201": {"description": "ok", "content": {"application/json": {"schema": {
                        "type": "object", "properties": {"widget_id": {"type": "string"}},
                        "required": ["widget_id"],
                    }}}}},
                },
            },
            "/widgets/{widget_id}": {
                "get": {
                    "operationId": "getWidget",
                    "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "ok"}},
                },
            },
            # Two distinct paths that normalize to the same collection ("/gadgets"):
            # genuinely ambiguous, no safe way to pick a single create operation.
            "/gadgets": {
                "post": {"operationId": "createGadget", "responses": {"201": {"description": "ok"}}},
            },
            "/gadgets/": {
                "post": {"operationId": "createGadgetAlt", "responses": {"201": {"description": "ok"}}},
            },
            "/gadgets/{gadgetId}": {
                "get": {
                    "operationId": "getGadget",
                    "parameters": [{"name": "gadgetId", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "ok"}},
                },
            },
        },
    }), encoding="utf-8")
    draft = tmp_path / "resources.proposed.yaml"
    assert main(["suggest-fixtures", str(spec), "--out", str(draft)]) == 0
    out = capsys.readouterr().out
    assert draft.exists()
    parsed = yaml.safe_load(draft.read_text(encoding="utf-8"))
    assert list(parsed["resources"]) == ["widget"]
    assert "standard (server-confirmed)" in out
    assert "could not be drafted at all" in out
    assert "createGadget" in out and "createGadgetAlt" in out
    assert "getGadget" in out


def test_cli_with_no_structural_candidates_says_so(tmp_path, capsys):
    spec = tmp_path / "openapi.yaml"
    spec.write_text(yaml.safe_dump({
        "openapi": "3.0.3",
        "info": {"title": "Read only", "version": "1"},
        "paths": {"/things": {"get": {"operationId": "listThings", "responses": {"200": {"description": "ok"}}}}},
    }), encoding="utf-8")
    assert main(["suggest-fixtures", str(spec)]) == 0
    out = capsys.readouterr().out
    assert "No high-confidence" in out
    assert "No GET operation with a single required path id" in out


def test_cli_with_no_confident_link_writes_nothing(tmp_path, capsys):
    spec = tmp_path / "openapi.yaml"
    spec.write_text(yaml.safe_dump({
        "openapi": "3.0.3",
        "info": {"title": "Read only", "version": "1"},
        "paths": {"/things": {"get": {"operationId": "listThings", "responses": {"200": {"description": "ok"}}}}},
    }), encoding="utf-8")
    draft = tmp_path / "resources.proposed.yaml"
    assert main(["suggest-fixtures", str(spec)]) == 0
    assert not draft.exists()
    assert "No high-confidence" in capsys.readouterr().out
