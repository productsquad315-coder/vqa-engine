"""The structured shape `qa draft-setup`'s one model call must return.

Passed as ``output_format=ResourcesDraftResponse`` to `.client.draft()` --
the SDK validates the response itself, no free-text parsing.

Two independent, optional lists: resolving ambiguous fixture (create/read)
links is a different question from naming an unresolved auth header, and a
response may answer only one of them. Everything here is a *proposal*; see
`resources.py` for the deterministic boundary check every entry must pass
before it is ever written to a draft file, let alone `resources.yaml`.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class FixtureResolutionOut(BaseModel):
    """One answer to one ambiguous create/read fixture link.

    ``identifier`` must echo exactly one of the candidate ids this engine
    supplied in the prompt -- the model never gets to invent a new candidate,
    only resolve or decline one it was shown.
    """

    identifier: str = Field(min_length=1)
    # False means: the schema genuinely gives no reliable signal -- say so,
    # do not guess. A wrong guess here could point a destructive test (a
    # DELETE) at the wrong record.
    resolvable: bool
    create_operation: Optional[str] = None
    read_operation: Optional[str] = None
    id_field: Optional[str] = None
    reasoning: str = Field(min_length=1)


class AuthHeaderSuggestionOut(BaseModel):
    """One answer to one unresolved authentication requirement.

    Never a credential value -- ``header_name``/``shape_hint`` describe
    *where a human puts a secret*, never the secret itself.
    """

    identifier: str = Field(min_length=1)
    resolvable: bool
    # None when the scheme is not header-based at all (oauth2 handled by a
    # redirect flow, an apiKey in a query parameter or cookie) -- the
    # reasoning explains what a human must configure instead.
    header_name: Optional[str] = None
    shape_hint: Optional[str] = None
    reasoning: str = Field(min_length=1)


class ResourcesDraftResponse(BaseModel):
    fixture_resolutions: list[FixtureResolutionOut] = Field(default_factory=list)
    auth_header_suggestions: list[AuthHeaderSuggestionOut] = Field(default_factory=list)
