"""Deterministic test-ID disambiguation shared by the opt-in rules.

Plan assembly refuses duplicate test IDs. A rule whose ID is derived from
user-supplied names (an operation configured twice, two link responses that
reuse a link name, two pages that slug to the same string) must therefore
keep every ID unique itself instead of crashing the whole plan. The first
occurrence keeps the plain ID so existing IDs never change; later ones get a
``.2``, ``.3`` ... suffix in configuration order.
"""

from __future__ import annotations


class IdAllocator:
    def __init__(self) -> None:
        self._seen: set[str] = set()

    def unique(self, base: str) -> str:
        candidate, n = base, 1
        while candidate in self._seen:
            n += 1
            candidate = f"{base}.{n}"
        self._seen.add(candidate)
        return candidate
