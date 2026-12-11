"""Phase 7 acceptance: findings, not test-row noise."""

from __future__ import annotations

import copy
import json
import random
import re
from pathlib import Path

import pytest
from openpyxl import load_workbook

from vqa.findings import consolidate_findings, findings_to_json, findings_to_markdown, format_findings_summary
from vqa.reporting import build_report, write_report

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "findings" / "petstore_results_sample.json"
SECRET_LOOKING = re.compile(r"(?i)bearer\s|eyJ[\w-]{8,}\.|s3cr3t|invalid-credential-for-testing|password\"?:\s*\"(?!\$TOKEN)")


@pytest.fixture(scope="module")
def petstore_rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["results"]


def _failing(rows):
    return [r for r in rows if r["status"] == "Fail"]


def test_petstore_failures_collapse_to_a_third_or_less_and_every_test_is_linked_once(petstore_rows):
    failing = _failing(petstore_rows)
    findings = consolidate_findings(petstore_rows)

    assert len(failing) == 56
    assert len(findings) <= len(failing) / 3
    linked = [test_id for finding in findings for test_id in finding.test_ids]
    assert sorted(linked) == sorted(r["test_id"] for r in failing)
    assert all(finding.occurrence_count == len(finding.test_ids) for finding in findings)


def test_different_root_causes_on_one_endpoint_stay_separate(petstore_rows):
    pet = [f for f in consolidate_findings(petstore_rows) if f.endpoint == "POST /pet"]

    assert {f.category for f in pet} == {"input validation", "server error", "media type"}
    assert len({f.finding_id for f in pet}) == len(pet)


def test_auth_variants_for_one_endpoint_share_one_finding(petstore_rows):
    auth = [f for f in consolidate_findings(petstore_rows) if f.category == "authentication"]

    assert sorted(f.endpoint for f in auth) == ["GET /pet/{petId}", "GET /store/inventory"]
    assert all(f.occurrence_count == 2 and f.confidence == "needs review" for f in auth)


def test_missing_name_across_many_pets_is_one_contract_drift_finding_with_samples():
    def row(test_id: str, index: int) -> dict:
        reason = f"body[{index}]: 'name' is a required property"
        return {
            "test_id": test_id, "operation_id": "findPets", "rule": "G1", "status": "Fail",
            "cause": "contract mismatch", "expected_status": 200, "actual_status": 200, "error": reason,
            "metadata": {"endpoint": "GET /pet/findByStatus", "expectation_confidence": "declared"},
            "request": {"query": {"status": "available"}},
            "evidence": {"contract": {"passed": False, "reason": reason}, "expectation": {"passed": True}},
        }

    rows = [row(f"t{i}", i * 37) for i in range(300)]
    findings = consolidate_findings(rows)

    assert len(findings) == 1
    finding = findings[0]
    assert finding.category == "contract drift"
    assert finding.occurrence_count == 300
    assert len(finding.representative_evidence) == 3
    assert finding.affected_field == "response.body[].name"


def test_ids_are_stable_across_row_order_and_volatile_numbers(petstore_rows):
    baseline = {f.finding_id: f.occurrence_count for f in consolidate_findings(petstore_rows)}

    shuffled = copy.deepcopy(petstore_rows)
    random.Random(7).shuffle(shuffled)
    for row in shuffled:
        row["elapsed_ms"] = 12345.6
        for key in ("error",):
            if isinstance(row.get(key), str):
                row[key] = row[key].replace("session:", "session:99999")
    rerun = {f.finding_id: f.occurrence_count for f in consolidate_findings(shuffled)}

    assert rerun == baseline


def _row(**overrides) -> dict:
    row = {
        "test_id": "t", "operation_id": "op", "rule": "G1", "status": "Fail", "cause": "contract mismatch",
        "expected_status": 200, "actual_status": 415, "error": "Unknown response http status: 415",
        "metadata": {"endpoint": "POST /pet"},
        "request": {"body": {"a": 1}, "headers": {}, "path": {}, "query": {}},
        "evidence": {
            "contract": {"passed": False, "reason": "Unknown response http status: 415"},
            "expectation": {"passed": False, "reason": "expected status 200, got 415"},
        },
    }
    row.update(overrides)
    return row


def test_inferred_expectation_is_never_confirmed_unless_the_schema_itself_is_violated():
    inferred = _row(metadata={"endpoint": "POST /pet", "expectation_confidence": "inferred"}, actual_status=200,
                    error="expected 400", evidence={"contract": {"passed": False, "reason": "Unknown response http status: 200"},
                                                    "expectation": {"passed": False}})
    unresolved = copy.deepcopy(inferred)
    unresolved["metadata"]["expectation_confidence"] = "unresolved"
    schema = copy.deepcopy(inferred)
    schema["evidence"]["contract"]["reason"] = "body.<root>: 'name' is a required property"

    assert consolidate_findings([inferred])[0].confidence == "probable"
    assert consolidate_findings([unresolved])[0].confidence == "needs review"
    assert consolidate_findings([schema])[0].confidence == "confirmed"


def test_declared_expectation_failure_is_confirmed():
    row = _row(metadata={"endpoint": "GET /x", "expectation_confidence": "declared"}, actual_status=200,
               evidence={"expectation": {"passed": False}}, rule="G6", cause="API behavior")
    assert consolidate_findings([row])[0].confidence == "confirmed"


def test_reproduction_is_runnable_and_secret_free():
    row = _row(
        test_id="a",
        metadata={"endpoint": "POST /pet/{petId}"},
        request={
            "path": {"petId": 42},
            "query": {"api_key": "s3cr3t-value", "q": "a b"},
            "headers": {"Authorization": "Bearer abc.def", "Content-Type": "application/json", "X-Other": "***REDACTED***"},
            "body": {"name": "rex", "password": "***REDACTED***", "note": "Bearer zzz"},
        },
    )
    finding = consolidate_findings([row])[0]
    repro = finding.reproduction
    dumped = json.dumps(finding.to_dict())

    assert repro["method"] == "POST" and repro["path"] == "/pet/42"
    assert repro["curl"].startswith('curl -sS -X POST "$BASE_URL/pet/42?')
    assert "-H \"Authorization: $TOKEN\"" in repro["curl"]
    assert "Content-Type: application/json" in repro["curl"]
    assert "--data" in repro["curl"]
    assert "s3cr3t" not in dumped and "Bearer" not in dumped and "REDACTED" not in dumped.replace("redacted", "")
    assert "Credentials were redacted" in repro["note"]
    assert finding.smallest_example["test_id"] == "a"


def test_smallest_example_is_the_fewest_request_bytes_and_new_fields_do_not_change_the_id():
    small = _row(test_id="small", request={"body": {}})
    big = _row(test_id="big", request={"body": {"x": "y" * 200}})
    finding = consolidate_findings([big, small])[0]
    alone = consolidate_findings([small])[0]

    assert finding.smallest_example["test_id"] == "small"
    assert finding.finding_id == alone.finding_id
    assert finding.affected_tests == {"Fail": 2}
    assert finding.recommended_owner == "API/backend"
    assert finding.impact and finding.impact.endswith(".")
    assert json.loads(findings_to_json([finding]))["schema_version"] == 2
    assert "curl" in findings_to_markdown([finding])


def test_blocked_rows_are_test_config_issues_with_qa_owner():
    row = _row(status="Blocked", cause="configuration", actual_status=None, error="no fixture")
    finding = consolidate_findings([row], include_blocked=True)[0]
    assert finding.confidence == "test/config issue"
    assert finding.recommended_owner == "QA/test data"


def test_summary_is_findings_first_ordered_bounded_and_ascii(petstore_rows):
    findings = consolidate_findings(petstore_rows)
    text = format_findings_summary(findings, {"Fail": 56, "Blocked": 3, "Pass": 2})
    lines = text.splitlines()

    assert lines[0].startswith(f"Findings: {len(findings)} (")
    assert lines[-1] == "Raw tests: 61 total (3 blocked, 56 fail, 2 pass)"
    assert len(lines) == 1 + 10 + 1 + 1
    assert lines[11] == f"  ... and {len(findings) - 10} more, see findings.md"
    ranks = [ln.split("]")[0].strip(" [") for ln in lines[1:11]]
    order = ["confirmed", "probable", "needs review", "test/config issue"]
    assert [order.index(r) for r in ranks] == sorted(order.index(r) for r in ranks)
    text.encode("ascii")
    assert format_findings_summary([], {}) == "Findings: 0"


def test_excel_report_leads_with_findings_and_links_every_test(petstore_rows, tmp_path):
    findings = consolidate_findings(petstore_rows)
    out = tmp_path / "r.xlsx"
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"results": petstore_rows}), encoding="utf-8")
    write_report(path, out)
    wb = load_workbook(out)

    assert wb.sheetnames[:3] == ["Dashboard", "Findings", "Test Cases"]
    sheet = wb["Findings"]
    header = [c.value for c in sheet[1]]
    assert header == ["Finding ID", "Title", "Confidence", "Category", "Endpoint", "Occurrences",
                      "Impact", "Owner", "Reproduction", "Linked Test IDs"]
    body = [[c.value for c in row] for row in sheet.iter_rows(min_row=2)]
    assert sorted(r[0] for r in body) == sorted(f.finding_id for f in findings)
    assert sum(r[5] for r in body) == 56

    dash = [(r[0].value, r[1].value) for r in wb["Dashboard"].iter_rows(min_row=3)]
    labels = [label for label, _ in dash if label]
    assert labels.index("Total findings") < labels.index("Total test cases")

    cases = wb["Test Cases"]
    assert cases.cell(row=1, column=11).value == "Finding ID"
    by_test = {tid: f.finding_id for f in findings for tid in f.test_ids}
    linked = {row[0].value: row[10].value for row in cases.iter_rows(min_row=2)}
    for test_id, finding_id in by_test.items():
        assert linked[test_id] == finding_id
    assert all(not v for tid, v in linked.items() if tid not in by_test)

    everything = "\n".join(str(c.value) for ws in (sheet, wb["Dashboard"]) for row in ws.iter_rows() for c in row if c.value)
    assert not SECRET_LOOKING.search(everything)
    assert "$BASE_URL" in everything


def test_build_report_accepts_explicit_findings_and_old_signature(petstore_rows):
    assert "Findings" in build_report(petstore_rows).sheetnames
    wb = build_report(petstore_rows, findings=[])
    assert wb["Findings"]["A2"].value.startswith("No findings")
