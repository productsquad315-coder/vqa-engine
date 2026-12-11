from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class Transport:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def send(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.response


def _test():
    return {
        "test_id": "getWidget.method_enforcement.post",
        "operation_id": "getWidget",
        "rule": "G20",
        "request": {},
        "metadata": {"kind": "method_enforcement", "method_enforcement": {"operation": "getWidget", "method": "POST"}},
    }


def test_method_enforcement_passes_and_never_sends_a_body():
    operation = Operation("getWidget", "GET", "/widgets", responses={"200": ResponseSpec("200")})
    transport = Transport(Response(405, {}, {"detail": "Method Not Allowed"}, 1))

    result = run_test(_test(), ContractModel("", (operation,)), ResourcesConfig(), QAData(), transport, "run", [])

    assert result.status == "Pass"
    assert transport.calls == [(("POST", "/widgets"), {"headers": {}, "query": {}})]


def test_method_enforcement_reports_an_allowed_method_as_a_failure():
    operation = Operation("getWidget", "GET", "/widgets", responses={"200": ResponseSpec("200")})
    result = run_test(_test(), ContractModel("", (operation,)), ResourcesConfig(), QAData(), Transport(Response(200, {}, {}, 1)), "run", [])

    assert result.status == "Fail"
    assert "undeclared POST returned HTTP 200" in result.error
