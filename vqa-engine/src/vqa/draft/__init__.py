"""`qa draft` -- the one deliberate exception to this engine's "no AI at run
time" rule.

Every other command (lint/plan/run/describe) is offline and deterministic.
This package turns a ticket plus whatever was handed over with it (a PRD, a
screenshot, a sample API response, an existing spec) into a DRAFT declared UI
case -- something a person reviews once, in `drafts/<id>/`, and approves. From
that point on it is an ordinary hand-written-looking `ui_cases/*.yaml` file;
`qa lint`/`qa plan`/`qa run` never know or care that it started as a draft,
and never import anything from this package. See docs/QA_DRAFT_DESIGN.md for
the full design.

Nothing in `vqa.draft` is imported by the rest of the engine, and nothing in
the rest of the engine is imported here except `vqa.config` (to validate a
proposed case the same way a hand-written one is validated) and `vqa.ui.steps`
(the step vocabulary a draft is restricted to).
"""
