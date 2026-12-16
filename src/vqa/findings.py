"""Deterministic consolidation of Govi Testing Engine result rows into actionable findings.

This module deliberately depends only on the JSON shape written to ``results.json``.
It can therefore be used by a CLI, report generator, or external consumer without
coupling finding identity to execution internals.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

from .atomic_io import write_text_atomic


_NON_FINDING_STATUSES = {"pass", "passed", "not executed", "not_executed", "skipped"}
_CONFIG_CAUSES = {
    "configuration",
    "config",
    "environment",
    "test data",
    "test_data",
    "setup",
    "engine error",
    "engine_error",
}
_CONFIDENCE_ORDER = {
    "confirmed": 3,
    "probable": 2,
    "needs review": 1,
    "test/config issue": 0,
}
_ARRAY_INDEX = re.compile(r"(?<=\w)\.\d+(?=\D|$)|\[\d+\]")
_QUOTED_REQUIRED = re.compile(r"['\"]([^'\"]+)['\"]\s+is\s+a\s+required\s+property", re.I)
_VOLATILE_NUMBER = re.compile(r"\b\d{3,}\b")
# A run of one or more 3-digit numbers (comma-separated, as a rule renders a
# list like "expected one of [200, 201]") immediately after a word that
# means "this number is an HTTP status", e.g. "HTTP 429", "status: 404",
# "one of [200]", "returned 200, 403". Capturing the whole run (not just the
# first number) matters: a status-code LIST's second-and-later members sit
# right after a previous number, not after the context word itself, and were
# otherwise masked away -- e.g. "retry returned HTTP 429, expected one of
# [200]" or "pagination requests returned 200, 403" (G17/G15), found via a
# live run against real APIs (NASA, GitHub) where this silently destroyed the
# one actionable detail (which status(es) were expected/observed) in the
# reported finding.
_STATUS_CONTEXT_LIST = re.compile(r"(?i)\b(?:status(?:es)?|http|code|returned|one of)\W{0,3}(\d{3}(?:\s*,\s*\d{3})*)")


def _mask_volatile_numbers(text: str) -> str:
    """Collapse ids, timestamps and counters so reruns cluster together, but keep
    an HTTP status code: 404 and 409 are different behaviours, not noise."""

    protected_numbers: set[tuple[int, int]] = set()
    for list_match in _STATUS_CONTEXT_LIST.finditer(text):
        group_start = list_match.start(1)
        for number_match in re.finditer(r"\d{3}", list_match.group(1)):
            if 100 <= int(number_match.group()) <= 599:
                protected_numbers.add((group_start + number_match.start(), group_start + number_match.end()))

    def replace(match: re.Match) -> str:
        number = match.group()
        if (match.start(), match.end()) in protected_numbers:
            return number
        return "#"

    return _VOLATILE_NUMBER.sub(replace, text)
_EVIDENCE_STRING_LIMIT = 1000
_EVIDENCE_COLLECTION_LIMIT = 20


@dataclass(frozen=True)
class Finding:
    """One stable finding backed by one or more raw result rows."""

    finding_id: str
    title: str
    confidence: str
    category: str
    endpoint: str
    failure_layer: str
    affected_field: str
    observed_behavior: str
    occurrence_count: int
    test_ids: tuple[str, ...]
    representative_evidence: tuple[dict[str, Any], ...]
    # Additive in schema v2. None of these feed finding_id.
    impact: str = ""
    reproduction: dict[str, Any] | None = None
    smallest_example: dict[str, Any] | None = None
    recommended_owner: str = ""
    affected_tests: dict[str, int] | None = None
    affected_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready representation with stable list ordering."""

        value = asdict(self)
        value["test_ids"] = list(self.test_ids)
        value["representative_evidence"] = list(self.representative_evidence)
        value["affected_fields"] = list(self.affected_fields)
        return value


@dataclass(frozen=True)
class _Descriptor:
    endpoint: str
    layer: str
    field: str
    behavior: str
    category: str
    confidence: str
    detail_field: str = ""


def consolidate_findings(
    payload: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    *,
    include_blocked: bool = False,
    evidence_limit: int = 3,
) -> list[Finding]:
    """Cluster results into findings, independent of result and input ordering.

    ``payload`` may be the complete ``{"results": [...]}`` document or the result
    list itself. Passing ``include_blocked=True`` exposes blocked/configuration
    clusters; by default only executed failures and engine errors are findings.
    """

    if evidence_limit < 1:
        raise ValueError("evidence_limit must be at least 1")
    rows = _result_rows(payload)
    clusters: dict[tuple[str, str, str, str], list[tuple[Mapping[str, Any], _Descriptor]]] = {}
    for row in rows:
        status = _text(row.get("status")).lower()
        if status in _NON_FINDING_STATUSES or not status:
            continue
        if status == "blocked" and not include_blocked:
            continue
        descriptor = _describe(row)
        key = (descriptor.endpoint, descriptor.layer, descriptor.field, descriptor.behavior)
        clusters.setdefault(key, []).append((row, descriptor))

    findings = [_build_finding(key, members, evidence_limit) for key, members in clusters.items()]
    return sorted(findings, key=lambda item: item.finding_id)


def findings_document(findings: Sequence[Finding]) -> dict[str, Any]:
    """Build the versioned JSON document used by :func:`export_findings_json`."""

    ordered = sorted(findings, key=lambda item: item.finding_id)
    return {
        "schema_version": 2,
        "finding_count": len(ordered),
        "occurrence_count": sum(item.occurrence_count for item in ordered),
        "findings": [item.to_dict() for item in ordered],
    }


def findings_to_json(findings: Sequence[Finding]) -> str:
    """Serialize findings deterministically, including a final newline."""

    return json.dumps(findings_document(findings), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def findings_to_markdown(findings: Sequence[Finding], *, title: str = "Govi Testing Engine Findings") -> str:
    """Render a compact deterministic Markdown report."""

    ordered = sorted(findings, key=lambda item: item.finding_id)
    total = sum(item.occurrence_count for item in ordered)
    lines = [f"# {_md(title)}", "", f"{len(ordered)} findings from {total} occurrences.", ""]
    if not ordered:
        lines.extend(["No findings.", ""])
        return "\n".join(lines)

    for finding in ordered:
        lines.extend(
            [
                f"## {_md(finding.title)}",
                "",
                f"- Finding ID: `{finding.finding_id}`",
                f"- Confidence: {_md(finding.confidence)}",
                f"- Category: {_md(finding.category)}",
                f"- Endpoint: `{_code(finding.endpoint)}`",
                f"- Failure layer: {_md(finding.failure_layer)}",
                f"- Affected field: `{_code(finding.affected_field)}`",
                f"- Occurrences: {finding.occurrence_count}",
                f"- Recommended owner: {_md(finding.recommended_owner)}",
                f"- Affected tests by status: {_md(_counts_text(finding.affected_tests))}",
                *(
                    [f"- Affected fields: {', '.join(f'`{_code(f)}`' for f in finding.affected_fields[:10])}"]
                    if finding.affected_fields
                    else []
                ),
                f"- Tests: {', '.join(f'`{_code(test_id)}`' for test_id in finding.test_ids[:_MD_TEST_LIMIT])}"
                + (
                    f" ... and {len(finding.test_ids) - _MD_TEST_LIMIT} more (see findings.json)"
                    if len(finding.test_ids) > _MD_TEST_LIMIT
                    else ""
                ),
                "",
                f"Impact: {_md(finding.impact)}",
                "",
                f"Observed behavior: {_md(finding.observed_behavior)}",
                "",
                *_reproduction_markdown(finding),
                "Representative evidence:",
                "",
                "```json",
                json.dumps(list(finding.representative_evidence), indent=2, sort_keys=True, ensure_ascii=False),
                "```",
                "",
            ]
        )
    return "\n".join(lines)


_MD_TEST_LIMIT = 25


def _counts_text(counts: Mapping[str, int] | None) -> str:
    return ", ".join(f"{name} {count}" for name, count in sorted((counts or {}).items())) or "none"


def _reproduction_markdown(finding: Finding) -> list[str]:
    repro = finding.reproduction
    if not repro:
        return []
    lines = ["Reproduction:", "", "```sh", str(repro.get("curl", "")), "```", ""]
    if repro.get("note"):
        lines.extend([_md(str(repro["note"])), ""])
    example = finding.smallest_example or {}
    if example:
        lines.extend([f"Smallest example: `{_code(str(example.get('test_id', '')))}`", ""])
    return lines


_SUMMARY_ORDER = ("confirmed", "probable", "needs review", "test/config issue")
_SUMMARY_LINE_LIMIT = 10


def format_findings_summary(
    findings: Sequence[Finding], results_counts: Mapping[str, int] | None = None
) -> str:
    """Short plain-ASCII CLI block: findings first, raw test counts second."""

    ordered = sorted(
        findings,
        key=lambda item: (-_CONFIDENCE_ORDER[item.confidence], -item.occurrence_count, item.finding_id),
    )
    by_confidence = {name: sum(1 for item in ordered if item.confidence == name) for name in _SUMMARY_ORDER}
    breakdown = ", ".join(f"{count} {name}" for name, count in by_confidence.items() if count)
    lines = [f"Findings: {len(ordered)}" + (f" ({breakdown})" if breakdown else "")]
    for item in ordered[:_SUMMARY_LINE_LIMIT]:
        text = f"  [{item.confidence}] {item.finding_id} {item.title} (x{item.occurrence_count})"
        lines.append(_ascii(text if len(text) <= 160 else text[:157] + "..."))
    if len(ordered) > _SUMMARY_LINE_LIMIT:
        lines.append(f"  ... and {len(ordered) - _SUMMARY_LINE_LIMIT} more, see findings.md")
    counts = results_counts or {}
    if counts:
        total = sum(counts.values())
        detail = ", ".join(f"{count} {name.lower()}" for name, count in sorted(counts.items()) if count)
        lines.append(f"Raw tests: {total} total ({detail})")
    return "\n".join(lines)


def _ascii(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def export_findings_json(findings: Sequence[Finding], path: str | Path) -> Path:
    """Write a deterministic UTF-8 JSON export and return its path."""

    destination = Path(path)
    write_text_atomic(destination, findings_to_json(findings))
    return destination


def export_findings_markdown(
    findings: Sequence[Finding], path: str | Path, *, title: str = "Govi Testing Engine Findings"
) -> Path:
    """Write a deterministic UTF-8 Markdown export and return its path."""

    destination = Path(path)
    write_text_atomic(destination, findings_to_markdown(findings, title=title))
    return destination


def _result_rows(
    payload: Mapping[str, Any] | Iterable[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        if "results" not in payload:
            raise ValueError("results document must contain a 'results' list")
        raw_rows = payload["results"]
    else:
        raw_rows = payload
    if isinstance(raw_rows, (str, bytes, Mapping)):
        raise TypeError("results must be an iterable of dictionaries")
    rows = list(raw_rows)
    if any(not isinstance(row, Mapping) for row in rows):
        raise TypeError("each result must be a dictionary")
    return rows


def _describe(row: Mapping[str, Any]) -> _Descriptor:
    metadata = _mapping(row.get("metadata"))
    evidence = _mapping(row.get("evidence"))
    endpoint = _endpoint(row, metadata)
    detail = _affected_field(row, metadata)
    category, behavior = _category_and_behavior(row, metadata, evidence, detail)
    layer = _CATEGORY_LAYER.get(category) or _failure_layer(row, evidence)
    # Same root cause across many inputs (every omitted field accepted, every
    # wrong-typed field a 500) is one defect: key on where, not which field.
    field = _field_location(detail) if category in _FIELD_AGNOSTIC else detail
    confidence = _confidence(row, metadata, evidence)
    return _Descriptor(endpoint, layer, field, behavior, category, confidence, detail)


_CATEGORY_LAYER = {
    "authentication": "authentication",
    "input validation": "input validation",
    "server error": "robustness",
    "media type": "media type",
}
_FIELD_AGNOSTIC = frozenset({"input validation", "server error", "media type"})
_REJECTED_EDGES = frozenset({"below_min", "above_max"})
_LOCATIONS = ("body", "query", "path", "header", "headers", "cookie")


def _field_location(field: str) -> str:
    head = field.split(".", 1)[0].split("[", 1)[0]
    return head if head in _LOCATIONS else (field or "general")


def _endpoint(row: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    endpoint = _text(metadata.get("endpoint"))
    if endpoint:
        return " ".join(endpoint.split())
    request = _mapping(row.get("request"))
    method = _text(request.get("method")).upper()
    path = _text(request.get("path_template") or request.get("url") or request.get("path"))
    if method or path:
        return f"{method} {path}".strip()
    return _text(row.get("operation_id")) or "unknown endpoint"


def _failure_layer(row: Mapping[str, Any], evidence: Mapping[str, Any]) -> str:
    cleanup = _mapping(evidence.get("cleanup"))
    if cleanup and cleanup.get("passed") is False:
        return "cleanup"
    transport = _mapping(evidence.get("transport"))
    if transport and transport.get("passed") is False:
        return "transport"
    validity = _mapping(evidence.get("request_validity"))
    if validity and validity.get("passed") is False:
        return "request validity"
    contract = _mapping(evidence.get("contract"))
    if contract and contract.get("passed") is False:
        return "contract"
    expectation = _mapping(evidence.get("expectation"))
    if expectation and expectation.get("passed") is False:
        return "expectation"
    envelope = _mapping(evidence.get("error_envelope"))
    if envelope and envelope.get("passed") is False:
        return "error envelope"
    latency = _mapping(evidence.get("latency"))
    if latency and latency.get("passed") is False:
        return "latency"
    cause = _text(row.get("cause")).lower()
    if "cleanup" in cause or "orphan" in cause:
        return "cleanup"
    if "transport" in cause or "network" in cause:
        return "transport"
    if "contract" in cause:
        return "contract"
    return "execution"


def _affected_field(row: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    field = _text(metadata.get("field") or metadata.get("parameter"))
    rule = _text(row.get("rule")).upper()
    if rule == "G13" or "auth" in _text(row.get("cause")).lower():
        return "authentication"
    if field:
        return field
    reason = _evidence_reason(row, "contract") or _text(row.get("error"))
    required = _QUOTED_REQUIRED.search(reason)
    if required:
        prefix = reason.split(":", 1)[0].strip()
        prefix = _ARRAY_INDEX.sub("[]", prefix)
        return f"response.{prefix}.{required.group(1)}".replace("..", ".")
    request = _mapping(row.get("request"))
    if request.get("body") is not None or row.get("actual_status") == 415:
        return "body"
    return "general"


def _category_and_behavior(
    row: Mapping[str, Any],
    metadata: Mapping[str, Any],
    evidence: Mapping[str, Any],
    field: str,
) -> tuple[str, str]:
    cause = _text(row.get("cause")).lower()
    rule = _text(row.get("rule")).upper()
    variant = _text(metadata.get("variant")).lower()
    actual = _integer(row.get("actual_status"))

    cleanup = _mapping(evidence.get("cleanup"))
    if (cleanup and cleanup.get("passed") is False) or "cleanup" in cause or "orphan" in cause:
        return "resource integrity", "cleanup failed or an orphaned side effect was detected"
    if cause in _CONFIG_CAUSES or _text(row.get("status")).lower() == "blocked":
        return "test/configuration", _normalize_message(_text(row.get("error")) or cause)
    if rule == "G13" or field == "authentication":
        if actual is not None and 200 <= actual < 300:
            return "authentication", "authentication requirement was not enforced"
        return "authentication", f"authentication produced HTTP {actual or 'no response'}"
    if actual == 415:
        return "media type", "request media type was rejected with HTTP 415"
    if actual is not None and actual >= 500:
        return "server error", f"malformed input caused HTTP {actual}"
    if (variant or rule == "G3") and actual is not None and 200 <= actual < 300:
        return "input validation", "missing or invalid input was accepted"
    # A boundary probe just outside the allowed range that was meant to be
    # rejected (4xx expected) but succeeded is the same defect as any other
    # accepted invalid input, not a generic status mismatch.
    edge = _text(metadata.get("edge")).lower()
    expected_status = _integer(row.get("expected_status"))
    if (
        edge in _REJECTED_EDGES
        and expected_status is not None and 400 <= expected_status < 500
        and actual is not None and 200 <= actual < 300
    ):
        return "input validation", "missing or invalid input was accepted"


    contract = _mapping(evidence.get("contract"))
    if contract and contract.get("passed") is False:
        reason = _normalize_contract_reason(_text(contract.get("reason")) or _text(row.get("error")))
        return "contract drift", reason or "response did not match the API contract"
    if "transport" in cause or "network" in cause:
        return "transport", _normalize_message(_text(row.get("error")) or cause)
    if _text(row.get("status")).lower() == "engineerror" or "engine" in cause:
        return "engine", _normalize_message(_text(row.get("error")) or cause)
    expected = row.get("expected_status")
    if actual is not None and expected is not None and actual != expected:
        return "status behavior", f"expected HTTP {expected} but received HTTP {actual}"
    # actual_status can equal expected_status while the check still failed --
    # e.g. a GraphQL operation that returns HTTP 200 with a GraphQL `errors`
    # array, or a response body that doesn't match a declared expectation.
    # Labeling that "expected HTTP 200 but received HTTP 200" is nonsensical;
    # fall back to the check's own reason instead.
    return "behavior", _normalize_message(_text(row.get("error")) or cause or "check failed")


def _confidence(
    row: Mapping[str, Any], metadata: Mapping[str, Any], evidence: Mapping[str, Any]
) -> str:
    cause = _text(row.get("cause")).lower()
    status = _text(row.get("status")).lower()
    if cause in _CONFIG_CAUSES or status in {"blocked", "engineerror"}:
        return "test/config issue"
    cleanup = _mapping(evidence.get("cleanup"))
    if cleanup and cleanup.get("passed") is False:
        return "confirmed"
    contract = _mapping(evidence.get("contract"))
    contract_failed = bool(contract) and contract.get("passed") is False
    basis = _text(metadata.get("expectation_confidence")).lower()
    if basis in {"inferred", "unresolved"}:
        # The expected status is a guess, so a status mismatch cannot be a
        # confirmed defect. Only a response contradicting its own declared
        # schema proves itself; an undeclared status still rests on the guess.
        if contract_failed and not _text(contract.get("reason")).startswith("Unknown response http status"):
            return "confirmed"
        return "needs review" if basis == "unresolved" or cause == "needs review" else "probable"
    if cause == "needs review" or metadata.get("expectation_trusted") is False:
        if not contract_failed:
            return "needs review"
    if contract_failed:
        return "confirmed"
    expectation = _mapping(evidence.get("expectation"))
    trusted = metadata.get("expectation_trusted") is True or basis in {"declared", "authored"}
    if trusted and expectation.get("passed") is False:
        return "confirmed"
    return "probable"


_OWNER_BY_CATEGORY = {
    "authentication": "API gateway/auth",
    "input validation": "API/backend",
    "server error": "API/backend",
    "media type": "API/backend",
    "contract drift": "API/backend",
    "resource integrity": "API/backend",
    "status behavior": "API/backend",
    "behavior": "API/backend",
    "transport": "platform/ops",
    "test/configuration": "QA/test data",
    "engine": "QA/test data",
}


def _owner(category: str, confidence: str) -> str:
    if confidence == "test/config issue":
        return "QA/test data"
    return _OWNER_BY_CATEGORY.get(category, "API/backend")


_IMPACT_BY_CATEGORY = {
    "authentication": "Callers without valid credentials can reach this endpoint, exposing its data or actions.",
    "input validation": "The API accepts missing or invalid input, so bad data can be stored or processed.",
    "server error": "Malformed input crashes the request handler, returning a server error instead of a client error.",
    "media type": "Requests using the documented content type are rejected, so the operation may be unusable as documented.",
    "contract drift": "Responses do not match the published contract, which can break clients generated from it.",
    "resource integrity": "A created resource was not cleaned up or left inconsistent, leaving orphaned data.",
    "status behavior": "The API answers with a different status code than expected, so clients may mishandle it.",
    "transport": "The service could not be reached or dropped the connection during this check.",
    "test/configuration": "The check could not run as designed; this is a test or environment problem, not a verified API defect.",
    "engine": "The QA engine failed while running this check; this is not a verified API defect.",
}


def _impact(category: str, confidence: str, statuses: Sequence[int | None], count: int) -> str:
    codes = sorted({code for code in statuses if code is not None})
    seen = f" (HTTP {', '.join(map(str, codes))} observed)" if codes else ""
    plural = "check" if count == 1 else "checks"
    base = _IMPACT_BY_CATEGORY.get(category, "The API behaved differently from what the check expects.")
    qualifier = {
        "probable": " The expectation is partly inferred, so confirm it before filing.",
        "needs review": " The expectation is not trusted yet; a human should review it.",
    }.get(confidence, "")
    return f"{base}{qualifier} {count} failing {plural}{seen}."


_BENIGN_HEADERS = {"content-type", "accept", "accept-language", "user-agent"}
_SECRET_NAME = re.compile(r"(?i)auth|token|key|secret|passw|cookie|session|credential|signature|bearer")
_SECRET_VALUE = re.compile(r"(?i)\*{3}redacted\*{3}|^bearer\s|^basic\s|eyJ[\w-]{8,}\.[\w-]{8,}\.")
_PLACEHOLDER = "$TOKEN"
_REPRO_BODY_LIMIT = 2000


def _scrub(value: Any, flags: set[str], name: str = "") -> Any:
    """Replace anything credential-like with $TOKEN and remember which names."""

    if (name and _SECRET_NAME.search(name)) or (isinstance(value, str) and _SECRET_VALUE.search(value)):
        flags.add(name or "value")
        return _PLACEHOLDER
    if isinstance(value, Mapping):
        return {str(k): _scrub(v, flags, str(k)) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_scrub(item, flags, name) for item in value]
    return value


def _single_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _double_quote(text: str) -> str:
    """Quote for a shell double-quoted string, keeping $BASE_URL/$TOKEN live."""

    escaped = re.sub(r'(["`\\])', r"\\\1", text)
    escaped = re.sub(r"\$(?!BASE_URL\b|TOKEN\b)", r"\\$", escaped)
    return f'"{escaped}"'


def _reproduction(row: Mapping[str, Any], endpoint: str) -> dict[str, Any]:
    """A runnable, secret-free request for ``row``; credentials become $TOKEN."""

    request = _mapping(row.get("request"))
    method, _, template = endpoint.partition(" ")
    if not template.startswith("/"):
        method = _text(request.get("method")).upper() or "GET"
        template = _text(request.get("path_template")) or "/"
    flags: set[str] = set()
    path = template
    for key, val in sorted(_mapping(request.get("path")).items(), key=lambda kv: str(kv[0])):
        path = path.replace("{" + str(key) + "}", quote(str(_scrub(val, flags, str(key))), safe="$"))
    query = _scrub(_mapping(request.get("query")), flags)
    headers: dict[str, str] = {}
    for key, val in sorted(_mapping(request.get("headers")).items(), key=lambda kv: str(kv[0])):
        name = str(key)
        if name.lower() in _BENIGN_HEADERS and not _SECRET_NAME.search(name) and not _SECRET_VALUE.search(str(val)):
            headers[name] = str(val)
        else:
            headers[name] = _PLACEHOLDER
            flags.add(name)
    body = _scrub(request.get("body"), flags)
    if isinstance(body, (dict, list)) and len(json.dumps(body, default=str)) > _REPRO_BODY_LIMIT:
        body = {"__keys__": sorted(body)} if isinstance(body, dict) else body[:3]
    pairs = []
    for name, values in sorted(query.items()):
        for item in values if isinstance(values, list) else [values]:
            text = json.dumps(item, sort_keys=True) if isinstance(item, (dict, list)) else str(item)
            pairs.append(f"{quote(name, safe='')}={quote(text, safe='$')}")
    url = "$BASE_URL" + path + ("?" + "&".join(pairs) if pairs else "")
    parts = ["curl", "-sS", "-X", method or "GET", _double_quote(url)]
    for name, val in headers.items():
        parts += ["-H", _double_quote(f"{name}: {val}")]
    if body is not None:
        payload = body if isinstance(body, str) else json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        parts += ["--data", _single_quote(payload)]
    result: dict[str, Any] = {
        "method": method or "GET",
        "path": path,
        "query": query,
        "headers": headers,
        "body": body,
        "curl": " ".join(parts),
    }
    if flags:
        result["note"] = (
            "Credentials were redacted in the run. Set $TOKEN to a valid credential for: "
            + ", ".join(sorted(flags))
            + "."
        )
    return result


def _request_size(row: Mapping[str, Any]) -> int:
    return len(json.dumps(row.get("request"), sort_keys=True, default=str, ensure_ascii=False))


def _status_counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        label = _text(row.get("status")) or "Unknown"
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def _build_finding(
    key: tuple[str, str, str, str],
    members: list[tuple[Mapping[str, Any], _Descriptor]],
    evidence_limit: int,
) -> Finding:
    endpoint, layer, field, behavior = key
    category = sorted({descriptor.category for _, descriptor in members})[0]
    confidence = min(
        (descriptor.confidence for _, descriptor in members),
        key=lambda value: _CONFIDENCE_ORDER[value],
    )
    identity = json.dumps(key, separators=(",", ":"), ensure_ascii=False)
    finding_id = "GOVI-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16].upper()
    rows = [row for row, _ in members]
    unique_ids = tuple(sorted({_text(row.get("test_id")) or "unknown" for row in rows}))
    # nsmallest == sorted()[:n] (same key, same tie order) but keeps only n
    # sort keys alive instead of one encoded evidence blob per member.
    evidence = tuple(
        _representative(row)
        for row, _ in heapq.nsmallest(evidence_limit, members, key=lambda member: _representative_sort_key(member[0]))
    )
    smallest = min(rows, key=lambda row: (_request_size(row), _text(row.get("test_id"))))
    details = sorted({d.detail_field for _, d in members if d.detail_field and d.detail_field != field})
    return Finding(
        finding_id=finding_id,
        title=f"{endpoint}: {behavior}",
        confidence=confidence,
        category=category,
        endpoint=endpoint,
        failure_layer=layer,
        affected_field=field,
        observed_behavior=behavior,
        occurrence_count=len(members),
        test_ids=unique_ids,
        representative_evidence=evidence,
        impact=_impact(category, confidence, [_integer(r.get("actual_status")) for r in rows], len(rows)),
        reproduction=_reproduction(smallest, endpoint),
        smallest_example={
            "test_id": _text(smallest.get("test_id")) or "unknown",
            "request_bytes": _request_size(smallest),
            "expected_status": smallest.get("expected_status"),
            "actual_status": smallest.get("actual_status"),
        },
        recommended_owner=_owner(category, confidence),
        affected_tests=_status_counts(rows),
        affected_fields=tuple(details[:50]),
    )


def _representative(row: Mapping[str, Any]) -> dict[str, Any]:
    value = {
        "test_id": _text(row.get("test_id")) or "unknown",
        "expected_status": row.get("expected_status"),
        "actual_status": row.get("actual_status"),
        "error": row.get("error"),
        # Already redacted at capture; scrub again so an exported finding can
        # never carry a credential even if a redaction rule was missed.
        "request": _scrub(row.get("request"), set()) if isinstance(row.get("request"), Mapping) else row.get("request"),
        "response": row.get("response"),
        "evidence": row.get("evidence"),
    }
    return {key: _bounded_value(item) for key, item in value.items() if item is not None}


def _representative_sort_key(row: Mapping[str, Any]) -> tuple[int, str, str]:
    representative = _representative(row)
    encoded = json.dumps(representative, sort_keys=True, default=str, ensure_ascii=False)
    return (len(encoded), _text(row.get("test_id")), encoded)


def _normalize_contract_reason(reason: str) -> str:
    if not reason:
        return ""
    normalized = _ARRAY_INDEX.sub("[]", reason)
    normalized = _mask_volatile_numbers(normalized)
    return " ".join(normalized.split())[:500]


def _normalize_message(message: str) -> str:
    normalized = _mask_volatile_numbers(message)
    return " ".join(normalized.split())[:500] or "check failed"


def _evidence_reason(row: Mapping[str, Any], name: str) -> str:
    evidence = _mapping(row.get("evidence"))
    return _text(_mapping(evidence.get(name)).get("reason"))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _integer(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bounded_value(value: Any) -> Any:
    """Keep exports useful and JSON-safe without embedding unbounded payloads."""

    if isinstance(value, str):
        if len(value) <= _EVIDENCE_STRING_LIMIT:
            return value
        omitted = len(value) - _EVIDENCE_STRING_LIMIT
        return f"{value[:_EVIDENCE_STRING_LIMIT]}... [{omitted} characters omitted]"
    if isinstance(value, Mapping):
        keys = sorted(value, key=str)
        bounded = {
            str(key): _bounded_value(value[key])
            for key in keys[:_EVIDENCE_COLLECTION_LIMIT]
        }
        if len(keys) > _EVIDENCE_COLLECTION_LIMIT:
            bounded["__omitted_keys__"] = len(keys) - _EVIDENCE_COLLECTION_LIMIT
        return bounded
    if isinstance(value, (list, tuple)):
        bounded_items = [_bounded_value(item) for item in value[:_EVIDENCE_COLLECTION_LIMIT]]
        if len(value) > _EVIDENCE_COLLECTION_LIMIT:
            bounded_items.append({"__omitted_items__": len(value) - _EVIDENCE_COLLECTION_LIMIT})
        return bounded_items
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return repr(value)


def _md(value: str) -> str:
    return value.replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_")


def _code(value: str) -> str:
    return value.replace("`", "\\`")


__all__ = [
    "Finding",
    "format_findings_summary",
    "consolidate_findings",
    "export_findings_json",
    "export_findings_markdown",
    "findings_document",
    "findings_to_json",
    "findings_to_markdown",
]
