"""Validates every model-proposed case through the exact same machinery a
hand-written `ui_cases/*.yaml` entry goes through: `UICaseDef`, which itself
calls `normalize_step` on every step. A proposed case gets no special trust --
if it doesn't validate (a hallucinated action, a malformed selector block,
whatever), it's downgraded to "needs manual follow-up" with the real
validation error attached, never silently dropped and never written out as
YAML that would fail `qa lint` the moment someone touched it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import yaml
from pydantic import ValidationError

from ..config.models import UICaseDef
from .schema import DraftResponse


@dataclass
class ValidatedCase:
    scenario_index: int
    name: str
    page: str
    step_count: int
    steps_yaml: str  # the model's original YAML text -- what actually gets written out
    source: str
    assumptions: list[str] = field(default_factory=list)


@dataclass
class RejectedCase:
    scenario_index: int
    name: str
    source: str
    reason: str


def validate_cases(response: DraftResponse) -> tuple[list[ValidatedCase], list[RejectedCase]]:
    valid: list[ValidatedCase] = []
    rejected: list[RejectedCase] = []
    for raw in response.cases:
        try:
            steps = yaml.safe_load(raw.steps_yaml)
            if not isinstance(steps, list) or not steps:
                raise ValueError(f"steps_yaml must parse to a non-empty YAML list, got {steps!r}")
            case = UICaseDef(name=raw.name, page=raw.page, steps=steps, source=raw.source)
        except (yaml.YAMLError, ValidationError, ValueError) as exc:
            rejected.append(
                RejectedCase(scenario_index=raw.scenario_index, name=raw.name, source=raw.source, reason=str(exc))
            )
            continue
        valid.append(
            ValidatedCase(
                scenario_index=raw.scenario_index,
                name=case.name,
                page=case.page,
                step_count=len(case.steps),
                steps_yaml=raw.steps_yaml,
                source=raw.source,
                assumptions=raw.assumptions,
            )
        )
    return valid, rejected
