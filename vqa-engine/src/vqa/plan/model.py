"""The compiled, ordered, ID'd test list -- "the plan"."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ..rules.model import SkipRecord, TestDefinition


@dataclass
class Plan:
    tests: list[TestDefinition] = field(default_factory=list)
    skips: list[SkipRecord] = field(default_factory=list)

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
                "U1": "ui_page",
                "U2": "ui_page",
                "U3": "ui_page",
                "U4": "ui_page",
            }.get(t.rule, t.rule)
            counter[key] += 1
        return dict(counter)

    def to_json_dict(self) -> dict:
        return {
            "tests": [t.to_json_dict() for t in self.tests],
            "skips": [s.to_json_dict() for s in self.skips],
        }


def write_plan_json(plan: Plan, path: Path) -> None:
    """Pure JSON, sorted keys, no timestamps -- byte-identical given identical inputs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(plan.to_json_dict(), sort_keys=True, indent=2, ensure_ascii=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.write("\n")
