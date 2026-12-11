from vqa.config import ResourcesConfig
from vqa.contract.model import Operation, ResponseSpec
from vqa.execution.fixtures import ResourceLedger
from vqa.execution.runner import _record_own_creation
from vqa.execution.transport import Response


def test_successful_create_without_cleanup_id_is_never_silently_ignored():
    resources = ResourcesConfig.model_validate({
        "resources": {
            "pet": {
                "created_by": ["addPet"],
                "id": "$.id",
                "cleanup": {"operation": "deletePet", "path": {"petId": "{id}"}},
            }
        }
    })
    operation = Operation(
        operation_id="addPet", method="POST", path="/pet",
        responses={"200": ResponseSpec("200")},
    )
    ledger = ResourceLedger()
    errors = _record_own_creation(
        ledger,
        Response(status=200, headers={}, body={"name": "created but id missing"}, elapsed_ms=1),
        operation,
        resources,
    )
    assert not ledger.entries
    assert len(errors) == 1
    assert "did not expose cleanup id" in errors[0]
