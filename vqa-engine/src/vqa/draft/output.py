"""Writes a draft run's output: `PLAN.md` (always, the thing a person reviews
and the record of what was proposed) and, only once approved,
`ui_cases/drafted.yaml` (the actual case file -- staged, never written
straight into the project's live `ui_cases/`).

Promotion -- moving a reviewed draft into the real `ui_cases/` -- is a
separate, deliberate act (`qa draft promote`), never automatic.
"""

from __future__ import annotations

import getpass
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from .cases import RejectedCase, ValidatedCase
from .context import ContextFile
from .schema import TIER_LABELS, DraftResponse


def draft_folder_name(when: datetime, username: Optional[str] = None) -> str:
    username = username or getpass.getuser()
    return f"{when:%Y-%m-%d_%H%M%S}_{username}"


@dataclass
class DraftRun:
    draft_dir: Path
    response: DraftResponse
    valid_cases: list[ValidatedCase]
    rejected_cases: list[RejectedCase]
    files_read: list[ContextFile]
    model: str


def write_plan(run: DraftRun) -> Path:
    run.draft_dir.mkdir(parents=True, exist_ok=True)
    path = run.draft_dir / "PLAN.md"
    path.write_text(_render_plan(run), encoding="utf-8")
    return path


def _render_plan(run: DraftRun) -> str:
    r = run.response
    lines: list[str] = []
    lines.append(f"# Draft plan -- {run.draft_dir.name}")
    lines.append("")
    lines.append(f"Model: `{run.model}`")
    lines.append(f"Input tier: **{TIER_LABELS.get(r.tier, r.tier)}**")
    lines.append(f"\n{r.tier_reason}\n")

    lines.append("## Files read")
    for f in run.files_read:
        if f.readable:
            lines.append(f"- {f.path} ({f.kind})")
        else:
            lines.append(f"- {f.path} ({f.kind}) -- **not read**: {f.error}")

    lines.append("\n## Acceptance criteria")
    for ac in r.acceptance_criteria:
        lines.append(f"- {ac}")

    if r.assumptions:
        lines.append("\n## Assumptions (stated, not blocking)")
        for a in r.assumptions:
            lines.append(f"- {a}")

    if r.blocking_questions:
        lines.append("\n## BLOCKING questions -- nothing is drafted past this until these are answered")
        for q in r.blocking_questions:
            lines.append(f"- {q}")

    lines.append("\n## Scenarios")
    for s in r.scenarios:
        tag = "expressible" if s.expressible else "NEEDS MANUAL FOLLOW-UP"
        lines.append(f"\n### {s.index}. {s.name} [{tag}]")
        lines.append(f"{s.description}")
        lines.append(f"Source: {s.source}")
        if s.follow_up:
            lines.append(f"Follow-up: {s.follow_up}")

    if run.valid_cases:
        lines.append("\n## Cases proposed (valid -- will be drafted on approval)")
        for c in run.valid_cases:
            lines.append(f"- scenario {c.scenario_index}: **{c.name}** ({c.page}, {c.step_count} step(s)) -- source: {c.source}")
            for a in c.assumptions:
                lines.append(f"  - assumption: {a}")

    if run.rejected_cases:
        lines.append("\n## Cases proposed but rejected by validation (not drafted)")
        for c in run.rejected_cases:
            lines.append(f"- scenario {c.scenario_index}: **{c.name}** -- {c.reason}")

    return "\n".join(lines) + "\n"


def write_cases(run: DraftRun) -> Optional[Path]:
    """Only called after explicit approval. Returns None if there's nothing
    valid to write (every proposed case was rejected or there were none)."""
    if not run.valid_cases:
        return None
    ui_cases_dir = run.draft_dir / "ui_cases"
    ui_cases_dir.mkdir(parents=True, exist_ok=True)
    path = ui_cases_dir / "drafted.yaml"
    path.write_text(_render_cases_yaml(run.valid_cases), encoding="utf-8")
    return path


def _render_cases_yaml(cases: list[ValidatedCase]) -> str:
    parts: list[str] = [
        "# Drafted by `qa draft`. Every case below was validated the same way a",
        "# hand-written one is (UICaseDef / normalize_step) -- nothing here is",
        "# special-cased. Review it like you would review a colleague's PR, then",
        "# `qa draft promote` it into the real ui_cases/ when it's ready.",
        "",
    ]
    for c in cases:
        parts.append(f"# Source: {c.source}")
        for a in c.assumptions:
            parts.append(f"# Assumption: {a}")
        # steps_yaml is already a valid, indented YAML list -- reuse it as-is
        # rather than re-serializing the normalized/internal step shape,
        # which uses different keys than the authoring syntax this must stay in.
        steps_block = "\n".join("  " + line if line.strip() else line for line in c.steps_yaml.strip("\n").splitlines())
        parts.append(f"- name: {_yaml_str(c.name)}")
        parts.append(f"  page: {_yaml_str(c.page)}")
        parts.append("  steps:")
        parts.append(steps_block)
        parts.append("")
    return "\n".join(parts) + "\n"


def _yaml_str(value: str) -> str:
    # A double-quoted JSON string is valid YAML flow scalar syntax. Dumping
    # via yaml.safe_dump() instead would work too, but PyYAML always appends
    # a "..." document-end marker when the root node is a bare scalar --
    # harmless on its own, but it corrupts this value's place inside the
    # surrounding hand-built YAML list.
    import json

    return json.dumps(value)


def promote(draft_dir: Path, into: Path, force: bool = False) -> list[Path]:
    """Copies drafted.yaml into the project's real ui_cases/ directory. A
    deliberate, separate act -- never run automatically."""
    src = draft_dir / "ui_cases" / "drafted.yaml"
    if not src.is_file():
        raise FileNotFoundError(f"no drafted cases at {src} -- nothing to promote")
    into.mkdir(parents=True, exist_ok=True)
    dest = into / f"from_draft_{draft_dir.name}.yaml"
    if dest.exists() and not force:
        raise FileExistsError(f"{dest} already exists -- pass force=True to overwrite")
    dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return [dest]
