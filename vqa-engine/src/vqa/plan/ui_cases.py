"""Turns declared UI cases (ui_cases/*.yaml) into plan entries.

IDs: ui_case.<file>.<slug>, files alphabetical, cases in file order -- the
same deterministic ordering rule API declared cases follow. The steps travel
inside the plan entry's `request`, still as the literal `${secret:NAME}`
tokens the YAML contained (resolved only at run time; see execution/ui.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from ..config import case_slug
from ..rules.model import RuleResult, TestDefinition
from ..rules.ui_pages import device_slug, page_slug

if TYPE_CHECKING:
    from ..config import LoadedUICases, UIConfig


def build_ui_case_tests(ui_cases: "LoadedUICases", ui: Optional["UIConfig"] = None) -> RuleResult:
    result = RuleResult()
    # Empty ui.devices (or no ui config at all) keeps today's test_ids exactly
    # as they were -- a single implicit None "device", no suffix.
    devices: list[Optional[str]] = list(ui.devices) if ui and ui.devices else [None]

    for filename, case in ui_cases.iter_in_order():
        file_stem = filename.rsplit(".", 1)[0]
        for device in devices:
            suffix = f".{device_slug(device)}" if device else ""
            result.tests.append(
                TestDefinition(
                    test_id=f"ui_case.{file_stem}.{case_slug(case.name)}{suffix}",
                    operation_id=f"ui:{case.page}",
                    rule="ui_case",
                    request={"page": case.page, "steps": case.steps},
                    expected_status=None,
                    metadata={
                        "kind": "ui_case",
                        "case_name": case.name,
                        "page": case.page,
                        "page_slug": page_slug(case.page),
                        "repeat": case.repeat,
                        "required_passes": case.required_passes,
                        "anonymous": case.anonymous,
                        "device": device,
                        "source": case.source,
                    },
                )
            )
    return result
