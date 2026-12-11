"""One place that decides whether a user-supplied string may become part of a
file name, folder name or test ID.

``unsafe_name_reason`` REJECTS (config names the user controls, so the fix is
a rename); ``safe_filename`` NORMALISES (strings derived from data, where a
rename is impossible). ``safe_filename`` never maps two different inputs to
the same output: any lossy rewrite appends a short digest of the original.
"""

from __future__ import annotations

import re
from hashlib import sha256
from typing import Optional

_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_BIDI = set(chr(c) for c in (0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069))
_FORBIDDEN = set('<>:"/|?*') | {chr(92)}


def unsafe_name_reason(name: str, *, max_length: int = 100) -> Optional[str]:
    """Why ``name`` cannot be a file/folder name on every platform, else None."""
    if not name or not name.strip():
        return "is empty"
    if len(name) > max_length:
        return f"is longer than {max_length} characters"
    if name != name.strip() or name.endswith("."):
        return "starts or ends with a space, or ends with a dot"
    if any(ord(c) < 32 or ord(c) == 127 or c in _BIDI for c in name):
        return "contains control or bidirectional-override characters"
    bad = sorted(c for c in set(name) if c in _FORBIDDEN)
    if bad:
        return "contains " + " ".join(repr(c) for c in bad) + " (path separators and reserved characters are not allowed)"
    if name in (".", "..") or name.split(".")[0].casefold() in _RESERVED:
        return "is a reserved name on Windows or a relative-path component"
    return None


def safe_filename(value: str, *, max_length: int = 80) -> str:
    """A file-name-safe rendering of arbitrary text. Output uses only
    lower-case ``[a-z0-9._-]``, never ends in a dot, is never a Windows device
    name, and carries a digest suffix whenever anything was rewritten,
    lower-cased or truncated, so distinct inputs stay distinct (also on
    case-insensitive disks)."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_.") or "item"
    lossy = (
        cleaned != value
        or cleaned != cleaned.lower()
        or len(cleaned) > max_length
        or cleaned.split(".")[0].casefold() in _RESERVED
    )
    if not lossy:
        return cleaned
    digest = sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"{cleaned.lower()[: max_length - 9].rstrip('._-') or 'item'}-{digest}"
