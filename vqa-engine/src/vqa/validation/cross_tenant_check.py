"""G7 -- Cross-tenant isolation check: compares a REAL tenant-B read of
tenant-A's resource against a REFERENCE read (tenant A reading a genuinely
nonexistent id, via the same operation). Isolation holds when the two are
indistinguishable: same status, same top-level body shape.

Deliberately does NOT assert an exact status/body (there's no single
"correct" not-found response to hardcode -- that's project-specific) --
the reference call establishes what "doesn't exist" looks like for THIS
project, THIS run, and the actual call is checked against it. A leak shows
up as either a different status (actual=200 where reference=404) or a
same-status body with different keys (e.g. real resource fields present
instead of an error envelope's).
"""

from __future__ import annotations

from typing import Optional

from ..execution.transport import Response
from .model import CheckResult, FailureCategory


def check_cross_tenant_isolation(reference: Optional[Response], actual: Optional[Response]) -> CheckResult:
    if reference is None or actual is None:
        return CheckResult.fail(
            FailureCategory.EXPECTATION,
            "no response captured for the cross-tenant isolation comparison",
            expected=None,
            actual=None,
        )

    if reference.status != actual.status:
        return CheckResult.fail(
            FailureCategory.EXPECTATION,
            f"tenant B's read returned HTTP {actual.status}, but reading a genuinely nonexistent "
            f"resource returns HTTP {reference.status} -- this status difference alone leaks that "
            f"the resource exists",
            field_path="status",
            expected=reference.status,
            actual=actual.status,
        )

    reference_keys = sorted(reference.body.keys()) if isinstance(reference.body, dict) else None
    actual_keys = sorted(actual.body.keys()) if isinstance(actual.body, dict) else None
    if reference_keys != actual_keys:
        return CheckResult.fail(
            FailureCategory.EXPECTATION,
            f"tenant B's response body has a different shape than a genuine not-found response "
            f"(same HTTP {actual.status}) -- expected keys {reference_keys}, got {actual_keys} -- "
            f"likely leaking real data",
            field_path="body",
            expected=reference_keys,
            actual=actual_keys,
        )

    return CheckResult.ok()
