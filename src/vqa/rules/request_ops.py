"""Generic helpers for building "baseline + one override" requests.

A request is represented uniformly as a plain dict:
    {"path": {...}, "query": {...}, "headers": {...}, "body": <any>}
plus an optional "cookies": {...} that is present only when the operation has
cookie parameters in play (so cookie-free plans serialize unchanged).

Field paths address into it the same way Baseline.provenance keys do:
"path.<name>", "query.<name>", "header.<name>", "cookie.<name>", "body" or
"body.<dotted>".
"""

from __future__ import annotations

import copy
import re
from typing import Any

from ..baseline import Baseline

_LOCATION_KEYS = {"path": "path", "query": "query", "header": "headers", "cookie": "cookies"}


def baseline_to_request(baseline: Baseline) -> dict[str, Any]:
    request = {
        "path": copy.deepcopy(baseline.path),
        "query": copy.deepcopy(baseline.query),
        "headers": copy.deepcopy(baseline.headers),
        "body": copy.deepcopy(baseline.body),
    }
    if baseline.cookies:
        request["cookies"] = copy.deepcopy(baseline.cookies)
    return request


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


_INDEXED_SEGMENT = re.compile(r"^(?P<key>[^\[\]]+)(?P<indices>(?:\[\d+\])+)$")


def _steps(segment: str) -> list[Any]:
    """"items[0][1]" -> ["items", 0, 1]; any other segment is one plain key."""
    match = _INDEXED_SEGMENT.match(segment)
    if not match:
        return [segment]
    return [match["key"], *(int(i) for i in re.findall(r"\[(\d+)\]", match["indices"]))]


def _locate(node: Any, segments: list[str], top_level_literal: bool = False) -> tuple[Any, Any]:
    """(container, key) for the last step. A segment that exists as a literal
    key wins over index syntax, so a real parameter named ``filter[0]`` still
    addresses itself. Dotted names (``username.id``, ``page.size``) are
    literal keys too: at each dict the longest run of segments that names an
    existing key wins. ``top_level_literal`` (header/query/path/cookie maps)
    additionally treats an unmatched remainder as one new dotted name."""
    position = 0
    while position < len(segments):
        if isinstance(node, dict):
            match = next(
                (end for end in range(len(segments), position, -1)
                 if ".".join(segments[position:end]) in node),
                None,
            )
            if match is None and top_level_literal and position == 0:
                match = len(segments)
            if match is not None:
                key = ".".join(segments[position:match])
                if match == len(segments):
                    return node, key
                node, position = node[key], match
                continue
        steps = _steps(segments[position])
        for step_position, step in enumerate(steps):
            if position == len(segments) - 1 and step_position == len(steps) - 1:
                return node, step
            node = node[step]
        position += 1
    raise ValueError("a field path needs at least one segment")


def get_at(request: dict[str, Any], field_path: str) -> Any:
    request_key, segments = _split(field_path)
    if not segments:
        return request[request_key]
    container, key = _locate(request[request_key], segments, request_key != "body")
    return container[key]


def set_at(request: dict[str, Any], field_path: str, value: Any) -> dict[str, Any]:
    """Returns a deep-copied request with exactly this one field set."""
    new_request = copy.deepcopy(request)
    request_key, segments = _split(field_path)
    if not segments:
        new_request[request_key] = value
        return new_request
    if request_key != "body":
        new_request.setdefault(request_key, {})
    container, key = _locate(new_request[request_key], segments, request_key != "body")
    container[key] = value
    return new_request


def remove_at(request: dict[str, Any], field_path: str) -> dict[str, Any]:
    """Returns a deep-copied request with this one field removed entirely."""
    new_request = copy.deepcopy(request)
    request_key, segments = _split(field_path)
    if not segments:
        new_request[request_key] = None
        return new_request
    if request_key not in new_request:
        return new_request
    container, key = _locate(new_request[request_key], segments, request_key != "body")
    if isinstance(container, dict):
        container.pop(key, None)
    elif isinstance(key, int) and -len(container) <= key < len(container):
        del container[key]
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
    for prefix, key in (("path", "path"), ("query", "query"), ("header", "headers"), ("cookie", "cookies")):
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
