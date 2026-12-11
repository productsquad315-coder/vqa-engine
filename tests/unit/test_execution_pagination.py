from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class _Transport:
    def __init__(self, bodies):
        self.bodies = iter(bodies)

    def send(self, method, path, headers, query, json_body):
        return Response(status=200, headers={}, body=next(self.bodies), elapsed_ms=1)


def _result(bodies):
    operation = Operation(
        operation_id="listWidgets", method="GET", path="/widgets", tags=("widgets",),
        responses={"200": ResponseSpec("200")},
    )
    return run_test(
        {"test_id": "listWidgets.pagination", "operation_id": "listWidgets", "rule": "G15", "request": {},
         "metadata": {"kind": "pagination", "pagination": {
             "operation": "listWidgets", "page_parameter": "page", "page_size_parameter": "per_page",
             "page_size": 1, "items_path": "$.items", "item_id_path": "$.id",
         }}},
        ContractModel("", (operation,)), ResourcesConfig(), QAData(), _Transport(bodies), "run", [],
    )


def test_pagination_passes_for_distinct_bounded_adjacent_pages():
    assert _result([{"items": [{"id": "one"}]}, {"items": [{"id": "two"}]}]).status == "Pass"


def test_pagination_fails_when_adjacent_pages_repeat_an_item():
    result = _result([{"items": [{"id": "one"}]}, {"items": [{"id": "one"}]}])
    assert result.status == "Fail"
    assert "repeat item" in result.error
