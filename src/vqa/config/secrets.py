"""Resolves ``${secret:NAME}`` / ``${env:NAME}`` tokens in raw config data.

Both forms resolve from an environment variable named ``NAME`` at load time,
falling back to the project's local secrets file (`.secrets.yaml`, see
config/local_secrets.py) if the environment variable isn't set -- so a QA
engineer can set a credential ONCE per project instead of re-exporting it in
every new terminal session. An actual environment variable always wins if
both are present, so CI/one-off overrides still work as before.

The only difference between ${secret:...} and ${env:...} is intent: a
${secret:...} value must never be written back out anywhere (error message,
log, serialized plan/results) -- only ITS ABSENCE may be reported, never a
resolved or partial value.

This runs as a pre-processing pass over the raw dict loaded from YAML,
*before* Pydantic sees it, so Pydantic only ever validates already-resolved
plain values. Missing environment variables become ConfigErrors, collected
alongside every other error rather than raised immediately.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from .errors import ConfigError

_TOKEN_RE = re.compile(r"^\$\{(secret|env):([A-Za-z_][A-Za-z0-9_]*)\}$")
# A token embedded in a longer string, e.g. "Bearer ${secret:API_TOKEN}".
_EMBEDDED_TOKEN_RE = re.compile(r"\$\{(secret|env):([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass
class SecretResolution:
    """Result of resolving secrets across one config file's raw data."""

    resolved: Any
    secret_field_paths: set[str] = field(default_factory=set)
    # resolved ${secret:NAME} value -> its "${secret:NAME}" token, so artifacts that
    # must never hold a credential (the committed plan.lock.json) can mask it.
    secret_values: dict[str, str] = field(default_factory=dict)
    errors: list[ConfigError] = field(default_factory=list)


def resolve_secrets(
    data: Any,
    file_label: str,
    local_secrets: dict[str, str] | None = None,
    allow_unresolved: bool = False,
) -> SecretResolution:
    result = SecretResolution(resolved=None)
    result.resolved = _walk(data, file_label, "", result, local_secrets or {}, allow_unresolved)
    return result


def _walk(
    node: Any,
    file_label: str,
    field_path: str,
    result: SecretResolution,
    local_secrets: dict[str, str],
    allow_unresolved: bool,
) -> Any:
    if isinstance(node, dict):
        return {
            k: _walk(v, file_label, f"{field_path}.{k}" if field_path else str(k), result, local_secrets, allow_unresolved)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [
            _walk(v, file_label, f"{field_path}[{i}]", result, local_secrets, allow_unresolved)
            for i, v in enumerate(node)
        ]
    if isinstance(node, str):
        if _TOKEN_RE.match(node.strip()):
            match = _TOKEN_RE.match(node.strip())
            return _resolve_token(match, node, file_label, field_path, result, local_secrets, allow_unresolved)
        if "${" not in node:
            return node
        # Embedded tokens ("Bearer ${secret:TOKEN}"): previously left as literal
        # text and sent verbatim to the API -- accepted but silently never resolved.
        failed = False

        def substitute(match: re.Match) -> str:
            nonlocal failed
            resolved = _resolve_token(match, match.group(0), file_label, field_path, result, local_secrets, allow_unresolved)
            if resolved == "" and not allow_unresolved:
                failed = True
            return resolved

        replaced = _EMBEDDED_TOKEN_RE.sub(substitute, node)
        return "" if failed else replaced
    return node


def _resolve_token(
    match: re.Match,
    original: str,
    file_label: str,
    field_path: str,
    result: SecretResolution,
    local_secrets: dict[str, str],
    allow_unresolved: bool,
) -> str:
    kind, name = match.group(1), match.group(2)
    value = os.environ.get(name)
    if value is None:
        value = local_secrets.get(name)
    if value is None:
        if kind == "secret":
            result.secret_field_paths.add(field_path)
        if allow_unresolved:
            return original
        result.errors.append(
            ConfigError(
                file=file_label,
                field=field_path,
                message=(
                    f"references ${{{kind}:{name}}} but environment variable "
                    f"{name} is not set, and it isn't in .secrets.yaml either"
                ),
            )
        )
        return ""  # placeholder so downstream type checks don't also fire
    if kind == "secret":
        result.secret_field_paths.add(field_path)
        if value:
            result.secret_values[value] = f"${{secret:{name}}}"
    elif _looks_like_credential(value):
        # ${env:NAME} is routinely used for credentials too (a password, a
        # bearer token). Mask any non-trivial, non-URL value in shared
        # artifacts; short flags and base URLs stay readable. A ${secret:} of
        # the same value keeps its own (stronger) token.
        result.secret_values.setdefault(value, f"${{env:{name}}}")
    return value


def _looks_like_credential(value: str) -> bool:
    return len(value) >= 8 and "://" not in value
