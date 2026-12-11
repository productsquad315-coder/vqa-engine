from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
from vqa.execution.runner import run_test
from vqa.execution.transport import Response


class _Transport:
    def __init__(self, bodies):
        self.bodies = iter(bodies)

    def send(self, method, path, headers, query, json_body):
        return Response(status=202 if method == "POST" else 200, headers={}, body=next(self.bodies), elapsed_ms=1)


def _result(poll_bodies, attempts=3):
    start = Operation("startExport", "POST", "/exports", responses={"202": ResponseSpec("202")})
    poll = Operation("getExport", "GET", "/exports/{job_id}", responses={"200": ResponseSpec("200")})
    definition = {
        "start_operation": "startExport", "job_id_path": "$.job_id",
        "poll": {"operation": "getExport", "path": {"job_id": "{id}"}},
        "status_path": "$.status", "success_statuses": ["completed"],
        "failure_statuses": ["failed"], "max_attempts": attempts, "poll_interval_ms": 0,
    }
    return run_test(
        {"test_id": "startExport.async_job", "operation_id": "startExport", "rule": "G16", "request": {},
         "metadata": {"kind": "async_job", "async_job": definition}},
        ContractModel("", (start, poll)), ResourcesConfig(), QAData(),
        _Transport([{"job_id": "job_1"}, *poll_bodies]), "run", [],
    )


def test_async_job_passes_only_after_a_terminal_success_state():
    result = _result([{"status": "queued"}, {"status": "completed"}])
    assert result.status == "Pass"
    assert len(result.metadata["polls"]) == 3  # start plus two status polls


def test_async_job_fails_for_a_terminal_failure_state():
    result = _result([{"status": "failed"}])
    assert result.status == "Fail"
    assert "failure state 'failed'" in result.error


def test_async_job_fails_when_it_never_reaches_a_terminal_state():
    result = _result([{"status": "queued"}, {"status": "running"}], attempts=2)
    assert result.status == "Fail"
    assert "did not reach a terminal state after 2" in result.error


def test_async_job_resolves_a_bind_based_fixture_in_the_start_operation_path():
    """Regression: a start_operation whose path identifies an already-existing
    resource (e.g. `POST /widgets/{widget_id}/export`, bound via
    resources.yaml's `bind: path.widget_id: widget` -- the same convention
    every other rule uses) used to come back Blocked with "unresolved
    fixture placeholder" because the async-job runner built its start
    request straight from `build_baseline` + `_finalize_request` instead of
    through `FixtureBuilder.resolve_request` (the way G8 idempotency and G7
    cross-tenant already do). `_finalize_request` sends the literal string
    "<fixture:widget>" placeholder back as a block instead of ever actually
    building the widget. Found exercising G16 against a real, bind-based
    live project (fake Widget API) -- no prior unit test used a
    start_operation with a path parameter at all."""
    start = Operation(
        "startExport", "POST", "/widgets/{widget_id}/export",
        parameters=(Parameter(name="widget_id", location="path", required=True, schema={"type": "string"}),),
        responses={"202": ResponseSpec("202")},
    )
    create = Operation("createWidget", "POST", "/widgets", responses={"201": ResponseSpec("201")})
    delete = Operation(
        "deleteWidget", "DELETE", "/widgets/{widget_id}",
        parameters=(Parameter(name="widget_id", location="path", required=True, schema={"type": "string"}),),
        responses={"204": ResponseSpec("204")},
    )
    poll = Operation("getExport", "GET", "/exports/{job_id}", responses={"200": ResponseSpec("200")})

    resources = ResourcesConfig.model_validate({
        "resources": {
            "widget": {
                "created_by": ["createWidget"],
                "id": "$.widget_id",
                "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
            }
        },
        "fixtures": {"widget": ["createWidget"]},
        "bind": {"path.widget_id": "widget"},
    })

    class _PathAwareTransport:
        def __init__(self, bodies):
            self.bodies = iter(bodies)

        def send(self, method, path, headers, query, json_body):
            if path == "/widgets":
                return Response(status=201, headers={}, body=next(self.bodies), elapsed_ms=1)
            if method == "DELETE":
                return Response(status=204, headers={}, body=None, elapsed_ms=1)
            if method == "POST":
                return Response(status=202, headers={}, body=next(self.bodies), elapsed_ms=1)
            return Response(status=200, headers={}, body=next(self.bodies), elapsed_ms=1)

    definition = {
        "start_operation": "startExport", "job_id_path": "$.job_id",
        "poll": {"operation": "getExport", "path": {"job_id": "{id}"}},
        "status_path": "$.status", "success_statuses": ["completed"],
        "failure_statuses": ["failed"], "max_attempts": 3, "poll_interval_ms": 0,
    }
    result = run_test(
        {"test_id": "startExport.async_job", "operation_id": "startExport", "rule": "G16", "request": {},
         "metadata": {"kind": "async_job", "async_job": definition}},
        ContractModel("", (start, create, delete, poll)), resources, QAData(),
        _PathAwareTransport([{"widget_id": "w_1"}, {"job_id": "job_1"}, {"status": "completed"}]), "run", [],
    )
    assert result.status == "Pass", result.error
    assert result.request["path"] == {"widget_id": "w_1"}
