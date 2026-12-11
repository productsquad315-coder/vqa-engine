"""The per-test result record and results.json writer."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class TestResult:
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
        }


def write_results_json(results: list[TestResult], path: Path) -> None:
    """Sorted keys, UTF-8, `\\n` line endings -- results in the given (plan) order."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"results": [r.to_json_dict() for r in results]}
    _write_results_payload(payload, path)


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


def _write_results_payload(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, default=_json_default)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.write("\n")


def merge_worker_results_json(results_path: Path, plan_path: Path) -> None:
    """`qa run --workers N` (pytest-xdist): each worker process writes its
    own partial results.worker-<id>.json (see pytest_plugin/plugin.py) since
    two processes can't safely append to the same file. This merges them
    back into ONE results.json, reordered to the plan's own test order --
    the same guarantee a single-process run gives for free -- then deletes
    the partial files. A no-op if no worker files exist (the normal,
    non-parallel case: the single process already wrote results_path
    directly)."""
    results_path = Path(results_path)
    worker_files = sorted(results_path.parent.glob(f"{results_path.stem}.worker-*{results_path.suffix}"))
    if not worker_files:
        return

    plan_tests = json.loads(Path(plan_path).read_text(encoding="utf-8"))["tests"]
    plan_order = [t["test_id"] for t in plan_tests]

    merged: dict[str, Any] = {}
    for worker_file in worker_files:
        data = json.loads(worker_file.read_text(encoding="utf-8"))
        for result in data["results"]:
            merged[result["test_id"]] = result

    ordered = [merged[tid] for tid in plan_order if tid in merged]
    _write_results_payload({"results": ordered}, results_path)

    for worker_file in worker_files:
        worker_file.unlink()
