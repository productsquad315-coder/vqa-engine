"""Config error reporting.

Locked rule: validation reports ALL errors found across the whole config in
one pass -- never fails on the first one found. Every error names the file
and the specific field it came from.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConfigError:
    file: str  # e.g. "qa.yaml", "resources.yaml", "cases/codes.yaml"
    field: str  # dotted path within that file, e.g. "environments.qa.url"
    message: str

    def __str__(self) -> str:
        return f"{self.file}: {self.field}: {self.message}"


class ConfigValidationError(Exception):
    """Raised once, at the end of a load pass, carrying every error found."""

    def __init__(self, errors: list[ConfigError]):
        self.errors = errors
        lines = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"{len(errors)} config error(s):\n{lines}")
