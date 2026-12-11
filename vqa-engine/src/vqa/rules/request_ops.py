"""Generic helpers for building "baseline + one override" requests.

A request is represented uniformly as a plain dict:
    {"path": {...}, "query": {...}, "headers": {...}, "body": <any>}

Field paths address into it the same way Baseline.provenance keys do:
"path.<name>", "query.<name>", "header.<name>", "body" or "body.<dotted>".
"""

from __future__ import annotations

import copy
from typing import Any

from ..baseline import Baseline

_LOCATION_KEYS = {"path": "path", "query": "query", "header": "headers"}


def baseline_to_request(baseline: Baseline) -> dict[str, Any]:
    return {
        "path": copy.deepcopy(baseline.path),
        "query": copy.deepcopy(baseline.query),
        "headers": copy.deepcopy(baseline.headers),
        "body": copy.deepcopy(baseline.body),
    }


def _split(field_path: str) -> tuple[str, list[str]]:
    """Returns (top-level request key, remaining key segments)."""
    head, _, rest = field_path.partition(".")
    if head in _LOCATION_KEYS:
        request_key = _LOCATION_KEYS[head]
        segments = rest.split(".") if rest else []
        return request_key, segments
    if head == "body":
        segments = rest.split(".") if rest else []
        return "body", segments
    raise ValueError(f"Unrecognized field path: {field_path!r}")


def get_at(request: dict[str, Any], field_path: str) -> Any:
    request_key, segments = _split(field_path)
    node = request[request_key]
    for seg in segments:
        node = node[seg]
    return node


def set_at(request: dict[str, Any], field_path: str, value: Any) -> dict[str, Any]:
    """Returns a deep-copied request with exactly this one field set."""
    new_request = copy.deepcopy(request)
    request_key, segments = _split(field_path)
    if not segments:
        new_request[request_key] = value
        return new_request
    node = new_request[request_key]
    for seg in segments[:-1]:
        node = node[seg]
    node[segments[-1]] = value
    return new_request


def remove_at(request: dict[str, Any], field_path: str) -> dict[str, Any]:
    """Returns a deep-copied request with this one field removed entirely."""
    new_request = copy.deepcopy(request)
    request_key, segments = _split(field_path)
    if not segments:
        new_request[request_key] = None
        return new_request
    node = new_request[request_key]
    for seg in segments[:-1]:
        node = node[seg]
    node.pop(segments[-1], None)
    return new_request


def _leaf_diff(a: Any, b: Any, prefix: str, out: set[str]) -> None:
    """Collects every dotted leaf path where `a` and `b` differ (added/removed/changed)."""
    if isinstance(a, dict) or isinstance(b, dict):
        a_dict = a if isinstance(a, dict) else {}
        b_dict = b if isinstance(b, dict) else {}
        if not isinstance(a, dict) or not isinstance(b, dict):
            out.add(prefix)
            return
        for key in set(a_dict) | set(b_dict):
            child_prefix = f"{prefix}.{key}" if prefix else key
            if key not in a_dict or key not in b_dict:
                out.add(child_prefix)
            else:
                _leaf_diff(a_dict[key], b_dict[key], child_prefix, out)
        return
    if a != b:
        out.add(prefix)


def diff_field_paths(baseline_request: dict[str, Any], modified_request: dict[str, Any]) -> set[str]:
    """Every top-level-prefixed field path that differs between two requests."""
    out: set[str] = set()
    for prefix, key in (("path", "path"), ("query", "query"), ("header", "headers")):
        _leaf_diff(baseline_request.get(key, {}), modified_request.get(key, {}), prefix, out)
    _leaf_diff(baseline_request.get("body"), modified_request.get("body"), "body", out)
    return out


def assert_single_fault(
    baseline_request: dict[str, Any], modified_request: dict[str, Any], changed_field_path: str
) -> None:
    """Raise AssertionError unless every difference lies within changed_field_path's subtree."""
    affected = diff_field_paths(baseline_request, modified_request)
    stray = {
        p
        for p in affected
        if p != changed_field_path and not p.startswith(changed_field_path + ".")
    }
    if stray:
        raise AssertionError(
            f"single-fault violation for {changed_field_path!r}: "
            f"unexpected field(s) also differ: {sorted(stray)}"
        )
