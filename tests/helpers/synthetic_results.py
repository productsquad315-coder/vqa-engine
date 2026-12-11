"""Deterministic synthetic results.json / bundle generator for scale tests.

No network, no clock, no global RNG: the same (n, seed) always yields the same
rows, so timing and byte-identity tests are repeatable.  Shapes mimic a real
pilot: mixed Pass/Fail/Blocked, request/response bodies up to a few KB, ~5%
huge bodies, many rows sharing a handful of failure shapes (so findings
cluster), plus unicode and control characters.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

RULES = ("G1", "G2", "G3", "G6", "G13", "G12", "declared_case")
HUGE_BODY_CHARS = 30_000
_FAILURE_SHAPES = (
    (500, "malformed input caused a crash", "server error"),
    (200, "missing input accepted", "input validation"),
    (404, "unexpected not found", "behavior"),
    (409, "unexpected conflict", "behavior"),
    (401, "auth not enforced", "authentication"),
)


def _blob(rng: random.Random, chars: int) -> str:
    words = ("alpha", "béta", "ガンマ", "delta\x07", "echo\x1b[31m", "foxtrot", "\U0001f600")
    out: list[str] = []
    size = 0
    while size < chars:
        word = words[rng.randrange(len(words))]
        out.append(word)
        size += len(word) + 1
    return " ".join(out)[:chars]


def make_result(index: int, seed: int = 20240601, operations: int | None = None, n: int = 0) -> dict[str, Any]:
    rng = random.Random(f"{seed}:{index}")
    ops = operations or max(1, (n or 1000) // 8)
    op_index = index % ops
    rule = RULES[index % len(RULES)]
    roll = rng.random()
    status = "Pass" if roll < 0.80 else ("Fail" if roll < 0.95 else "Blocked")
    path = f"/api/v1/resource{op_index}/{{id}}"
    method = ("GET", "POST", "PUT", "DELETE")[op_index % 4]
    huge = rng.random() < 0.05
    body_chars = HUGE_BODY_CHARS if huge else rng.choice((80, 400, 1500, 3500))
    shape = _FAILURE_SHAPES[(op_index + index // 7) % len(_FAILURE_SHAPES)]
    actual = 200 if status == "Pass" else (shape[0] if status == "Fail" else None)
    row: dict[str, Any] = {
        "test_id": f"op{op_index:05d}.{rule}.{index:07d}",
        "operation_id": f"op{op_index:05d}",
        "rule": rule,
        "status": status,
        "expected_status": 200 if status == "Pass" else 400,
        "actual_status": actual,
        "elapsed_ms": round(rng.random() * 900, 3),
        "request": {
            "method": method,
            "path_template": path,
            "path": {"id": str(index)},
            "query": {"page": [str(index % 9)]},
            "headers": {"Authorization": "***REDACTED***", "Accept": "application/json"},
            "body": {"name": f"item {index} éè", "note": _blob(rng, 200), "n": index},
        },
        "response": None if status == "Blocked" else {
            "status": actual,
            "headers": {"content-type": "application/json"},
            "body": {"id": index, "data": _blob(rng, body_chars), "items": [{"k": i} for i in range(5)]},
        },
        "error": None if status == "Pass" else (
            f"{shape[1]} for request {index} at 2024-06-01T10:{index % 60:02d}:00" if status == "Fail"
            else f"upstream setup failed (trace {index})"
        ),
        "metadata": {
            "module": f"Module {op_index % 17}",
            "endpoint": f"{method} {path}",
            "source": "generated",
            "field": f"field{index % 11}",
            "variant": "wrong_type",
            "edge": "below_min",
            "expectation_confidence": "declared",
            "expectation_trusted": True,
        },
        "cause": None if status == "Pass" else ("API behavior" if status == "Fail" else "test data"),
        "evidence": {},
    }
    if status == "Fail":
        row["evidence"] = {"expectation": {"passed": False, "reason": "status differs"}}
    return row


def generate_results(n: int, seed: int = 20240601) -> list[dict[str, Any]]:
    return [make_result(i, seed, n=n) for i in range(n)]


def write_results_file(path: Path, rows: list[dict[str, Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"results": rows}, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return path


def stream_results_file(path: Path, n: int, seed: int = 20240601) -> Path:
    """Write ``n`` rows without ever holding them all in memory (100k-row files)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    nl = "\n"
    with path.open("w", encoding="utf-8", newline=nl) as handle:
        handle.write('{"results": [' + nl)
        for index in range(n):
            if index:
                handle.write("," + nl)
            handle.write(json.dumps(make_result(index, seed, n=n), sort_keys=True))
        handle.write(nl + "]}" + nl)
    return path


def write_bundle(directory: Path, rows: list[dict[str, Any]], *, environment: str = "staging") -> Path:
    """results.json + plan.json + a valid run-manifest.json (digests included)."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    plan = {"tests": [{"test_id": r["test_id"], "rule": r.get("rule", "G1"), "operation_id": r.get("operation_id", "o")} for r in rows]}
    artifacts: dict[str, dict[str, Any]] = {}
    for name, payload in (("plan.json", plan), ("results.json", {"results": rows})):
        data = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
        (directory / name).write_bytes(data)
        artifacts[name] = {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    manifest = {"schema_version": 1, "environment": environment, "artifacts": artifacts,
                "spec_sha256": "s" * 8, "target_fingerprint": "t" * 8, "vqa_version": "0"}
    (directory / "run-manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return directory
