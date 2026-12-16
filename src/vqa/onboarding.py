"""Pure input triage for `qa onboard`.

This module deliberately does not read files, fetch URLs, or create projects.
It gives the command layer a safe, small domain model before those side effects
are introduced: identify what a person supplied, refuse dangerous or unclear
input, and explain what Govi Testing Engine can do next.

This product onboards from one source kind only: an OpenAPI or Swagger
contract (file or URL). A HAR recording or a bare application URL names a
different kind of onboarding this product does not include; `onboard` refuses
both with a message that points at `qa new`/`qa try` instead.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePath
from urllib.parse import urlsplit


class OnboardingInputError(ValueError):
    """Raised when Govi Testing Engine cannot safely identify an onboarding input."""


class OnboardingSourceKind(str, Enum):
    """The one source kind accepted by onboarding."""

    API_CONTRACT = "api_contract"


@dataclass(frozen=True)
class OnboardingSource:
    """A validated source, without opening it or making a network request."""

    kind: OnboardingSourceKind
    value: str
    location: str
    detected_from: str
    warnings: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return "OpenAPI or Swagger contract"


@dataclass(frozen=True)
class OnboardingAssessment:
    """Customer-facing next steps that a CLI or UI can render unchanged."""

    source: OnboardingSource
    status: str
    summary: str
    what_vqa_can_do: tuple[str, ...]
    coverage_gaps: tuple[str, ...]
    next_steps: tuple[str, ...]


_CONTRACT_URL_MARKERS = ("openapi", "swagger", "api-docs", "api_docs")
_CONTRACT_SUFFIXES = {".yaml", ".yml"}
_UNSAFE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_UNSUPPORTED_SOURCE_MESSAGE = (
    "Govi Testing Engine could not identify this as an OpenAPI or Swagger contract. Use an OpenAPI/Swagger "
    "file or URL (for example openapi.yaml or swagger.json), or see `qa new --help` / `qa try --help`."
)


def classify_onboarding_input(value: str, *, content: str | bytes | None = None) -> OnboardingSource:
    """Classify one proposed onboarding source without doing any I/O.

    ``content`` is optional and lets a caller that already has a file's content
    classify generic JSON/YAML precisely.  It is intentionally not loaded here:
    command code must make file and network access explicit and reviewable.
    """
    if not isinstance(value, str) or not value.strip():
        raise OnboardingInputError("Enter an OpenAPI/Swagger file or link.")
    raw = value.strip()
    if _UNSAFE_CONTROL.search(raw):
        raise OnboardingInputError("The onboarding input contains control characters and cannot be used safely.")

    parsed = urlsplit(raw)
    is_url = bool(parsed.scheme) and not _WINDOWS_DRIVE_PATH.match(raw)
    if is_url:
        return _classify_url(raw, parsed, content)
    if raw.startswith(("//", "\\\\")):
        raise OnboardingInputError("Network-share paths are not accepted for onboarding. Copy the file locally first.")
    return _classify_file_reference(raw, content)


def assess_onboarding_input(value: str, *, content: str | bytes | None = None) -> OnboardingAssessment:
    """Return a concise, source-specific onboarding assessment.

    An assessment makes no claim that a target is reachable or a contract is
    valid.  Those checks belong to the later explicit connectivity/import step.
    """
    source = classify_onboarding_input(value, content=content)
    return OnboardingAssessment(
        source=source,
        status="ready_to_validate",
        summary="Govi Testing Engine can validate this API contract and build a safe starter test plan.",
        what_vqa_can_do=(
            "List documented operations and declared authentication.",
            "Generate read-only checks from declared requests and responses.",
        ),
        coverage_gaps=(
            "Undocumented endpoints and business workflows are not known from a contract alone.",
            "Write operations need a later preview and explicit approval.",
        ),
        next_steps=("Validate the contract, then review the proposed reads, writes, and cleanup actions.",),
    )


def _classify_url(value: str, parsed, content: str | bytes | None) -> OnboardingSource:
    if parsed.scheme.lower() not in {"http", "https"}:
        raise OnboardingInputError("Use an http(s) contract URL. Local files must be passed as a file path.")
    if not parsed.hostname:
        raise OnboardingInputError("That URL has no host. Enter a full URL such as https://staging.example.com/openapi.json.")
    if parsed.username or parsed.password:
        raise OnboardingInputError("Do not put credentials in a URL. Use a secret or a test account during the approved run.")
    warnings: list[str] = []
    if parsed.scheme.lower() == "http":
        warnings.append("This is an unencrypted HTTP URL; use HTTPS before supplying credentials.")

    from_content = _kind_from_content(content)
    if from_content is not None:
        return OnboardingSource(from_content, value, "url", "content", tuple(warnings))
    lower_path = parsed.path.lower()
    if any(marker in lower_path for marker in _CONTRACT_URL_MARKERS) or lower_path.endswith(tuple(_CONTRACT_SUFFIXES)):
        return OnboardingSource(OnboardingSourceKind.API_CONTRACT, value, "url", "url pattern", tuple(warnings))
    raise OnboardingInputError(_UNSUPPORTED_SOURCE_MESSAGE)


def _classify_file_reference(value: str, content: str | bytes | None) -> OnboardingSource:
    suffix = PurePath(value).suffix.lower()
    from_content = _kind_from_content(content)
    if from_content is not None:
        return OnboardingSource(from_content, value, "file", "content")
    lower_name = PurePath(value).name.lower()
    if suffix in _CONTRACT_SUFFIXES or any(marker in lower_name for marker in _CONTRACT_URL_MARKERS):
        return OnboardingSource(
            OnboardingSourceKind.API_CONTRACT,
            value,
            "file",
            "file name",
            ("Govi Testing Engine still needs to validate that this is a supported OpenAPI or Swagger document.",),
        )
    raise OnboardingInputError(_UNSUPPORTED_SOURCE_MESSAGE)


def _kind_from_content(content: str | bytes | None) -> OnboardingSourceKind | None:
    if content is None:
        return None
    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OnboardingInputError("The supplied file content is not UTF-8 text and cannot be identified safely.") from exc
    if not isinstance(content, str):
        raise OnboardingInputError("Supplied file content must be text.")
    stripped = content.lstrip("﻿ \t\r\n")
    if not stripped:
        raise OnboardingInputError("The supplied file is empty, so Govi Testing Engine cannot identify it.")
    try:
        document = json.loads(stripped)
    except json.JSONDecodeError:
        document = None
    if isinstance(document, dict):
        if isinstance(document.get("openapi"), str):
            return OnboardingSourceKind.API_CONTRACT
        if str(document.get("swagger")) == "2.0":
            return OnboardingSourceKind.API_CONTRACT
        raise OnboardingInputError("This JSON is not an OpenAPI/Swagger document.")
    if re.search(r"(?m)^\s*openapi\s*:\s*['\"]?3", stripped) or re.search(
        r"(?m)^\s*swagger\s*:\s*['\"]?2\.0", stripped
    ):
        return OnboardingSourceKind.API_CONTRACT
    raise OnboardingInputError("Govi Testing Engine could not identify this content as an OpenAPI or Swagger document.")
