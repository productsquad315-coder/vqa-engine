"""Part 1 of the client-settable-id fix: when a resource's create operation
accepts an id-shaped field from the CLIENT (e.g. Petstore's `Pet.id`),
`resources.yaml` can mark it `generated_id`, and `FixtureBuilder` itself then
generates a fresh, obviously-test value, injects it into the create
request, and uses that EXACT value for the resource's id -- no response
read-back required, so there is no more ambiguity about whether a later GET
is reading back what this create just made."""

import http.server
import json
import threading

import pytest

from vqa.baseline.qa_data import QAData
from vqa.config import ResourcesConfig
from vqa.contract import ContractModel, Operation, Parameter, ResponseSpec
from vqa.execution.fixtures import FixtureBuilder, ResourceLedger, generate_test_id_value
from vqa.execution.transport import Transport


def test_generate_test_id_value_integer_is_in_a_reserved_obviously_fake_range():
    a, b = generate_test_id_value("integer"), generate_test_id_value("integer")
    assert isinstance(a, int) and isinstance(b, int)
    assert a >= 900_000_000_000 and b >= 900_000_000_000
    assert a != b  # fresh every call -- never a fixed/reused constant


def test_generate_test_id_value_uuid_has_a_recognizable_test_prefix():
    a, b = generate_test_id_value("uuid"), generate_test_id_value("uuid")
    assert isinstance(a, str) and a.startswith("vqa-test-")
    assert isinstance(b, str) and b.startswith("vqa-test-")
    assert a != b


class _Recorder(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).seen.append(("POST", self.path, body))
        # Deliberately never echoes an id back: proves the generated value,
        # not a response read-back, is what makes this resource's id.
        raw = json.dumps({"status": "created"}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_DELETE(self):
        type(self).seen.append(("DELETE", self.path, None))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture()
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Recorder.seen = []
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


CREATE = Operation(
    "createPet", "POST", "/pet",
    request_body_schema={"type": "object", "properties": {"id": {"type": "integer"}}},
    request_body_content_type="application/json",
    responses={"201": ResponseSpec("201", "application/json", {"type": "object"})},
)
DELETE = Operation(
    "deletePet", "DELETE", "/pet/{petId}",
    parameters=(Parameter("petId", "path", True, {"type": "integer"}),),
    responses={"204": ResponseSpec("204")},
)


def _resources(**overrides):
    resource = {
        "created_by": ["createPet"],
        "id": "$.id",
        "generated_id": {"field": "id", "kind": "integer"},
        "cleanup": {"operation": "deletePet", "path": {"petId": "{id}"}},
        **overrides,
    }
    return ResourcesConfig.model_validate({
        "resources": {"pet": resource},
        "fixtures": {
            "pet": ["createPet"],
            "pet_lifecycle": ["createPet", {"operation": "deletePet", "path": {"petId": "<fixture:pet>"}}],
        },
    })


def test_builder_generates_and_captures_the_id_without_any_response_echo(server):
    contract = ContractModel("pet.yaml", (CREATE, DELETE))
    resources = _resources()
    with Transport(server) as transport:
        result = FixtureBuilder(transport, contract, resources, QAData(), ResourceLedger()).build("pet")

    assert isinstance(result.resource_id, int) and result.resource_id >= 900_000_000_000
    method, path, body = _Recorder.seen[0]
    assert (method, path) == ("POST", "/pet")
    assert body == {"id": result.resource_id}  # generated value landed in the create request body


def test_a_later_step_in_the_same_build_reuses_the_exact_generated_value(server):
    """The read/cleanup step must bind to the SAME id the create step just
    generated, not a fresh one -- the whole point of `generated_id`."""
    contract = ContractModel("pet.yaml", (CREATE, DELETE))
    resources = _resources()
    with Transport(server) as transport:
        FixtureBuilder(transport, contract, resources, QAData(), ResourceLedger()).build("pet_lifecycle")

    create_call, delete_call = _Recorder.seen
    generated_id = create_call[2]["id"]
    assert delete_call[0] == "DELETE"
    assert delete_call[1] == f"/pet/{generated_id}"


def test_the_ledger_records_the_generated_value_for_cleanup(server):
    contract = ContractModel("pet.yaml", (CREATE, DELETE))
    resources = _resources()
    ledger = ResourceLedger()
    with Transport(server) as transport:
        result = FixtureBuilder(transport, contract, resources, QAData(), ledger).build("pet")

    assert len(ledger.entries) == 1
    entry = ledger.entries[0]
    assert entry.operation_id == "createPet"
    assert entry.resource_name == "pet"
    assert entry.resource_id == result.resource_id


def test_every_build_generates_a_fresh_value(server):
    contract = ContractModel("pet.yaml", (CREATE, DELETE))
    resources = _resources()
    with Transport(server) as transport:
        builder = FixtureBuilder(transport, contract, resources, QAData(), ResourceLedger())
        first = builder.build("pet").resource_id
        second = builder.build("pet").resource_id
    assert first != second
