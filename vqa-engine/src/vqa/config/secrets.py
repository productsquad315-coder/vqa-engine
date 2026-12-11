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


@dataclass
class SecretResolution:
    """Result of resolving secrets across one config file's raw data."""

    resolved: Any
    secret_field_paths: set[str] = field(default_factory=set)
    errors: list[ConfigError] = field(default_factory=list)


def resolve_secrets(
    data: Any, file_label: str, local_secrets: dict[str, str] | None = None
) -> SecretResolution:
    result = SecretResolution(resolved=None)
    result.resolved = _walk(data, file_label, "", result, local_secrets or {})
    return result


def _walk(
    node: Any,
    file_label: str,
    field_path: str,
    result: SecretResolution,
    local_secrets: dict[str, str],
) -> Any:
    if isinstance(node, dict):
        return {
            k: _walk(v, file_label, f"{field_path}.{k}" if field_path else str(k), result, local_secrets)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [
            _walk(v, file_label, f"{field_path}[{i}]", result, local_secrets)
            for i, v in enumerate(node)
        ]
    if isinstance(node, str):
        match = _TOKEN_RE.match(node.strip())
        if not match:
            return node
        kind, name = match.group(1), match.group(2)
        value = os.environ.get(name)
        if value is None:
            value = local_secrets.get(name)
        if value is None:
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
        return value
    return node
