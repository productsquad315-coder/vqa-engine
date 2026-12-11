"""Data model for one operation's baseline request.

A Baseline is the ONE valid request the engine builds for an operation, plus
a full provenance record of where every field's value came from -- queryable
per field, not just logged as text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class FieldSource(str, Enum):
    QA_DATA = "qa_data"
    ENV_DATA = "env_data"
    FIXTURE = "fixture"
    SPEC_EXAMPLE = "spec_example"
    SPEC_DEFAULT = "spec_default"
    CONSTANT = "constant"


@dataclass(frozen=True)
class FieldProvenance:
    source: FieldSource
    origin: str  # human-readable, e.g. "QA data: data/common.yaml"
    value: Any
    required: bool = True  # was this field required by its immediate parent schema?
    schema: dict[str, Any] = field(default_factory=dict)  # the JSON Schema node resolved here
    location: str = "body"  # "path" | "query" | "header" | "cookie" | "body"


@dataclass
class Baseline:
    operation_id: str
    path: dict[str, Any] = field(default_factory=dict)
    query: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, Any] = field(default_factory=dict)
    cookies: dict[str, Any] = field(default_factory=dict)
    body: Any = None
    has_body: bool = False
    # True when an optional multipart file field was filled with a deterministic
    # upload so the happy path is a real multipart request (see builder.py).
    synthesized_upload: bool = False
    provenance: dict[str, FieldProvenance] = field(default_factory=dict)
    blocked_reasons: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return len(self.blocked_reasons) > 0

    @property
    def blocked_reason(self) -> Optional[str]:
        return "; ".join(self.blocked_reasons) if self.blocked_reasons else None

    def field_paths(self) -> list[str]:
        """All resolved field paths, in insertion (resolution) order."""
        return list(self.provenance.keys())
