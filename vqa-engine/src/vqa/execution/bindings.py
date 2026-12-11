"""Resolves runtime bindings: ${run_id} and workflow-captured ${name} values.

${run_id} is generated once per `qa run` invocation. It is DETERMINISTIC --
derived from the environment name and the run's start time, not randomness
-- and is the one sanctioned exception to the "no randomness anywhere" rule
(see build doc §10.1): it identifies a run, it is never test data.

${name} references a value a workflow step captured via its `save`
directive (e.g. `save: {id: $.code_id}` makes `${id}` available to every
later step in that workflow).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

_TOKEN_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_WHOLE_TOKEN_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class BindingError(Exception):
    """A ${...} token referenced a name with no captured/known value."""


def generate_run_id(environment: str, when: datetime) -> str:
    """Deterministic given (environment, when) -- not random. e.g. 'qa-20260921-143205'."""
    return f"{environment}-{when:%Y%m%d-%H%M%S}"


def extract_json_path(data: Any, path: str) -> Any:
    """Evaluates a small JSONPath-like pointer, e.g. "$.code_id" or "$.a.b[0].c"."""
    if not path.startswith("$"):
        raise BindingError(f"JSONPath-like pointer must start with '$': {path!r}")
    remainder = path[1:]
    node = data
    token_re = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")
    pos = 0
    for match in token_re.finditer(remainder):
        if match.start() != pos:
            raise BindingError(f"Malformed JSONPath-like pointer: {path!r}")
        key, index = match.group(1), match.group(2)
        if key is not None:
            if not isinstance(node, dict) or key not in node:
                raise BindingError(f"Path {path!r}: no key {key!r} in {node!r}")
            node = node[key]
        else:
            idx = int(index)
            if not isinstance(node, list) or idx >= len(node):
                raise BindingError(f"Path {path!r}: no index {idx} in {node!r}")
            node = node[idx]
        pos = match.end()
    if pos != len(remainder):
        raise BindingError(f"Malformed JSONPath-like pointer: {path!r}")
    return node


def resolve_value(value: Any, saved_values: dict[str, Any]) -> Any:
    """Recursively substitutes ${run_id}/${name} tokens through a structure.

    A string that IS exactly one token (e.g. "${id}") is replaced with the
    captured value verbatim (preserving its type -- int, dict, etc.). A
    token embedded in a larger string is interpolated as its str().
    """
    if isinstance(value, dict):
        return {k: resolve_value(v, saved_values) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_value(v, saved_values) for v in value]
    if isinstance(value, str):
        whole = _WHOLE_TOKEN_RE.match(value)
        if whole:
            return _lookup(whole.group(1), saved_values)

        def _sub(match: re.Match) -> str:
            return str(_lookup(match.group(1), saved_values))

        return _TOKEN_RE.sub(_sub, value)
    return value


def _lookup(name: str, saved_values: dict[str, Any]) -> Any:
    if name not in saved_values:
        raise BindingError(f"${{{name}}} referenced but no value has been captured for it")
    return saved_values[name]
