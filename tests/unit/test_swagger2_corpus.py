"""Independent Swagger 2.0 contracts (tests/fixtures/swagger2_corpus) must
convert with a report: no crash, deterministic, every operation reported, the
result loads, and every non-blocked operation's baseline is valid."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vqa.baseline import QAData, build_baseline
from vqa.baseline.validity import validate_positive_request
from vqa.config import ResourcesConfig
from vqa.contract import (
    convert_swagger2_with_report,
    format_conversion_report,
    load_contract,
    operation_conversion_block_reason,
    write_conversion_report,
)

CORPUS = Path(__file__).parent.parent / "fixtures" / "swagger2_corpus"
FILES = sorted(CORPUS.glob("*.json"))
HTTP = {"get", "put", "post", "delete", "options", "head", "patch"}

# Operations the corpus deliberately makes unexecutable, and why.
EXPECTED_BLOCKED = {
    "auth_schemes": {"GET /f"},
    "blocked_and_lossy": {"POST /mixed", "POST /two-bodies"},
    "legacy_collection_formats": {"GET /blocked/header-multi"},
}


def test_the_corpus_has_at_least_six_independent_contracts():
    assert len(FILES) >= 6


@pytest.mark.parametrize("path", FILES, ids=[f.stem for f in FILES])
def test_corpus_contract_converts_with_a_deterministic_report_and_loads(path, tmp_path):
    source = json.loads(path.read_text(encoding="utf-8"))
    converted, report = convert_swagger2_with_report(source)
    again, report_again = convert_swagger2_with_report(source)
    assert json.dumps(converted, sort_keys=True) == json.dumps(again, sort_keys=True)
    assert report.to_dict() == report_again.to_dict()

    source_operations = {
        f"{method.upper()} {route}"
        for route, item in source["paths"].items() for method in item if method in HTTP
    }
    assert set(report.operations) == source_operations
    for route, item in converted["paths"].items():
        for method, operation in item.items():
            if method in HTTP:
                assert set(operation["x-vqa-conversion"]) == {"blocking", "lost"}
    assert set(report.blocked_operations) == EXPECTED_BLOCKED.get(path.stem, set())
    assert report.to_dict()["summary"]["operations"] == len(source_operations)

    sidecar = tmp_path / "report.json"
    write_conversion_report(report, sidecar)
    assert json.loads(sidecar.read_text(encoding="utf-8")) == report.to_dict()
    assert "operation(s)" in format_conversion_report(report)

    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(converted), encoding="utf-8")
    contract = load_contract(spec)  # the converted draft is a valid, loadable OpenAPI 3 document
    assert len(contract.operations) == len(source_operations)

    blocked_ids = {op.operation_id for op in contract.operations if op.conversion_blocking}
    assert len(blocked_ids) == len(report.blocked_operations)
    for operation in contract.operations:
        assert (operation_conversion_block_reason(operation) is not None) == bool(operation.conversion_blocking)
        if operation.conversion_blocking:
            continue
        common = {
            operation.operation_id: {
                f"path.{p.name}": {"integer": 1, "array": ["x", "y"]}.get(p.schema.get("type"), "x")
                for p in operation.path_parameters
            }
        }
        baseline = build_baseline(operation, QAData(common=common), ResourcesConfig())
        assert not baseline.blocked, (operation.operation_id, baseline.blocked_reasons)
        request = {"path": baseline.path, "query": baseline.query, "headers": baseline.headers, "body": baseline.body}
        assert validate_positive_request(operation, request) == [], operation.operation_id


def test_the_corpus_report_names_what_the_lossy_contract_loses():
    source = json.loads((CORPUS / "blocked_and_lossy.json").read_text(encoding="utf-8"))
    _, report = convert_swagger2_with_report(source)
    lost = {(e.operation, e.location) for e in report.entries if e.kind == "lost"}
    assert (None, "document.x-internal") in lost
    assert ("GET /animals", "operation.x-codegen-request-body-name") in lost
    assert ("GET /animals", "operation.schemes") in lost
    assert ("GET /animals", "parameter query.kind.x-internal-note") in lost
    assert (None, "definitions.Animal.properties.owner") in lost  # x-nullable beside $ref
    approximated = {e.location for e in report.entries if e.kind == "approximated"}
    assert "document.definitions.Animal" in approximated  # string discriminator
