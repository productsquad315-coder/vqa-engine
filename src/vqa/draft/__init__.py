"""`qa draft-setup` -- the one deliberate exception to this engine's "no AI at
run time" rule.

Every other command (lint/plan/run/describe/suggest-fixtures) is offline and
deterministic. This package turns an OpenAPI/Swagger contract's genuinely
ambiguous fixture (create -> read) links and unresolved authentication
requirements -- the ones the deterministic `plan/fixture_proposals.py` pass
could not safely resolve on its own -- into a DRAFT `resources.proposed.yaml`
section and a commented `qa.yaml` auth-header hint, for a human to review and
copy in by hand. Nothing here is ever active or executable on its own: see
`cli.py`'s `_cmd_draft_setup` for the only code path that writes these draft
files, and `resources.py` for why every AI-resolved entry stays pinned to the
engine's own lowest-confidence review tier.

Nothing in `vqa.draft` is imported by the rest of the engine except
`vqa.plan.fixture_proposals` (to reuse the exact same deterministic pass and
resource-naming convention `qa suggest-fixtures` already uses).
"""
