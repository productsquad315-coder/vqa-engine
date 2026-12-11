"""G5 -- Latency: always recorded; fails only if a per-operation threshold is
configured AND exceeded."""

from __future__ import annotations

from typing import Optional

from .model import CheckResult, FailureCategory


def check_latency(elapsed_ms: float, threshold_ms: Optional[float]) -> CheckResult:
    if threshold_ms is None:
        return CheckResult.ok(elapsed_ms=elapsed_ms, threshold_ms=None)
    if elapsed_ms <= threshold_ms:
        return CheckResult.ok(elapsed_ms=elapsed_ms, threshold_ms=threshold_ms)
    return CheckResult.fail(
        FailureCategory.LATENCY,
        reason=f"latency {elapsed_ms:.1f}ms exceeded threshold {threshold_ms:.1f}ms",
        expected=threshold_ms,
        actual=elapsed_ms,
    )
