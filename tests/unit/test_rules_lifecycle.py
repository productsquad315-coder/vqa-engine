from vqa.config import ResourcesConfig
from vqa.rules.lifecycle import generate


def test_generates_one_lifecycle_check_for_each_opted_in_resource():
    resources = ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                    "lifecycle": {},
                }
            }
        }
    )

    result = generate(resources)

    assert [test.test_id for test in result.tests] == ["widget.lifecycle"]
    assert result.tests[0].rule == "G14"
    assert result.tests[0].metadata == {"kind": "lifecycle", "resource_name": "widget"}


def test_lifecycle_requires_a_read_definition():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="lifecycle requires `read`"):
        ResourcesConfig.model_validate(
            {"resources": {"widget": {
                "created_by": ["createWidget"], "id": "$.widget_id",
                "cleanup": {"operation": "deleteWidget"}, "lifecycle": {},
            }}}
        )
