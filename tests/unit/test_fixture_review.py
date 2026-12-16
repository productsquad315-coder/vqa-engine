"""review-fixtures preview and explicit acceptance (the only resources.yaml writer)."""

import json
import os
import shutil
from pathlib import Path

import pytest
import yaml

from vqa import fixture_review
from vqa.config import load_qa_project
from vqa.config.errors import ConfigError, ConfigValidationError
from vqa.fixture_review import accept_proposals, review_fixtures

SAMPLE = Path(__file__).parent.parent / "fixtures"

EXISTING_WIDGET = (
    "resources:\n  widget:\n    created_by: [createWidget]\n    id: $.widget_id\n"
    "    cleanup: {operation: deleteWidget, path: {widget_id: '{id}'}}\n"
)


def _project(tmp_path, resources_text="resources: {}\n", drop_delete=False):
    project = tmp_path / "project"
    shutil.copytree(SAMPLE / "sample_project", project)
    spec = json.loads((SAMPLE / "sample_api" / "openapi.json").read_text(encoding="utf-8"))
    if drop_delete:
        spec["paths"]["/widgets/{widget_id}"].pop("delete")
        shutil.rmtree(project / "cases")  # the sample cases name deleteWidget
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    qa = yaml.safe_load((project / "qa.yaml").read_text(encoding="utf-8"))
    qa["spec"] = str(spec_path)
    (project / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")
    (project / "resources.yaml").write_text(resources_text, encoding="utf-8", newline="")
    return project


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def _bytes(project):
    return (project / "resources.yaml").read_bytes()


def test_review_previews_requests_gate_and_cost_without_touching_files(tmp_path):
    project = _project(tmp_path)
    before = {p: p.read_bytes() for p in project.rglob("*") if p.is_file()}
    review = review_fixtures(project)
    assert {p: p.read_bytes() for p in project.rglob("*") if p.is_file()} == before

    [widget] = review.proposals
    assert (widget.name, widget.confidence, widget.active) == ("widget", "high", False)
    assert widget.id_path == "$.widget_id"
    create = widget.requests["create"]
    assert (create["method"], create["path"]) == ("POST", "/widgets")
    assert create["body"]["app_id"] and create["headers"]["X-Widget-API-Key"] != "test-secret-value"
    assert widget.requests["read"]["path"] == "/widgets/<id>"
    assert widget.requests["cleanup"]["method"] == "DELETE"
    assert [item["operation"] for item in widget.dependencies] == [
        "deleteWidget", "getWidget", "patchWidget",
    ]
    assert all(item["field"] == "path.widget_id" for item in widget.dependencies)
    assert all(item["resource"] == "widget" for item in widget.dependencies)
    assert all(item["state"] == "missing_fixture" for item in widget.dependencies)
    assert all("missing ID for resource 'widget'" in item["message"] for item in widget.dependencies)
    policies = {g["rule"]: g for g in widget.gate}
    assert not policies["G1"]["blocked"] and "cleanup" in policies["G1"]["policy"]
    assert not policies["G14"]["blocked"]
    assert widget.records_per_run >= 2 and "per run" in widget.summary
    text = review.render()
    assert "widget" in text and "test-secret-value" not in text and "POST /widgets" in text


def test_a_secret_under_an_unrecognized_field_name_is_still_scrubbed(tmp_path, monkeypatch):
    """redact_request only catches a secret under a RECOGNIZED sensitive
    field name (sensitive_fields, or a name like *_key/*_token). A project's
    own header or data field can hold a resolved ${secret:NAME} value under
    a name this module has never heard of (e.g. "X-Tenant-Secret", a QA-data
    body field) -- that must still be caught by matching the actual VALUE,
    not just the name. Regression guard for a real leak found via
    tests/integration/test_secret_leak_sweep.py."""
    monkeypatch.setenv("TENANT_SECRET", "canary-tenant-value-zzz999")
    project = _project(tmp_path)
    qa = yaml.safe_load((project / "qa.yaml").read_text(encoding="utf-8"))
    qa["environments"]["local"]["headers"]["X-Tenant-Secret"] = "${secret:TENANT_SECRET}"
    # Deliberately NOT added to sensitive_fields -- that's the point: this
    # value must be scrubbed by VALUE, with no name-based help at all.
    (project / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")

    review = review_fixtures(project)
    [widget] = review.proposals
    for request in widget.requests.values():
        assert "canary-tenant-value-zzz999" not in json.dumps(request)
    text = review.render()
    assert "canary-tenant-value-zzz999" not in text
    as_json = json.dumps(review.to_json_dict())
    assert "canary-tenant-value-zzz999" not in as_json


def test_review_reports_an_already_active_resource(tmp_path):
    project = _project(tmp_path)
    assert accept_proposals(project, ["widget"], dry_run=False).wrote
    [widget] = review_fixtures(project).proposals
    assert widget.active and widget.active_matches


def test_review_flags_incomplete_proposals_as_not_acceptable(tmp_path):
    review = review_fixtures(_project(tmp_path, drop_delete=True))
    [widget] = review.proposals
    assert widget.confidence == "low" and widget.records_per_run == 0
    assert any("REVIEW_REQUIRED" in b for b in widget.accept_blockers)
    assert "cannot be accepted" in review.render()


def test_dry_run_returns_the_diff_and_writes_nothing(tmp_path):
    project = _project(tmp_path)
    before = _bytes(project)
    result = accept_proposals(project, ["widget"])
    assert result.dry_run and result.ok and not result.wrote
    assert "+  widget:" in result.diff and result.accepted == ["widget"]
    assert _bytes(project) == before


def test_acceptance_writes_the_active_entry_and_the_project_loads(tmp_path):
    project = _project(tmp_path, EXISTING_WIDGET.replace("widget:", "other:", 1))
    result = accept_proposals(project, ["widget"], dry_run=False)
    assert result.wrote and result.backup is None
    loaded = load_qa_project(project)
    assert set(loaded.resources.resources) == {"other", "widget"}
    assert loaded.resources.resources["widget"].lifecycle.not_found_status == 404
    assert loaded.resources.fixtures["widget"][0].operation == "createWidget"
    assert loaded.resources.bind["deleteWidget"]["path.widget_id"] == "widget"
    assert loaded.resources.bind["getWidget"]["path.widget_id"] == "widget"
    assert loaded.resources.bind["patchWidget"]["path.widget_id"] == "widget"
    assert not list(project.glob("resources.yaml.*"))


def test_comments_trigger_a_numbered_backup_and_proposal_id_is_accepted(tmp_path):
    project = _project(tmp_path, "# hand written notes\nresources: {}\n")
    proposal_id = review_fixtures(project).proposals[0].proposal_id
    result = accept_proposals(project, [proposal_id], dry_run=False)
    assert result.wrote and result.backup.name == "resources.yaml.bak-1"
    assert result.backup.read_text(encoding="utf-8").startswith("# hand written notes")
    # A later acceptance never overwrites an earlier backup.
    (project / "resources.yaml").write_text("# again\nresources: {}\n", encoding="utf-8")
    assert accept_proposals(project, ["widget"], dry_run=False).backup.name == "resources.yaml.bak-2"
    assert result.backup.read_text(encoding="utf-8").startswith("# hand written notes")


def test_an_existing_resource_is_never_overwritten(tmp_path):
    project = _project(tmp_path, EXISTING_WIDGET)
    before = _bytes(project)
    result = accept_proposals(project, ["widget"], dry_run=False)
    assert not result.ok and not result.wrote and "conflict" in result.refused["widget"]
    assert _bytes(project) == before


def test_a_conflicting_fixture_is_refused(tmp_path):
    project = _project(tmp_path, "fixtures:\n  widget: [createWidget]\n")
    before = _bytes(project)
    result = accept_proposals(project, ["widget"], dry_run=False)
    assert "conflict" in result.refused["widget"] and _bytes(project) == before


def test_a_conflicting_dependent_operation_bind_is_refused(tmp_path):
    project = _project(tmp_path, """resources:
  other:
    created_by: [createWidget]
    id: $.widget_id
    cleanup: {operation: deleteWidget, path: {widget_id: '{id}'}}
fixtures:
  other: [createWidget]
bind:
  deleteWidget: {path.widget_id: other}
""")
    before = _bytes(project)
    result = accept_proposals(project, ["widget"], dry_run=False)
    assert result.refused["widget"] == "conflict: bind for deleteWidget path.widget_id already exists"
    assert _bytes(project) == before


def test_unknown_and_review_required_proposals_are_refused_all_or_nothing(tmp_path):
    project = _project(tmp_path, drop_delete=True)
    before = _bytes(project)
    result = accept_proposals(project, ["widget", "nope"], dry_run=False)
    assert "REVIEW_REQUIRED" in result.refused["widget"] and "no such proposal" in result.refused["nope"]
    assert not result.wrote and _bytes(project) == before
    assert accept_proposals(project, [], dry_run=False).error


def test_a_failing_validation_leaves_the_original_byte_identical(tmp_path, monkeypatch):
    project = _project(tmp_path, "# keep me\nresources: {}\n")
    before = _bytes(project)
    real = fixture_review.load_qa_project
    calls = []

    def flaky(path, *args, **kwargs):
        calls.append(path)
        if len(calls) > 1:  # the validation of the merged copy
            raise ConfigValidationError([ConfigError("resources.yaml", "resources.widget", "boom")])
        return real(path, *args, **kwargs)

    monkeypatch.setattr(fixture_review, "load_qa_project", flaky)
    result = accept_proposals(project, ["widget"], dry_run=False)
    assert result.error and "does not validate" in result.error and not result.wrote
    assert _bytes(project) == before
    assert not list(project.glob("resources.yaml.*"))


def test_a_failed_atomic_replace_leaves_the_original_and_no_temp_file(tmp_path, monkeypatch):
    project = _project(tmp_path)
    before = _bytes(project)

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        accept_proposals(project, ["widget"], dry_run=False)
    assert _bytes(project) == before
    assert not list(project.glob("resources.yaml.*"))


def test_nothing_but_acceptance_writes_resources_yaml(tmp_path):
    project = _project(tmp_path)
    before = _bytes(project)
    review_fixtures(project)
    accept_proposals(project, ["widget"], dry_run=True)
    assert _bytes(project) == before
    assert accept_proposals(project, ["widget"], dry_run=False).wrote and _bytes(project) != before


# -- Part 1 (GOVI-generated id) and Part 2 (unreviewed low-confidence draft)
# of the client-settable-id fix must flow through this exact same review
# gate, never a separate/weaker one.


def _write_minimal_project(tmp_path, spec):
    spec_path = tmp_path / "openapi.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    qa_yaml = {
        "spec": "openapi.json",
        "environments": {"local": {"url": "http://127.0.0.1:8000"}},
        "validation_error_status": 400,
    }
    (tmp_path / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")
    (tmp_path / "resources.yaml").write_text("resources: {}\n", encoding="utf-8")
    return tmp_path


def _petstore_shaped_spec():
    return {
        "openapi": "3.0.3",
        "info": {"title": "Pet-shaped", "version": "1"},
        "paths": {
            "/pet": {
                "post": {
                    "operationId": "addPet",
                    "requestBody": {"content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                        "required": ["name"],
                    }}}},
                    "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
                        "type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}},
                    }}}}},
                },
            },
            "/pet/{petId}": {
                "get": {
                    "operationId": "getPetById",
                    "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {
                        "200": {"description": "ok", "content": {"application/json": {"schema": {
                            "type": "object", "properties": {"id": {"type": "integer"}},
                        }}}},
                        "404": {"description": "not found"},
                    },
                },
                "delete": {
                    "operationId": "deletePet",
                    "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"204": {"description": "deleted"}},
                },
            },
        },
    }


def test_review_surfaces_a_vqa_generated_id_proposal_that_can_be_accepted(tmp_path):
    project = _write_minimal_project(tmp_path, _petstore_shaped_spec())
    [pet] = review_fixtures(project).proposals
    # Cleanup and a single 404 are both proven, so the ONLY reason this
    # wouldn't be "high" confidence under the old rules -- a client-settable
    # id -- no longer blocks it: Govi Testing Engine generates and controls that id itself.
    assert pet.confidence == "high"
    assert any("GOVI-GENERATED ID" in w for w in pet.warnings)
    assert not pet.accept_blockers

    result = accept_proposals(project, ["pet"], dry_run=False)
    assert result.wrote
    loaded = load_qa_project(project)
    assert loaded.resources.resources["pet"].generated_id.field == "id"
    assert loaded.resources.resources["pet"].generated_id.kind == "integer"


def _ambiguous_id_spec():
    return {
        "openapi": "3.0.3",
        "info": {"title": "Ambiguous", "version": "1"},
        "paths": {
            "/widgets": {
                "post": {
                    "operationId": "createWidget",
                    "responses": {"201": {"description": "ok", "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {"id": {"type": "integer"}, "widget_id": {"type": "integer"}},
                        "required": ["id", "widget_id"],
                    }}}}},
                },
            },
            "/widgets/{widget_id}": {
                "get": {
                    "operationId": "getWidget",
                    "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "ok"}},
                },
                "delete": {
                    "operationId": "deleteWidget",
                    "parameters": [{"name": "widget_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"204": {"description": "deleted"}},
                },
            },
        },
    }


def test_an_unreviewed_low_confidence_draft_is_refused_by_the_review_gate(tmp_path):
    project = _write_minimal_project(tmp_path, _ambiguous_id_spec())
    [widget] = review_fixtures(project).proposals
    assert widget.confidence == "low"
    assert any("UNREVIEWED" in b for b in widget.accept_blockers)

    result = accept_proposals(project, ["widget"], dry_run=False)
    assert not result.ok and not result.wrote
    assert "UNREVIEWED" in result.refused["widget"]
