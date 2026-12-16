import json

import pytest

from vqa.findings import (
    consolidate_findings,
    export_findings_json,
    export_findings_markdown,
    findings_to_json,
    findings_to_markdown,
)


def _failure(
    test_id: str,
    *,
    endpoint: str = "GET /pets",
    field: str | None = "query.status",
    variant: str | None = None,
    rule: str = "G6",
    cause: str = "API behavior",
    expected: int | None = 400,
    actual: int | None = 200,
    trusted: bool | None = True,
    error: str = "expected status 400, got 200",
    evidence: dict | None = None,
    status: str = "Fail",
) -> dict:
    metadata = {"endpoint": endpoint}
    if field is not None:
        metadata["field"] = field
    if variant is not None:
        metadata["variant"] = variant
    if trusted is not None:
        metadata["expectation_trusted"] = trusted
    return {
        "test_id": test_id,
        "operation_id": "findPets",
        "rule": rule,
        "status": status,
        "cause": cause,
        "expected_status": expected,
        "actual_status": actual,
        "error": error,
        "metadata": metadata,
        "request": {"query": {"status": "bad"}},
        "response": {"status": actual, "body": {"ok": True}},
        "evidence": evidence
        or {
            "request_validity": {"passed": True, "errors": []},
            "expectation": {"passed": False, "reason": error},
            "contract": {"passed": True, "reason": None},
            "cleanup": {"passed": True, "errors": []},
        },
    }


def test_equivalent_failures_cluster_with_sorted_links_and_stable_id():
    first = _failure("pets.invalid.status.wrong_type", variant="wrong_type")
    second = _failure("pets.invalid.status.invalid_enum", variant="invalid_enum")

    forward = consolidate_findings({"results": [first, second]})
    reversed_order = consolidate_findings([second, first])

    assert forward == reversed_order
    assert len(forward) == 1
    finding = forward[0]
    assert finding.finding_id.startswith("GOVI-")
    assert len(finding.finding_id) == 21
    assert finding.category == "input validation"
    assert finding.confidence == "confirmed"
    assert finding.occurrence_count == 2
    assert finding.test_ids == (
        "pets.invalid.status.invalid_enum",
        "pets.invalid.status.wrong_type",
    )


def test_identity_is_stable_across_volatile_evidence_and_rerun_test_order():
    old = _failure("old-id", error="expected status 400, got 200")
    new = _failure("new-id", error="expected status 400, got 200")
    old["elapsed_ms"] = 1.25
    new["elapsed_ms"] = 998.0
    old["response"]["headers"] = {"date": "yesterday", "x-request-id": "abc"}
    new["response"]["headers"] = {"date": "today", "x-request-id": "xyz"}

    assert consolidate_findings([old])[0].finding_id == consolidate_findings([new])[0].finding_id


def test_same_root_cause_across_fields_is_one_finding_but_other_causes_stay_separate():
    missing_name = _failure("missing-name", field="body.name", rule="G3", variant="omitted")
    missing_tags = _failure("missing-tags", field="body.tags", rule="G3", variant="omitted")
    server_error = _failure("name-500", field="body.name", variant="wrong_type", actual=500)
    other_endpoint = _failure("orders-name", endpoint="POST /orders", field="body.name")

    findings = consolidate_findings([missing_name, missing_tags, server_error, other_endpoint])

    assert len(findings) == 3
    accepted = next(f for f in findings if f.endpoint == "GET /pets" and f.category == "input validation")
    assert accepted.occurrence_count == 2
    assert accepted.affected_fields == ("body.name", "body.tags")
    assert len({item.finding_id for item in findings}) == 3


def test_response_array_indexes_collapse_into_one_contract_drift_finding():
    def schema_failure(test_id: str, index: int) -> dict:
        reason = f"body.{index}: 'name' is a required property"
        return _failure(
            test_id,
            field=None,
            rule="G1",
            cause="contract mismatch",
            expected=200,
            actual=200,
            error=reason,
            evidence={
                "contract": {"passed": False, "reason": reason},
                "expectation": {"passed": True, "reason": None},
                "request_validity": {"passed": True, "errors": []},
                "cleanup": {"passed": True, "errors": []},
            },
        )

    findings = consolidate_findings([schema_failure("a", 12), schema_failure("b", 987)])

    assert len(findings) == 1
    assert findings[0].category == "contract drift"
    assert findings[0].affected_field == "response.body[].name"
    assert findings[0].occurrence_count == 2
    assert findings[0].confidence == "confirmed"


def test_auth_variants_share_one_needs_review_finding():
    no_auth = _failure(
        "pet.auth.no_auth", rule="G13", field=None, variant="no_auth", trusted=False, cause="needs review"
    )
    invalid_auth = _failure(
        "pet.auth.invalid_auth",
        rule="G13",
        field=None,
        variant="invalid_auth",
        trusted=False,
        cause="needs review",
    )

    findings = consolidate_findings([no_auth, invalid_auth])

    assert len(findings) == 1
    assert findings[0].affected_field == "authentication"
    assert findings[0].category == "authentication"
    assert findings[0].confidence == "needs review"
    assert findings[0].occurrence_count == 2


def test_cleanup_failure_has_resource_integrity_category_and_precedence():
    result = _failure(
        "pet.cleanup",
        cause="cleanup",
        evidence={
            "contract": {"passed": False, "reason": "unknown status"},
            "cleanup": {"passed": False, "errors": ["DELETE /pet/42 returned 500"]},
        },
    )

    finding = consolidate_findings([result])[0]

    assert finding.failure_layer == "cleanup"
    assert finding.category == "resource integrity"
    assert finding.confidence == "confirmed"


def test_passes_and_blocked_rows_are_handled_by_explicit_policy():
    passed = _failure("pass", status="Pass")
    blocked = _failure("blocked", status="Blocked", cause="configuration", actual=None)

    assert consolidate_findings([passed, blocked]) == []
    finding = consolidate_findings([passed, blocked], include_blocked=True)[0]
    assert finding.category == "test/configuration"
    assert finding.confidence == "test/config issue"


def test_representative_evidence_is_bounded_and_deterministically_smallest():
    rows = [_failure(f"case-{index}") for index in range(5)]
    rows[0]["response"]["body"] = "x" * 1000

    finding = consolidate_findings(reversed(rows), evidence_limit=2)[0]

    assert len(finding.representative_evidence) == 2
    assert [item["test_id"] for item in finding.representative_evidence] == ["case-1", "case-2"]
    assert finding.occurrence_count == 5
    assert len(finding.test_ids) == 5


def test_large_nested_evidence_is_bounded_without_losing_the_sample():
    result = _failure("large-response")
    result["response"]["body"] = {
        "message": "x" * 5000,
        "items": list(range(100)),
    }

    evidence = consolidate_findings([result])[0].representative_evidence[0]

    assert evidence["test_id"] == "large-response"
    assert evidence["actual_status"] == 200
    assert "characters omitted" in evidence["response"]["body"]["message"]
    assert evidence["response"]["body"]["items"][-1] == {"__omitted_items__": 80}


def test_json_and_markdown_exports_are_stable_and_complete(tmp_path):
    findings = consolidate_findings([_failure("pets.invalid")])

    json_text = findings_to_json(findings)
    assert json_text == findings_to_json(list(reversed(findings)))
    payload = json.loads(json_text)
    assert payload["schema_version"] == 2
    assert payload["finding_count"] == 1
    assert payload["occurrence_count"] == 1
    assert payload["findings"][0]["test_ids"] == ["pets.invalid"]

    markdown = findings_to_markdown(findings, title="Pilot Findings")
    assert markdown.startswith("# Pilot Findings\n")
    assert findings[0].finding_id in markdown
    assert "Representative evidence:" in markdown

    json_path = export_findings_json(findings, tmp_path / "findings.json")
    markdown_path = export_findings_markdown(findings, tmp_path / "findings.md")
    assert json_path.read_text(encoding="utf-8") == json_text
    assert markdown_path.read_text(encoding="utf-8") == findings_to_markdown(findings)


@pytest.mark.parametrize("payload", [{}, {"results": "wrong"}, ["wrong"]])
def test_invalid_inputs_fail_clearly(payload):
    expected = ValueError if payload == {} else TypeError
    with pytest.raises(expected):
        consolidate_findings(payload)


def test_evidence_limit_must_be_positive():
    with pytest.raises(ValueError, match="at least 1"):
        consolidate_findings([], evidence_limit=0)


# -- distinct HTTP statuses are distinct behaviours --------------------------


def _undeclared_status(test_id: str, status: int, session: str = "1791790967516") -> dict:
    return {
        "test_id": test_id, "status": "Fail", "rule": "G1", "operation_id": "getThing",
        "actual_status": status, "expected_status": 200, "cause": "contract mismatch",
        "metadata": {"endpoint": "GET /thing"},
        "evidence": {
            "contract": {"passed": False, "reason": f"Unknown response http status: {status} (session {session})"},
            "expectation": {"passed": True},
        },
    }


def test_different_undeclared_statuses_on_one_endpoint_stay_separate_findings():
    findings = consolidate_findings([
        _undeclared_status("a", 404), _undeclared_status("b", 409), _undeclared_status("c", 418),
    ])

    assert len(findings) == 3
    assert {finding.observed_behavior.split("status: ")[1][:3] for finding in findings} == {"404", "409", "418"}


def test_the_same_status_with_a_changing_session_id_still_clusters_across_reruns():
    first = consolidate_findings([_undeclared_status("a", 404, "1791790967516")])
    rerun = consolidate_findings([_undeclared_status("a", 404, "1791999999999")])

    assert [f.finding_id for f in first] == [f.finding_id for f in rerun]
    assert len(consolidate_findings([_undeclared_status("a", 404), _undeclared_status("b", 404, "1234567")])) == 1


def test_boundary_probe_accepted_clusters_with_other_accepted_invalid_input():
    """qa demo shape: required-field and below_min probes on the same body
    were two findings; both are 'invalid input was accepted' on POST /widgets."""
    from vqa.findings import consolidate_findings

    def row(test_id, rule, metadata, expected):
        return {
            "test_id": test_id, "operation_id": "createWidget", "rule": rule, "status": "Fail",
            "expected_status": expected, "actual_status": 201,
            "request": {"method": "POST", "path_template": "/widgets", "body": {}},
            "metadata": {"endpoint": "POST /widgets", **metadata}, "evidence": {},
        }

    rows = [
        row("createWidget.required.body.label", "G3", {"field": "body.label"}, 422),
        row("createWidget.boundary.body.label.below_min", "G2",
            {"field": "body.label", "edge": "below_min"}, 422),
    ]
    findings = consolidate_findings(rows)
    assert len(findings) == 1
    assert findings[0].category == "input validation"
    assert findings[0].occurrence_count == 2
    # an in-range edge that merely returned an unexpected 2xx is not this defect
    lone = row("x.at_min", "G2", {"field": "body.label", "edge": "at_min"}, 400)
    assert consolidate_findings([lone])[0].category == "status behavior"


def test_failure_with_matching_status_is_not_mislabeled_status_behavior():
    """A GraphQL (or any other) check can fail with actual_status ==
    expected_status -- e.g. HTTP 200 carrying a GraphQL `errors` array, or a
    response body that doesn't match a declared expect_data. The fallback
    category used to fire whenever both statuses were present, regardless of
    whether they actually differed, producing the nonsensical observed
    behavior "expected HTTP 200 but received HTTP 200" and burying the real
    reason. It must fall back to the check's own error message instead."""
    row = {
        "test_id": "graphql.invalid_field_selection", "operation_id": "graphql:invalid_field_selection",
        "rule": "GQL", "status": "Fail", "cause": "API behavior",
        "expected_status": 200, "actual_status": 200,
        "error": "GraphQL response contained errors",
        "metadata": {"kind": "graphql", "graphql": {"name": "invalid_field_selection"}},
        "request": {"body": {"query": "{ bogus }"}},
        "response": {"status": 200, "body": {"errors": [{"message": "bad"}]}},
        "evidence": {"request_sent": True, "response_received": True, "transport": {"passed": True}},
    }
    finding = consolidate_findings([row])[0]
    assert finding.category != "status behavior"
    assert "expected HTTP 200 but received HTTP 200" not in finding.observed_behavior
    assert finding.observed_behavior == "GraphQL response contained errors"


def test_rate_limit_retry_statuses_are_not_masked_as_volatile_numbers():
    """Found against a live G17 run (NASA's api.nasa.gov DEMO_KEY, genuinely
    rate-limited): _run_rate_limit_case's own Fail reason names the expected
    recovery status as "retry returned HTTP 429, expected one of [200]". The
    first number (429) sits right after the literal word "HTTP" so the old
    single-number-lookback heuristic protected it, but "200" sits after
    "expected one of [" -- not one of the recognized status-context words --
    so it was masked to "#", turning the one actionable detail (what status
    the retry was actually expected to recover to) into noise."""
    row = {
        "test_id": "getApod.rate_limit.3", "operation_id": "getApod", "rule": "G17", "status": "Fail",
        "cause": "API behavior", "expected_status": 429, "actual_status": 429,
        "error": "retry returned HTTP 429, expected one of [200]",
        "metadata": {"kind": "rate_limit", "endpoint": "GET /planetary/apod"},
        "request": {"query": {"api_key": "DEMO_KEY"}},
        "response": {"status": 429, "body": {"error": {"code": "OVER_RATE_LIMIT"}}},
        "evidence": {"request_sent": True, "response_received": True, "transport": {"passed": True}},
    }
    finding = consolidate_findings([row])[0]
    assert finding.observed_behavior == "retry returned HTTP 429, expected one of [200]"
    assert "#" not in finding.observed_behavior


def test_pagination_page_statuses_are_not_masked_as_volatile_numbers():
    """Found in the same live run (GitHub's search API, hit by its own
    secondary rate limit mid-run): _run_pagination_case's (G15) Fail reason
    is "pagination requests returned 200, 403" -- a comma-separated list
    where only the FIRST number sits next to a recognized context word
    ("returned"); the second (403) sat right after "200, " and was masked
    to "#" by the single-number-lookback version of this heuristic,
    producing "pagination requests returned #, #" and losing which pages
    actually failed."""
    row = {
        "test_id": "searchRepositories.pagination", "operation_id": "searchRepositories", "rule": "G15",
        "status": "Fail", "cause": "needs review", "expected_status": None, "actual_status": 403,
        "error": "pagination requests returned 200, 403",
        "metadata": {"kind": "pagination", "endpoint": "GET /search/repositories"},
        "request": {"query": {"q": "test"}},
        "response": {"status": 403, "body": {}},
        "evidence": {"request_sent": True, "response_received": True, "transport": {"passed": True}},
    }
    finding = consolidate_findings([row])[0]
    assert finding.observed_behavior == "pagination requests returned 200, 403"
