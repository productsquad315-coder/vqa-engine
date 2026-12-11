"""Loads QA-authored data files: data/common.yaml and data/env/<env>.yaml.

Shape (both files): a dict of operationId -> {field_path: value}, e.g.

    createWidget:
      body.app_id: app_123
      query.limit: 5

Environment data overrides common data per (operationId, field_path) --
see the value-precedence order in baseline/builder.py.

Like qa.yaml/resources.yaml/cases/*.yaml, a value here may be written as
${secret:NAME} or ${env:NAME} to resolve from an environment variable at
load time (see config/secrets.py) -- e.g. a header field that needs a
DIFFERENT credential than the environment's own default headers:

    onboardTenant:
      header.X-ScendQR-Onboarding-Key: ${secret:SCENDQR_ONBOARDING_KEY}

A ${secret:...} value is never written back out anywhere; only its absence
is ever reported, the same guarantee config/secrets.py gives everywhere
else. Unlike qa.yaml/resources.yaml/cases, a missing secret here raises
immediately (QADataError) rather than joining a multi-error lint pass --
`qa lint` does not currently load data/*.yaml at all, so there is no
existing "report every error in one pass" run for this file to join.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..safe_input import CONFIG_LIMITS, SafeInputError, load_document
from ..config.local_secrets import LocalSecretsError, load_local_secrets
from ..config.secrets import resolve_secrets


class QADataError(Exception):
    """A data/*.yaml file referenced a secret/env var that isn't set."""


@dataclass
class QAData:
    common: dict[str, dict[str, Any]] = field(default_factory=dict)
    common_label: str = "data/common.yaml"
    env: dict[str, dict[str, Any]] = field(default_factory=dict)
    env_label: str = ""

    def explicit_fields_for(self, operation_id: str) -> set[str]:
        """Every field path explicitly supplied (common or env) for this operation."""
        return set(self.common.get(operation_id, {}).keys()) | set(
            self.env.get(operation_id, {}).keys()
        )


def _load_data_file(
    path: Path, file_label: str, local_secrets: dict[str, str]
) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = load_document(path, CONFIG_LIMITS, label=file_label, reject_leading_zero_numbers=True)
    except SafeInputError as exc:
        raise QADataError(str(exc)) from exc
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise QADataError(f"{file_label}: must be a mapping of operationId -> fields, not a {type(raw).__name__}")
    for operation_id, fields in raw.items():
        if not isinstance(fields, dict):
            raise QADataError(f"{file_label}: {operation_id!r} must map field paths to values (for example body.name: x), not a {type(fields).__name__}")

    resolution = resolve_secrets(raw, file_label, local_secrets)
    if resolution.errors:
        lines = "\n".join(f"  - {e}" for e in resolution.errors)
        raise QADataError(f"{file_label}: {len(resolution.errors)} error(s):\n{lines}")
    return resolution.resolved


def load_qa_data(project_dir: Path | str, environment: str) -> QAData:
    project_dir = Path(project_dir)
    try:
        local_secrets = load_local_secrets(project_dir)
    except LocalSecretsError as exc:
        raise QADataError(str(exc)) from exc
    common_path = project_dir / "data" / "common.yaml"
    env_path = project_dir / "data" / "env" / f"{environment}.yaml"
    common_label = "data/common.yaml"
    env_label = f"data/env/{environment}.yaml"
    return QAData(
        common=_load_data_file(common_path, common_label, local_secrets),
        common_label=common_label,
        env=_load_data_file(env_path, env_label, local_secrets),
        env_label=env_label,
    )
