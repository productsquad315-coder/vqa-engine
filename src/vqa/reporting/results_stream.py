"""Incremental reading of big ``{"results": [...]}`` files, and row hygiene.

``json.loads(path.read_text())`` holds the raw text AND the parse tree at the
same time (roughly 2.5x the file for a 330 MB, 50k-row results.json).  The
reader here decodes one row at a time from a rolling buffer, so only the rows
the caller keeps stay alive.

``sanitize_result_rows`` is the other half of report robustness: a row-level
defect (not an object, no test_id, wrong-typed metadata, duplicate ids...)
becomes a named warning and a safe row, never an aborted report.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

_WS = " \t\n\r"
_CHUNK_CHARS = 4 * 1024 * 1024
# results.json rows start on their own line at 4-space indent (the writer uses
# indent=2); that is the only anchor available to skip past an unreadable row.
_ROW_START = re.compile(r"\n {4}\{")
MAX_WARNINGS = 25

_DECODER = json.JSONDecoder()


class ResultsStreamError(ValueError):
    """The file is not a readable results document."""


class _Reader:
    def __init__(self, path: Path, chunk_chars: int) -> None:
        self._handle = path.open("r", encoding="utf-8", newline="")
        self._chunk = chunk_chars
        self.buf = ""
        self.pos = 0
        self.eof = False

    def close(self) -> None:
        self._handle.close()

    def fill(self, at_least: int = 0) -> None:
        if self.eof:
            return
        data = self._handle.read(max(self._chunk, at_least))
        if not data:
            self.eof = True
        else:
            self.buf += data

    def compact(self) -> None:
        """Drop consumed text; only safe where no offset into buf is held."""
        if self.pos > (1 << 20) and self.pos * 2 > len(self.buf):
            self.buf = self.buf[self.pos:]
            self.pos = 0

    def peek(self) -> str:
        """Next non-whitespace character ('' at end of input)."""
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos] in _WS:
                self.pos += 1
            if self.pos < len(self.buf) or self.eof:
                return self.buf[self.pos] if self.pos < len(self.buf) else ""
            self.fill()

    def value(self) -> Any:
        while True:
            try:
                value, end = _DECODER.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError:
                if self.eof:
                    raise
                # Cannot tell "cut off at the chunk edge" from "corrupt":
                # read more (doubling) and retry; EOF settles it.
                self.fill(len(self.buf) - self.pos)
                continue
            if end == len(self.buf) and not self.eof:
                self.fill()  # a number may continue into the next chunk
                continue
            self.pos = end
            return value


def iter_results_rows(
    path: Path | str,
    key: str = "results",
    *,
    on_warning: Optional[Callable[[str], None]] = None,
    chunk_chars: int = _CHUNK_CHARS,
) -> Iterator[Any]:
    """Yield the items of the top-level ``key`` array, one at a time.

    Without ``on_warning`` any malformed JSON raises (``ResultsStreamError`` or
    ``json.JSONDecodeError``).  With it, an unreadable row is reported through
    the callback and skipped, and a truncated tail ends the stream with a
    warning.  Never silently drops anything."""
    reader = _Reader(Path(path), chunk_chars)
    try:
        if reader.peek() != "{":
            raise ResultsStreamError("document must be a JSON object")
        reader.pos += 1
        seen = False
        first = True
        while True:
            char = reader.peek()
            if char == "}":
                reader.pos += 1
                break
            if char == ",":
                if first:
                    raise ResultsStreamError("unexpected ',' in document")
                reader.pos += 1
                char = reader.peek()
            first = False
            if char != '"':
                raise ResultsStreamError("expected a quoted key in document")
            name = reader.value()
            if reader.peek() != ":":
                raise ResultsStreamError("expected ':' after key")
            reader.pos += 1
            if name == key and reader.peek() == "[":
                if seen:
                    raise ResultsStreamError(f"duplicate '{key}' list")
                seen = True
                reader.pos += 1
                if (yield from _items(reader, on_warning)):
                    return  # truncated: nothing trustworthy follows
            else:
                if name == key:
                    raise ResultsStreamError(f"'{key}' must be a list")
                reader.peek()
                reader.value()
        if reader.peek() != "":
            raise ResultsStreamError("unexpected data after the document")
        if not seen:
            raise ResultsStreamError(f"document has no '{key}' list")
    finally:
        reader.close()


def _items(reader: _Reader, on_warning: Optional[Callable[[str], None]]) -> Iterator[Any]:
    """Yields rows; returns True if the input ended mid-row."""
    index = 0
    first = True
    resynced = False
    while True:
        reader.compact()
        char = reader.peek()
        if char == "]":
            reader.pos += 1
            return False
        if char == "," and not resynced:
            if first:
                raise ResultsStreamError("unexpected ',' in list")
            reader.pos += 1
            reader.peek()
        resynced = False
        first = False
        start = reader.pos
        try:
            item = reader.value()
        except json.JSONDecodeError as exc:
            if on_warning is None:
                raise
            # The buffer now holds the rest of the file (EOF was hit).
            match = _ROW_START.search(reader.buf, start + 1)
            if match is None:
                on_warning(
                    f"results.json is truncated or corrupt at row {index}; "
                    f"{index} row(s) were read and the rest is ignored ({exc.msg})"
                )
                return True
            on_warning(f"row {index}: invalid JSON ({exc.msg}); row skipped")
            reader.pos = match.start() + 1
            resynced = True
            index += 1
            continue
        index += 1
        yield item


def load_results_rows(path: Path | str) -> tuple[list[Any], list[str]]:
    """All rows plus warnings about unreadable ones (empty when clean)."""
    warnings: list[str] = []
    rows = list(iter_results_rows(path, on_warning=warnings.append))
    return rows, warnings


# -- row hygiene --------------------------------------------------------------

_DICT_FIELDS = ("metadata", "request", "evidence")
_STR_FIELDS = ("rule", "operation_id")


def sanitize_result_rows(rows: list[Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Make every row safe for report building; describe each repair.

    Returns the original list object untouched when nothing needs repair, so
    clean input costs one scan and no copies."""
    warnings: list[str] = []
    out: list[dict[str, Any]] = []
    changed = False
    seen: dict[str, int] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            warnings.append(f"row {index}: not a JSON object ({type(row).__name__}); skipped")
            changed = True
            continue
        fixed = row
        repairs: list[str] = []

        def repair(name: str, value: Any, why: str) -> None:
            nonlocal fixed
            if fixed is row:
                fixed = dict(row)
            fixed[name] = value
            repairs.append(why)

        test_id = row.get("test_id")
        if not isinstance(test_id, str) or not test_id:
            repair("test_id", f"missing-test-id-row-{index}", "test_id missing")
        if not isinstance(row.get("status"), str) or not row.get("status"):
            repair("status", "EngineError", "status missing (shown as EngineError)")
        for name in _STR_FIELDS:
            if not isinstance(row.get(name), str):
                repair(name, "", f"{name} missing")
        for name in _DICT_FIELDS:
            value = row.get(name)
            if value is not None and not isinstance(value, dict):
                repair(name, {}, f"{name} is not an object")
        response = row.get("response")
        if response is not None and not isinstance(response, dict):
            repair("response", None, "response is not an object")
        elif isinstance(response, dict) and "status" not in response:
            repair("response", {**response, "status": row.get("actual_status")}, "response has no status")
        if repairs:
            changed = True
            warnings.append(f"row {index} ({fixed['test_id']}): " + "; ".join(repairs))
        seen[fixed["test_id"]] = seen.get(fixed["test_id"], 0) + 1
        out.append(fixed)
    for test_id, count in seen.items():
        if count > 1:
            warnings.append(f"duplicate test_id {test_id!r} on {count} rows; every row is reported")
    return (out if changed else rows), warnings


def cap_warnings(warnings: list[str], limit: int = MAX_WARNINGS) -> list[str]:
    if len(warnings) <= limit:
        return list(warnings)
    return [*warnings[:limit], f"... and {len(warnings) - limit} more warning(s)"]
