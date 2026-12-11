from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class Transport:
    def __init__(self, bodies): self.bodies = iter(bodies)
    def send(self, *args, **kwargs): return Response(200, {}, next(self.bodies), 1)


def result(bodies):
    op = Operation("list", "GET", "/items", responses={"200": ResponseSpec("200")})
    return run_test({"test_id":"list.collection_invariants","operation_id":"list","rule":"G18","request":{},"metadata":{"kind":"collection_invariants","collection":{"operation":"list","items_path":"$.items","item_id_path":"$.id","filter_field_path":"$.status","filter_value":"active","sort_field_path":"$.rank","sort_direction":"asc"}}}, ContractModel("",(op,)),ResourcesConfig(),QAData(),Transport(bodies),"run",[])


def test_collection_invariants_pass_for_stable_filtered_sorted_results():
    items = {"items":[{"id":"a","status":"active","rank":1},{"id":"b","status":"active","rank":2}]}
    assert result([items, items]).status == "Pass"


def test_collection_invariants_detect_unstable_repeat_result():
    assert "unstable" in result([{"items":[{"id":"a","status":"active","rank":1}]},{"items":[{"id":"b","status":"active","rank":1}]}]).error
