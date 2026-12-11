"""The compiled, ordered, ID'd test list -- "the plan"."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ..atomic_io import write_text_atomic
from ..rules.model import SkipRecord, TestDefinition


@dataclass
class Plan:
    tests: list[TestDefinition] = field(default_factory=list)
    skips: list[SkipRecord] = field(default_factory=list)
    # "observe" is the default and is never serialized, so default plans stay
    # byte-identical; only a non-default profile is recorded in the header.
    profile: str = "observe"

    def counts(self) -> dict[str, int]:
        counter: Counter[str] = Counter()
        for t in self.tests:
            if t.blocked:
                counter["blocked"] += 1
                continue
            key = {
                "G1": "happy",
                "G2": "boundary",
                "G3": "required_missing",
                "G6": "invalid_value",
                "G7": "cross_tenant",
                "G8": "idempotency",
                "G9": "partial_failure",
                "G10": "doc_example",
                "G12": "malformed_body",
                "G13": "auth_enforcement",
                "G14": "lifecycle",
                "G15": "pagination",
                "G16": "async_job",
                "G17": "rate_limit",
                "G18": "collection_invariant",
                "G19": "transition",
                "G20": "method_enforcement",
                "G21": "openapi_link",
                "U1": "ui_page",
                "U2": "ui_page",
                "U3": "ui_page",
                "U4": "ui_page",
                "U5": "ui_page",
                "U6": "ui_page",
                "U7": "ui_page",
            }.get(t.rule, t.rule)
            counter[key] += 1
        return dict(counter)

    def to_json_dict(self) -> dict:
        payload = {
            "tests": [t.to_json_dict() for t in self.tests],
            "skips": [s.to_json_dict() for s in self.skips],
        }
        if self.profile != "observe":
            payload["profile"] = self.profile
        return payload


def write_plan_json(plan: Plan, path: Path, secret_values: dict[str, str] | None = None) -> None:
    """Pure JSON, sorted keys, no timestamps -- byte-identical given identical inputs.

    ``secret_values`` (resolved value -> ``${secret:NAME}`` token) masks credentials
    for a plan that is only *displayed* (`qa plan`). The plan that `qa run`
    executes is written unmasked because the runner reads its requests from it."""
    path = Path(path)
    payload = plan.to_json_dict()
    if secret_values:
        from .lockfile import mask_secrets

        payload = mask_secrets(payload, secret_values)
    text = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True)
    write_text_atomic(path, text + "\n")
