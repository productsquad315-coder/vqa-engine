"""Secret-scrubbing shared by every AI-assisted code path in `vqa.draft`.

This engine has no ticket/attachment-reading flow (that belongs to UI test
case drafting, which this REST-only product does not have) -- this module
exists solely so `resources.py`/`resources_prompt.py` can mask credential-
shaped text before it ever reaches a model or touches disk, the same
boundary `qa draft-setup`'s one model call is built around everywhere else.
"""

from __future__ import annotations

import re

_REDACTED = "***REDACTED***"
_SENSITIVE_NAME = (
    r"(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token"
    r"|client[_-]?secret|auth[_-]?token|x-api-key)"
)
# Group 1 (kept) + the credential value (replaced). Well-known credential
# shapes have no group and are replaced whole.
_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)?\s*)[^\s,;'\"]+"),
    re.compile(r"(?i)(\b" + _SENSITIVE_NAME + r"\w*\s*[:=]\s*[\"']?)[^\s,;'\"&]{4,}"),
    re.compile(r"(?i)((?:set-cookie|cookie)\s*:\s*)[^\r\n]+"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.\w{8,}\.\w{8,}"),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
]


# A placeholder shape, never an actual secret -- `Authorization: Bearer
# <token>` or `X-Api-Key: ${secret:NAME}` is exactly the generic, no-real-value
# template this engine (and the draft-setup model prompt) asks for on
# purpose. Without this exemption the credential-shape patterns below mask
# the placeholder itself, turning a legitimate, reviewable shape hint into an
# uninformative "***REDACTED***" with nothing left for a human to read.
_PLACEHOLDER_VALUE = re.compile(r"^(?:<[^<>\r\n]{1,60}>|\$\{[^{}\r\n]{1,80}\})$")


def _redact_matched_value(match: "re.Match[str]") -> str:
    value = match.group(0)[len(match.group(1)):]
    if _PLACEHOLDER_VALUE.match(value.strip()):
        return match.group(0)
    return match.group(1) + _REDACTED


def scrub_secrets(text: str, known: tuple[str, ...] = ()) -> str:
    """Mask credentials in text bound for the model: literal known values
    (the project's resolved secrets, when the caller has them) and common
    credential shapes. Best effort -- review what is attached."""
    for value in sorted({k for k in known if k and len(k) >= 4}, key=len, reverse=True):
        text = text.replace(value, _REDACTED)
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            text = pattern.sub(_redact_matched_value, text)
        else:
            text = pattern.sub(_REDACTED, text)
    return text
