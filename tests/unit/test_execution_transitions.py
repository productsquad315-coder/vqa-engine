from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class Transport:
    def __init__(self, responses):
        self.responses = iter(responses)

    def send(self, *args, **kwargs):
        return next(self.responses)


def _contract():
    return ContractModel(
        "",
        (
            Operation("createWidget", "POST", "/widgets", responses={"201": ResponseSpec("201")}),
            Operation("patchWidget", "PATCH", "/widgets/{widget_id}", responses={"200": ResponseSpec("200"), "409": ResponseSpec("409")}),
            Operation("getWidget", "GET", "/widgets/{widget_id}", responses={"200": ResponseSpec("200")}),
            Operation("deleteWidget", "DELETE", "/widgets/{widget_id}", responses={"204": ResponseSpec("204")}),
        ),
    )


def _resources():
    return ResourcesConfig.model_validate(
        {
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            },
            "transitions": [
                {
                    "resource": "widget",
                    "allowed": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "activate"}},
                    "forbidden": {"operation": "patchWidget", "path": {"widget_id": "{id}"}, "body": {"action": "activate"}},
                    "forbidden_status": 409,
                    "final_expect": {"status": 200, "body": {"status": "active"}},
                }
            ],
        }
    )


def test_transition_checks_allowed_forbidden_and_final_state_then_cleans_up():
    responses = [
        Response(201, {}, {"widget_id": "w_1", "status": "draft"}, 1),
        Response(200, {}, {"widget_id": "w_1", "status": "active"}, 1),
        Response(409, {}, {"error_code": "ALREADY_ACTIVE"}, 1),
        Response(200, {}, {"widget_id": "w_1", "status": "active"}, 1),
        Response(204, {}, None, 1),
    ]
    result = run_test(
        {"test_id": "widget.transition_0", "operation_id": "patchWidget", "rule": "G19", "request": {}, "metadata": {"kind": "transition", "index": 0}},
        _contract(), _resources(), QAData(), Transport(responses), "run", [],
    )
    assert result.status == "Pass", result.error
    assert result.metadata["cleanup_succeeded"] is True
    assert [step["name"] for step in result.metadata["steps"]] == [
        "create", "allowed", "forbidden", "final_read", "cleanup"
    ]
    assert result.evidence["cleanup"] == {"passed": True, "direct_state_verified": False}


def test_transition_fails_when_forbidden_action_unexpectedly_succeeds():
    responses = [
        Response(201, {}, {"widget_id": "w_1"}, 1),
        Response(200, {}, {"status": "active"}, 1),
        Response(200, {}, {"status": "active"}, 1),
        Response(204, {}, None, 1),
    ]
    result = run_test(
        {"test_id": "widget.transition_0", "operation_id": "patchWidget", "rule": "G19", "request": {}, "metadata": {"kind": "transition", "index": 0}},
        _contract(), _resources(), QAData(), Transport(responses), "run", [],
    )
    assert result.status == "Fail"
    assert "expected 409" in result.error
