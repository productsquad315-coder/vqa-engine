"""The per-test result record and results.json writer."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from ..atomic_io import atomic_writer, fs_path, write_text_atomic


@dataclass
class TestResult:
    __test__ = False  # not a pytest test class, despite the name

    test_id: str
    operation_id: str
    rule: str
    status: str  # "Pass" | "Fail" | "Blocked" | "Not Executed" | "EngineError" (M5 refines this)
    expected_status: Optional[int]
    actual_status: Optional[int]
    elapsed_ms: Optional[float]
    request: dict[str, Any]
    response: Optional[dict[str, Any]]
    error: Optional[str]
    metadata: dict[str, Any] = field(default_factory=dict)
    cause: Optional[str] = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "operation_id": self.operation_id,
            "rule": self.rule,
            "status": self.status,
            "expected_status": self.expected_status,
            "actual_status": self.actual_status,
            "elapsed_ms": self.elapsed_ms,
            "request": self.request,
            "response": self.response,
            "error": self.error,
            "metadata": self.metadata,
            "cause": self.cause,
            "evidence": self.evidence,
        }


# results.json is written row by row so a 50k-row run never holds the whole
# document (or its indented text) in memory. The layout is exactly what
# json.dumps(payload, sort_keys=True, indent=2) produces for {"results": rows}:
# each row's own indent=2 dump, shifted right by four spaces. Re-indenting by
# replacing the newline is safe because ensure_ascii=True escapes every newline
# inside a string, so each raw newline is structural.
_OPEN = b'{\n  "results": [\n    '
_NEXT = b',\n    '
_CLOSE = b'\n  ]\n}\n'
_EMPTY = b'{\n  "results": []\n}\n'


def _json_default(value: Any) -> Any:
    """Last-resort fallback for json.dumps -- one non-JSON-safe value
    anywhere in one test's result must never take down results.json for
    the WHOLE run (found via a real external API that returned a
    plain-text error body as bytes; every OTHER test's result was lost
    with it). Bytes decode the same way a response body already does;
    anything else becomes a clearly-marked repr() rather than crashing."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return f"<not JSON-serializable: {type(value).__name__}: {value!r}>"


# Built once: json.dumps would construct an identical encoder for every row.
_ROW_ENCODER = json.JSONEncoder(sort_keys=True, indent=2, ensure_ascii=True, default=_json_default)


def result_row_text(row: dict[str, Any]) -> str:
    """One results.json row, indented as it appears inside the file."""
    return _ROW_ENCODER.encode(row).replace("\n", "\n    ")


def _write_row_texts(path: Path, texts: Iterable[bytes | str]) -> None:
    with atomic_writer(path) as out:
        first = True
        for text in texts:
            out.write(_OPEN if first else _NEXT)
            first = False
            out.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        out.write(_EMPTY if first else _CLOSE)


def write_row_texts(path: Path, texts: Iterable[bytes | str]) -> None:
    """Write already-rendered rows (see :func:`result_row_text`) as results.json."""
    _write_row_texts(Path(path), texts)


def masked_row(row: dict[str, Any], secret_values: Optional[dict[str, str]]) -> dict[str, Any]:
    if not secret_values:
        return row
    # Field-name redaction cannot know a custom header or body field holds
    # a credential, but the project does: it resolved the value itself.
    from ..plan.lockfile import mask_secrets

    return mask_secrets(row, secret_values)


def secrets_rename_results_key(secret_values: Optional[dict[str, str]]) -> bool:
    """True if masking would rewrite the top-level "results" key itself (a
    secret that is a substring of it); only whole-document masking can then
    reproduce the old output."""
    if not secret_values:
        return False
    from ..plan.lockfile import mask_secrets

    return mask_secrets("results", secret_values) != "results"


def write_results_json(
    results: Iterable[TestResult], path: Path, secret_values: Optional[dict[str, str]] = None,
) -> None:
    """Sorted keys, UTF-8, `\\n` line endings -- results in the given (plan) order."""
    path = Path(path)
    if secrets_rename_results_key(secret_values):
        from ..plan.lockfile import mask_secrets

        payload = mask_secrets({"results": [r.to_json_dict() for r in results]}, secret_values)
        _write_results_payload(payload, path)
        return
    _write_row_texts(path, (result_row_text(masked_row(r.to_json_dict(), secret_values)) for r in results))


def append_results_json(results: list[TestResult], path: Path) -> None:
    """Append normalized results while preserving the existing run order.

    When the file has the canonical layout this writer produces, only the
    closing bracket is replaced: the existing rows are copied as bytes (never
    parsed) into a temp file and the new rows follow, then it is moved over
    the original, so a crash leaves the previous file intact."""
    path = Path(path)
    new_rows = [result_row_text(r.to_json_dict()) for r in results]
    if not path.is_file():
        _write_row_texts(path, new_rows)
        return
    keep = _canonical_prefix_length(path)
    if keep is None:
        # Extra top-level keys or a hand-formatted file: preserve them exactly
        # as the whole-document rewrite always did.
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.setdefault("results", []).extend(result.to_json_dict() for result in results)
        _write_results_payload(payload, path)
        return
    if not new_rows:
        return  # already canonical: a rewrite would reproduce the same bytes
    with atomic_writer(path) as out:
        first = keep == 0
        if not first:
            with open(fs_path(path), "rb") as src:
                remaining = keep
                while remaining:
                    chunk = src.read(min(remaining, 1 << 20))
                    if not chunk:
                        raise OSError(f"{path} changed while it was being appended to")
                    out.write(chunk)
                    remaining -= len(chunk)
        for text in new_rows:
            out.write(_OPEN if first else _NEXT)
            first = False
            out.write(text.encode("utf-8"))
        out.write(_CLOSE)


def _canonical_prefix_length(path: Path) -> Optional[int]:
    """Bytes of ``path`` preceding the closing bracket when it is a canonical
    results document with at least one row; 0 when it is the canonical empty
    document; None when the layout is anything else."""
    target = fs_path(path)
    size = os.path.getsize(target)
    with open(target, "rb") as handle:
        head = handle.read(len(_OPEN) + 1)
        if head == _EMPTY and size == len(_EMPTY):
            return 0
        if size < len(_OPEN) + 2 + len(_CLOSE) or not head.startswith(_OPEN) or head[-1:] != b"{":
            return None
        handle.seek(size - len(_CLOSE))
        if handle.read() != _CLOSE:
            return None
    return size - len(_CLOSE)


def _write_results_payload(payload: dict, path: Path) -> None:
    text = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, default=_json_default)
    write_text_atomic(path, text + "\n")


class RowSpill:
    """Rendered rows parked in an anonymous temp file, keyed by id.

    Only ``key -> (offset, length)`` stays in memory, so holding 50k rows with
    large bodies costs a few MB instead of the rows themselves. Re-putting a
    key replaces it but keeps its first-insertion position, like a dict."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self._file = tempfile.TemporaryFile(dir=None if directory is None else str(directory))
        self._index: dict[str, tuple[int, int]] = {}
        self._end = 0

    def put(self, key: str, text: bytes | str) -> None:
        data = text if isinstance(text, bytes) else text.encode("utf-8")
        self._file.seek(self._end)
        self._file.write(data)
        self._index[key] = (self._end, len(data))
        self._end += len(data)

    def discard(self, key: str) -> None:
        self._index.pop(key, None)

    def get(self, key: str) -> bytes:
        offset, length = self._index[key]
        self._file.seek(offset)
        return self._file.read(length)

    def __contains__(self, key: object) -> bool:
        return key in self._index

    def __len__(self) -> int:
        return len(self._index)

    def keys(self) -> Iterator[str]:
        return iter(self._index)

    def close(self) -> None:
        self._file.close()


def merge_worker_results_json(results_path: Path, plan_path: Path) -> None:
    """`qa run --workers N` (pytest-xdist): each worker process writes its
    own partial results.worker-<id>.json (see pytest_plugin/plugin.py) since
    two processes can't safely append to the same file. This merges them
    back into ONE results.json, reordered to the plan's own test order --
    the same guarantee a single-process run gives for free -- then deletes
    the partial files. A no-op if no worker files exist (the normal,
    non-parallel case: the single process already wrote results_path
    directly)."""
    from ..reporting.results_stream import iter_results_rows

    results_path = Path(results_path)
    worker_files = sorted(results_path.parent.glob(f"{results_path.stem}.worker-*{results_path.suffix}"))
    journals = sorted(results_path.parent.glob(f"{results_path.stem}*.journal{results_path.suffix}l"))
    if not worker_files and (results_path.is_file() or not journals):
        # A normal single-process run already wrote results_path; nothing to merge.
        for journal in journals:
            journal.unlink()  # stale: superseded by the complete file
        return

    # Stream everything: rows are rendered into a spill file as they are read,
    # so peak memory is one row plus the id index, not every worker's results.
    plan_order = [t["test_id"] for t in iter_results_rows(plan_path, "tests")]
    spill = RowSpill(results_path.parent)
    try:
        for worker_file in worker_files:
            for result in iter_results_rows(worker_file):
                spill.put(result["test_id"], result_row_text(result))

        # A worker that died before its session ended wrote no file of its own,
        # only its journal: keep every result it had finished.
        for journal in journals:
            with journal.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        result = json.loads(line)
                    except ValueError:
                        continue  # the line being written when the worker died
                    if result["test_id"] not in spill:
                        spill.put(result["test_id"], result_row_text(result))

        known = set(plan_order)
        ids = [tid for tid in plan_order if tid in spill]
        # A result whose id the plan does not list (e.g. one a worker recorded
        # for an engine-level failure) must still reach results.json.
        ids.extend(tid for tid in spill.keys() if tid not in known)
        _write_row_texts(results_path, (spill.get(tid) for tid in ids))
    finally:
        spill.close()

    for stale in (*worker_files, *journals):
        stale.unlink()
