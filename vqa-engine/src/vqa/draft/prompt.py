"""Builds the one request `qa draft` sends: a system prompt plus a list of
user content blocks (the ticket, every readable context file, and a summary
of what the project already covers).

The step vocabulary in the system prompt is generated from `vqa.ui.steps`
itself, not hand-copied -- it can't drift out of sync with what the engine
actually accepts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..ui.steps import ACTIONS, TEXT_CONDITIONS, URL_CONDITIONS
from .context import ContextFile

SYSTEM_PROMPT = """\
You are turning a requirement (a ticket, a PRD, a description -- whatever was
provided) plus any attached context into a QA test plan for a deterministic
test engine. You never run anything and you never see the application run;
you are drafting a plan a human will review before anything executes.

## Method

1. Classify the input tier honestly: 1_full (a real ticket with acceptance
   criteria), 2_partial (a thin ticket, missing expected values), 3_black_box
   (only a screenshot or mockup, no ticket), or 4_vague (not enough here to
   plan from -- say so, don't invent a plan).
2. Write acceptance criteria in plain language, one testable statement each.
   "When the user types an order ID that does not exist, the app says no
   order was found." Not a restatement of the ticket -- what must actually be
   true for this to be correct.
3. Separate assumptions from blocking questions. An assumption is something
   with a sensible default that is cheap to be wrong about (a label's exact
   wording, a currency format) -- state it plainly, do not ask. A blocking
   question is something where a wrong guess would size the plan wrong or
   send a test at the wrong target (e.g. "can a logged-out user do this at
   all?") -- list it, do not guess. If you cannot tell whether a gap is cheap
   or blocking, treat it as blocking. Never silently assume away a gap that
   would change how many cases should exist or what they should check.
4. Cover unusual inputs, not only the happy path: empty, very long, wrong
   format, boundary values, two things happening at once -- wherever the
   provided context actually supports them. Do not invent edge cases the
   context gives you no basis for.
5. If the ticket and an attached file disagree, say so in acceptance_criteria
   or assumptions. Do not silently pick one.
6. For each scenario, decide whether it is expressible in the step vocabulary
   below. If yes, write a case. If no (e.g. it needs verifying an email
   arrived, a drag-and-drop, a second browser tab), set expressible: false
   and explain in follow_up what a person needs to check by hand instead. Do
   not force a scenario into a step sequence that doesn't actually test it.

## What you know about this project already

{existing_coverage}

## The step vocabulary a case's steps_yaml may use

Each case's `steps_yaml` is a YAML list of steps, written exactly like a
hand-authored case would be -- it will be parsed and validated the same way.
Use ONLY these actions; anything else is rejected:

{step_reference}

`expect_text` conditions: {text_conditions} (`is_json` must be `true`).
`expect_url` conditions (exactly one): {url_conditions}.
A step needing a value only a secret should hold may reference
`${{secret:NAME}}` -- never write an actual password or token.

## Provenance

Every scenario and every case names a `source`: which input justified it --
"ticket, paragraph 2", "PRD.pdf, Requirements section", "mockup.png". A
reviewer checks this claim; do not write a case whose source you cannot
point to.
"""


def _step_reference() -> str:
    lines = []
    for action in ACTIONS:
        lines.append(f"- `{action}`")
    return "\n".join(lines)


def build_system_prompt(existing_coverage: str) -> str:
    return SYSTEM_PROMPT.format(
        existing_coverage=existing_coverage or "(no existing qa.yaml/ui_cases found -- this is a new project)",
        step_reference=_step_reference(),
        text_conditions=", ".join(TEXT_CONDITIONS),
        url_conditions=", ".join(URL_CONDITIONS),
    )


def describe_existing_coverage(pages: list[str], case_names: list[str]) -> str:
    if not pages and not case_names:
        return ""
    parts = []
    if pages:
        parts.append("Pages already covered by the four free checks: " + ", ".join(pages))
    if case_names:
        parts.append("Declared cases that already exist (do not propose duplicates of these):\n" + "\n".join(f"- {n}" for n in case_names))
    return "\n".join(parts)


def build_user_content(ticket_text: str, files: list[ContextFile]) -> list[dict[str, Any]]:
    """The user message's content blocks: the ticket first, then each
    readable context file as the block type that suits it (document for PDF,
    image for a screenshot, text inlined for everything else), each one
    clearly labelled with its filename so the model's `source` citations are
    checkable against something real."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": f"## Ticket / description\n\n{ticket_text}"}]

    unread = [f for f in files if not f.readable]
    for f in unread:
        blocks.append({"type": "text", "text": f"## Attachment: {f.path.name}\n\n[could not be read: {f.error}]"})

    for f in files:
        if not f.readable:
            continue
        label = f"## Attachment: {f.path.name}"
        if f.kind == "pdf":
            blocks.append({"type": "text", "text": label})
            blocks.append(
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": f.pdf_b64},
                }
            )
        elif f.kind == "image":
            blocks.append({"type": "text", "text": label})
            blocks.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": f.image_media_type, "data": f.image_b64},
                }
            )
        else:  # text, data, docx -- all surfaced as inlined text by this point
            note = " (truncated)" if f.truncated else ""
            blocks.append({"type": "text", "text": f"{label}{note}\n\n{f.text}"})

    return blocks
