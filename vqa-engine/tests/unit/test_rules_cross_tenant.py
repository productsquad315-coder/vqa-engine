"""G7 -- cross-tenant isolation rule generation (plan time only -- this
produces the "recipe", not the actual live comparison; see
execution/runner.py's _run_cross_tenant_case for that)."""

from vqa.config import ResourcesConfig
from vqa.rules import cross_tenant


def _resources(**overrides) -> ResourcesConfig:
    base = {
        "resources": {
            "widget": {
                "created_by": ["createWidget"],
                "id": "$.widget_id",
                "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
            }
        },
        "fixtures": {"widget": ["createWidget"]},
    }
    base["resources"]["widget"].update(overrides)
    return ResourcesConfig.model_validate(base)


def test_no_tenant_scoped_resources_generates_nothing():
    resources = _resources()  # tenant_scoped defaults to False
    result = cross_tenant.generate(resources)
    assert result.tests == []
    assert result.skips == []


def test_tenant_scoped_resource_with_matching_fixture_generates_one_test():
    resources = _resources(
        tenant_scoped=True, read={"operation": "getWidget", "path": {"widget_id": "{id}"}}
    )
    result = cross_tenant.generate(resources)
    assert len(result.tests) == 1
    test = result.tests[0]
    assert test.test_id == "widget.cross_tenant_isolation"
    assert test.rule == "G7"
    assert test.operation_id == "getWidget"
    assert test.metadata == {"kind": "cross_tenant", "resource_name": "widget"}


def test_tenant_scoped_resource_without_a_matching_fixture_is_skipped_not_silently_dropped():
    resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    "tenant_scoped": True,
                    "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                }
            },
            "fixtures": {},  # no fixture named "widget"
        }
    )
    result = cross_tenant.generate(resources)
    assert result.tests == []
    assert len(result.skips) == 1
    assert result.skips[0].rule == "G7"
    assert "widget" in result.skips[0].reason
