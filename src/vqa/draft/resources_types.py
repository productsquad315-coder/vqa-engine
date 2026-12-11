"""Plain data shapes shared by `resources_prompt.py` and `resources.py`.

Kept separate from both so neither module needs to import the other just to
share a dataclass.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional


@dataclass(frozen=True)
class FixtureCandidate:
    """One ambiguous create/read fixture link offered to the model for a
    second opinion -- either `plan/fixture_proposals.py`'s own
    ``unreviewed_low_confidence`` tier (one create, an unconfirmed id field)
    or a genuinely rejected candidate whose only problem was picking which of
    several POSTs on one collection is the real create."""

    identifier: str
    kind: Literal["low_confidence", "ambiguous_create"]
    name: str
    read_operation: str
    path_parameter: str
    collection_path: str
    candidate_creates: tuple[str, ...]
    current_guess_id_field: Optional[str]
    reason: str


@dataclass(frozen=True)
class AuthRequirement:
    """One exactly-one, non-optional security requirement that this
    engine's own deterministic resolver (`contract/loader.py`'s
    `_resolve_auth_headers`) could not map to a header it knows how to
    manipulate -- oauth2, openIdConnect, an apiKey in query/cookie, or an
    unsupported `http` scheme."""

    identifier: str
    scheme_names: tuple[str, ...]
    schemes: dict  # scheme name -> its raw OpenAPI securityScheme declaration
    operation_ids: tuple[str, ...]


@dataclass(frozen=True)
class AIResolvedFixture:
    candidate: FixtureCandidate
    proposal: Any  # plan.fixture_proposals.FixtureProposal; typed loosely to avoid a cross-import cycle
    reasoning: str


@dataclass(frozen=True)
class DeclinedFixture:
    candidate: FixtureCandidate
    reasoning: str


@dataclass(frozen=True)
class AIResolvedAuth:
    requirement: AuthRequirement
    header_name: str
    shape_hint: str
    reasoning: str


@dataclass(frozen=True)
class DeclinedAuth:
    requirement: AuthRequirement
    reasoning: str
