"""Tests for the side-effect-free preview-run safety analysis."""

from __future__ import annotations

from dataclasses import dataclass
import json

from vqa.preview_run import analyze_preview_run


def test_read_only_plan_needs_no_write_approval_and_is_json_serializable():
    preview = analyze_preview_run([
        {"id": "health", "operation": "healthCheck", "method": "get", "path": "/health"},
        {"id": "headers", "method": "HEAD", "path": "/status"},
    ])

    assert preview.requires_write_approval is False
    assert preview.write_count == 0
    assert [item.method for item in preview.reads] == ["GET", "HEAD"]
    assert json.loads(json.dumps(preview.to_dict()))["counts"]["reads"] == 2


def test_preview_groups_writes_and_exposes_resource_cleanup_and_rate_risk():
    preview = analyze_preview_run([
        {
            "name": "create widget", "operation_id": "createWidget", "method": "POST", "path": "/widgets",
            "created_resource": "widget", "cleanup": {
                "operation": "deleteWidget", "method": "DELETE", "path": "/widgets/{id}"},
        },
        {"id": "update", "method": "PATCH", "path": "/widgets/{id}", "tags": ["rate-limit"]},
        {"id": "delete", "method": "DELETE", "path": "/widgets/{id}", "rate_limit_sensitive": True},
    ])

    assert preview.requires_write_approval is True
    assert list(preview.writes_by_method) == ["DELETE", "PATCH", "POST"]
    assert preview.write_count == 3
    assert preview.created_resources[0].name == "widget"
    assert preview.created_resources[0].cleanup_declared is True
    assert [(item.method, item.path) for item in preview.cleanup_actions] == [("DELETE", "/widgets/{id}")]
    assert [item.check_id for item in preview.rate_limit_sensitive] == ["update", "delete"]


def test_workflow_parts_inherit_check_metadata_and_unknown_method_is_conservative():
    @dataclass
    class Step:
        method: str
        path: str

    @dataclass
    class Workflow:
        name: str
        operation: str
        steps: list[Step]
        cleanup: dict[str, str]
        category: str = "rate_limit"

    preview = analyze_preview_run([
        Workflow(
            name="purchase", operation="placeOrder",
            steps=[Step("GET", "/catalog"), Step("POST", "/orders")],
            cleanup={"method": "DELETE", "path": "/orders/{id}"},
        ),
        {"id": "opaque", "path": "/vendor-command"},
    ])

    assert [item.path for item in preview.reads] == ["/catalog"]
    assert preview.writes_by_method["POST"][0].operation_id == "placeOrder"
    assert "UNKNOWN" in preview.writes_by_method
    assert len(preview.cleanup_actions) == 1
    assert len(preview.rate_limit_sensitive) == 2
    assert preview.requires_write_approval is True


def test_explicit_created_resource_without_cleanup_is_visible_as_safety_gap():
    preview = analyze_preview_run([
        {"id": "invite", "method": "POST", "created_resources": ["invite", "invite"]},
    ])

    assert [(resource.name, resource.cleanup_declared) for resource in preview.created_resources] == [
        ("invite", False),
    ]
