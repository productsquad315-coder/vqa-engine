"""Planner behavior driven by the Swagger 2 conversion report and synthesized uploads."""

import json

import pytest
import yaml

from vqa.config import load_qa_project
from vqa.contract.swagger2 import convert_swagger2_with_report
from vqa.plan import build_plan


def _project(tmp_path, swagger):
    converted, report = convert_swagger2_with_report(swagger)
    (tmp_path / "openapi.json").write_text(json.dumps(converted), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(yaml.safe_dump({
        "spec": "openapi.json",
        "environments": {"local": {"url": "http://127.0.0.1:1"}},
        "validation_error_status": 400,
    }), encoding="utf-8")
    return load_qa_project(tmp_path), report


def _swagger(**paths):
    return {"swagger": "2.0", "info": {"title": "t", "version": "1"}, "paths": paths}


def test_an_operation_whose_conversion_lost_required_semantics_is_blocked_with_the_reason(tmp_path):
    project, report = _project(tmp_path, _swagger(**{
        "/lost/{ids}": {"get": {
            "operationId": "lostOp",
            "parameters": [{"name": "ids", "in": "path", "required": True, "type": "array",
                            "items": {"type": "string"}, "collectionFormat": "multi"}],
            "responses": {"200": {"description": "ok"}},
        }},
        "/fine": {"get": {"operationId": "fineOp", "responses": {"200": {"description": "ok"}}}},
    }))

    assert report.has_blocking
    plan = build_plan(project, "local", enforce_coverage=False)
    lost = [t for t in plan.tests if t.operation_id == "lostOp"]
    fine = [t for t in plan.tests if t.operation_id == "fineOp"]

    assert lost and all(t.blocked for t in lost)
    assert all("conversion lost required semantics" in t.blocked_reason for t in lost)
    assert all("conversion_block" in t.metadata for t in lost)
    assert fine and not any(t.blocked for t in fine)


def test_a_synthesized_upload_is_flagged_on_the_happy_path_only(tmp_path):
    project, _ = _project(tmp_path, {
        "swagger": "2.0", "info": {"title": "t", "version": "1"},
        "consumes": ["multipart/form-data"],
        "paths": {"/upload": {"post": {
            "operationId": "upload",
            "parameters": [{"name": "file", "in": "formData", "type": "file", "required": False}],
            "responses": {"200": {"description": "ok"}},
        }}},
    })

    plan = build_plan(project, "local", enforce_coverage=False)
    happy = next(t for t in plan.tests if t.test_id == "upload.happy")

    assert happy.metadata.get("synthesized_upload") is True
    assert not any(
        t.metadata.get("synthesized_upload") for t in plan.tests if t.test_id != "upload.happy"
    )
