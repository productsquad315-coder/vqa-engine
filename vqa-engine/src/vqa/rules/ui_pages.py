"""U1-U4 -- zero-authoring browser checks, generated per page from qa.yaml's
`ui.pages` (the UI counterpart of the spec-derived API rules: nothing for a
QA engineer to write).

  U1 loads             -- the page's own document returns a non-error status
  U2 console_errors    -- loading it logs no JavaScript errors / uncaught exceptions
  U3 failed_requests   -- nothing the page requests (scripts, images, API
                          calls) fails or returns 4xx/5xx
  U4 accessibility     -- no axe-core violations at or above the configured
                          impact (only if `ui.a11y` is on, the default)

Each check is its own test with its own fresh page load, so one problem
never hides another and a failure names exactly what broke. Like G7/G9
these are plan-time recipes; the browser work happens in execution/ui.py.
"""

from __future__ import annotations

import re
from typing import Optional

from ..config import UIConfig
from .model import RuleResult, TestDefinition

CHECKS: tuple[tuple[str, str], ...] = (
    ("U1", "loads"),
    ("U2", "console_errors"),
    ("U3", "failed_requests"),
    ("U4", "accessibility"),
)


def page_slug(page: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", page.strip("/").lower()).strip("_")
    return slug or "root"


def device_slug(device: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", device.lower()).strip("_")


def generate(ui: UIConfig | None) -> RuleResult:
    result = RuleResult()
    if ui is None:
        return result

    # Empty ui.devices keeps today's test_ids exactly as they were (a single
    # implicit None "device" -- no suffix, no change for any existing project).
    devices: list[Optional[str]] = list(ui.devices) if ui.devices else [None]

    for page in ui.pages:
        anonymous = page in ui.anonymous_pages
        for device in devices:
            suffix = f".{device_slug(device)}" if device else ""
            for rule, check in CHECKS:
                if check == "accessibility" and not ui.a11y:
                    continue
                result.tests.append(
                    TestDefinition(
                        test_id=f"ui.page.{page_slug(page)}.{check}{suffix}",
                        operation_id=f"ui:{page}",
                        rule=rule,
                        request={},
                        expected_status=None,
                        metadata={"kind": "ui_page", "page": page, "check": check, "anonymous": anonymous, "device": device},
                    )
                )
    return result
