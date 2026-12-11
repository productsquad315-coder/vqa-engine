"""Plan lockfile: `plan.lock.json`, committed at the project root (unlike
plan.json/results.json under runs/, which are gitignored, ephemeral
per-run artifacts).

Direct answer to a V1 non-goal ("Plan lockfile / plan diff -- spec churn
causes confusion about which tests changed"): rather than depend on
`oasdiff` (rejected in V1 -- see the build doc's dependency table) to diff
the SPEC, this diffs the compiled PLAN itself -- the same byte-identical,
deterministic plan.json the engine already produces. That's a strictly
more useful comparison anyway: a plan can change because the spec changed,
because qa.yaml/resources.yaml changed, or because someone edited a
declared case -- a QA engineer doesn't care which layer moved, they care
"did the test list I'm about to run change since I last accepted it."

Workflow: `qa plan --lock` writes/updates the lockfile as the new accepted
baseline. Every `qa plan` (and `qa run`) after that compares the freshly
built plan against it and reports what moved -- informational, never a
hard failure (unlike the Coverage Gate): spec churn is expected over a
project's life, the point is visibility, not a gate nobody asked for.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..atomic_io import advisory_lock, write_text_atomic
from .model import Plan, write_plan_json

LOCK_FILENAME = "plan.lock.json"


@dataclass(frozen=True)
class PlanDiff:
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    unchanged_count: int = 0

    @property
    def has_drift(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def summary_line(self) -> str:
        if not self.has_drift:
            return f"plan matches the locked baseline ({self.unchanged_count} test(s))"
        parts = []
        if self.added:
            parts.append(f"{len(self.added)} added")
        if self.removed:
            parts.append(f"{len(self.removed)} removed")
        if self.changed:
            parts.append(f"{len(self.changed)} changed")
        return f"plan differs from the locked baseline: {', '.join(parts)} ({self.unchanged_count} unchanged)"

    def detail_lines(self, limit: int = 20) -> list[str]:
        lines: list[str] = []
        for label, ids in (("+ added", self.added), ("- removed", self.removed), ("~ changed", self.changed)):
            for test_id in ids[:limit]:
                lines.append(f"  {label}: {test_id}")
            if len(ids) > limit:
                lines.append(f"  ... and {len(ids) - limit} more {label.split()[-1]}")
        return lines


def lock_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / LOCK_FILENAME


class LockfileError(Exception):
    """plan.lock.json exists but cannot be read as a lockfile."""


def load_lock(path: Path) -> Optional[dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        # utf-8-sig: Windows editors commonly save JSON with a BOM.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise LockfileError(
            f"{path.name} is unreadable ({exc}). Fix or delete it, or run `qa plan --lock` to rewrite it from the current plan."
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
        raise LockfileError(
            f"{path.name} is not a plan lockfile (no `tests` section). Delete it or run `qa plan --lock` to rewrite it."
        )
    return data


def mask_secrets(node: Any, secret_values: Optional[dict[str, str]]) -> Any:
    """Replace every resolved ``${secret:NAME}`` value inside a JSON-able
    structure with its token. The lockfile is committed to version control, so
    a credential that a declared case pulled in from the environment must never
    land in it; masking both sides of a diff also keeps ``qa plan`` (unresolved
    tokens) and ``qa run`` (resolved values) from reporting phantom drift."""
    pairs = sorted(
        ((value, token) for value, token in (secret_values or {}).items() if len(value) >= 4),
        key=lambda pair: -len(pair[0]),
    )
    if not pairs:
        return node

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            for secret, token in pairs:
                value = value.replace(secret, token)
            return value
        if isinstance(value, dict):
            return {walk(k): walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return walk(node)


def unmask_secrets(node: Any, secret_values: Optional[dict[str, str]]) -> Any:
    """Inverse of :func:`mask_secrets`: put each ``${secret:NAME}`` token back
    to its resolved value, in memory only, just before a request is sent."""
    pairs = [(token, value) for value, token in (secret_values or {}).items() if len(value) >= 4]
    if not pairs:
        return node

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            for token, secret in pairs:
                value = value.replace(token, secret)
            return value
        if isinstance(value, dict):
            return {walk(k): walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return walk(node)


def write_lock(plan: Plan, path: Path, secret_values: Optional[dict[str, str]] = None) -> None:
    """Replace the lockfile atomically; concurrent writers take turns (a
    reader always sees either the old or the new complete file)."""
    path = Path(path)
    with advisory_lock(path.with_name(path.name + ".lock"), purpose="writing " + path.name):
        _write_lock_unlocked(plan, path, secret_values)


def _write_lock_unlocked(plan: Plan, path: Path, secret_values: Optional[dict[str, str]]) -> None:
    if not secret_values:
        write_plan_json(plan, path)
        return
    path = Path(path)
    text = json.dumps(mask_secrets(plan.to_json_dict(), secret_values), sort_keys=True, indent=2, ensure_ascii=True)
    write_text_atomic(path, text + "\n")


def diff_plan(
    plan: Plan, locked: Optional[dict[str, Any]], secret_values: Optional[dict[str, str]] = None
) -> Optional[PlanDiff]:
    """None means "no lockfile to compare against" -- distinct from a
    PlanDiff with no drift, so callers can tell "never locked" apart from
    "locked and unchanged"."""
    if locked is None:
        return None
    current_by_id = {t.test_id: t.to_json_dict() for t in plan.tests}
    return diff_plan_dicts(current_by_id, locked, secret_values)


def diff_plan_dicts(
    current_by_id: dict[str, dict[str, Any]],
    locked: dict[str, Any],
    secret_values: Optional[dict[str, str]] = None,
) -> PlanDiff:
    """Same comparison as `diff_plan`, but takes the current plan already
    as {test_id: test_dict} -- for a caller (e.g. orchestrate.py) that has
    plan.json's already-written JSON on hand rather than a live Plan
    object."""
    current_by_id = mask_secrets(current_by_id, secret_values)
    locked_by_id = {t["test_id"]: t for t in locked.get("tests", [])}

    current_ids = set(current_by_id)
    locked_ids = set(locked_by_id)

    added = sorted(current_ids - locked_ids)
    removed = sorted(locked_ids - current_ids)
    both = current_ids & locked_ids
    changed = sorted(tid for tid in both if current_by_id[tid] != locked_by_id[tid])
    unchanged_count = len(both) - len(changed)

    return PlanDiff(added=tuple(added), removed=tuple(removed), changed=tuple(changed), unchanged_count=unchanged_count)
