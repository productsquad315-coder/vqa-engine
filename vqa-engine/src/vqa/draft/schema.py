"""The structured shape `qa draft`'s one model call must return.

Passed as `output_format=DraftResponse` to `client.messages.parse()`, so the
SDK validates the response against this schema itself -- no free-text
parsing, no "find the JSON in the response" fragility.

A case's `steps_yaml` is a YAML *string* (the steps list only, in VQA's own
step syntax -- `- fill: {...}` etc.), not a nested object. The alternative --
modeling every step action as its own typed field -- would force an
open-ended, heterogeneous structure into a strict JSON schema, which doesn't
hold up well. A YAML string keeps the schema simple and lets
`cases.py` validate it with the exact same `normalize_step`/`UICaseDef`
machinery a hand-written case goes through -- the model's output gets no
special trust a person's YAML wouldn't get either.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel

InputTier = Literal["1_full", "2_partial", "3_black_box", "4_vague"]


class ScenarioOut(BaseModel):
    index: int
    name: str
    description: str
    # Which input justified this scenario -- "ticket, paragraph 2",
    # "PRD.pdf, Requirements section", "mockup.png" -- so a reviewer can
    # check the claim instead of trusting it.
    source: str
    # False means: a real scenario, but not expressible in VQA's current step
    # vocabulary (e.g. it needs a drag-and-drop, or verifying an email
    # arrived) -- flagged for a human, never forced into a bad approximation.
    expressible: bool
    follow_up: Optional[str] = None


class DraftCaseOut(BaseModel):
    scenario_index: int
    name: str
    page: str
    steps_yaml: str
    source: str
    assumptions: list[str] = []


class DraftResponse(BaseModel):
    tier: InputTier
    tier_reason: str
    acceptance_criteria: list[str]
    # Cheap-to-be-wrong-about gaps: stated here, not asked about.
    assumptions: list[str]
    # Gaps where a wrong guess would size the plan wrong: nothing is drafted
    # past this until these are answered.
    blocking_questions: list[str]
    scenarios: list[ScenarioOut]
    cases: list[DraftCaseOut]


TIER_LABELS: dict[InputTier, str] = {
    "1_full": "1 full (ticket with acceptance criteria)",
    "2_partial": "2 partial (thin ticket, no expected values)",
    "3_black_box": "3 black-box (screenshots/mockup only, no ticket)",
    "4_vague": "4 vague (not enough to plan from)",
}
