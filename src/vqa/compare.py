"""Compare verified, portable Govi Testing Engine run bundles without executing tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .reporting.results_stream import iter_results_rows


class CompareError(ValueError):
    """A bundle cannot safely or unambiguously be compared."""


@dataclass(frozen=True)
class Transition:
    test_id: str
    older: str | None
    newer: str | None
    category: str


@dataclass(frozen=True)
class Comparison:
    drift: dict[str, str]
    transitions: tuple[Transition, ...]

    @property
    def regression_confidence(self) -> bool:
        return all(value == "same" for value in self.drift.values())


@dataclass(frozen=True)
class _Run:
    manifest: dict[str, Any]
    plan: set[str]
    results: dict[str, str]
    plan_digest: str


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CompareError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise CompareError(f"{path.name} must contain a JSON object")
    return value


def _verified_run(directory: Path) -> _Run:
    directory = Path(directory).resolve()
    manifest_path = directory / "run-manifest.json"
    if not manifest_path.is_file() or not manifest_path.resolve().is_relative_to(directory):
        raise CompareError(f"{directory}: missing or unsafe run-manifest.json")
    manifest = _json(manifest_path)
    if manifest.get("schema_version") != 1:
        raise CompareError(f"{directory}: unsupported run-manifest schema")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or not {"plan.json", "results.json"} <= artifacts.keys():
        raise CompareError(f"{directory}: manifest must declare plan.json and results.json")
    for name, record in artifacts.items():
        posix = PurePosixPath(name) if isinstance(name, str) else None
        if (
            posix is None or not name or posix.is_absolute() or "\\" in name
            or any(part in {"", ".", ".."} for part in name.split("/"))
            or not isinstance(record, dict) or record.get("path") != name
        ):
            raise CompareError(f"{directory}: unsafe artifact entry")
        artifact = directory.joinpath(*posix.parts)
        if not artifact.is_file() or not artifact.resolve().is_relative_to(directory):
            raise CompareError(f"{directory}: missing or unsafe artifact {name}")
        if artifact.stat().st_size != record.get("bytes") or _sha256(artifact) != record.get("sha256"):
            raise CompareError(f"{directory}: evidence digest differs for {name}")
    actual = {
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file() and path.name != "run-manifest.json"
        and not (path.name.startswith("~$") and path.suffix.lower() in {".xlsx", ".xlsm", ".xls"})
    }
    if actual != set(artifacts):
        raise CompareError(f"{directory}: artifact inventory differs from manifest")

    # Only IDs and statuses matter, so stream the rows: a 100k-row results.json
    # is hundreds of MB and must not be parsed into memory (twice, for two runs).
    plan_ids = _stream_ids(directory / "plan.json", "tests", directory, "plan")
    results: dict[str, str] = {}
    try:
        for row in iter_results_rows(directory / "results.json"):
            if not isinstance(row, dict) or not isinstance(row.get("test_id"), str) or not row["test_id"]:
                raise CompareError(f"{directory}: invalid result test ID")
            test_id, status = row["test_id"], row.get("status")
            if test_id in results:
                raise CompareError(f"{directory}: duplicate result test ID {test_id}")
            if status not in {"Pass", "Fail", "Blocked", "Not Executed", "EngineError"}:
                raise CompareError(f"{directory}: unknown status for {test_id}: {status}")
            results[test_id] = status
    except (OSError, UnicodeError, ValueError) as exc:
        if isinstance(exc, CompareError):
            raise
        raise CompareError(f"cannot read results.json: {exc}") from exc
    for test_id in plan_ids - results.keys():
        results[test_id] = "Not Executed"
    # The artifact loop above already proved plan.json matches its recorded digest.
    return _Run(manifest, plan_ids, results, artifacts["plan.json"]["sha256"])


def _stream_ids(path: Path, key: str, directory: Path, label: str) -> set[str]:
    ids: set[str] = set()
    try:
        for row in iter_results_rows(path, key):
            if not isinstance(row, dict) or not isinstance(row.get("test_id"), str) or not row["test_id"]:
                raise CompareError(f"{directory}: invalid {label} test ID")
            if row["test_id"] in ids:
                raise CompareError(f"{directory}: duplicate {label} test ID {row['test_id']}")
            ids.add(row["test_id"])
    except (OSError, UnicodeError, ValueError) as exc:
        if isinstance(exc, CompareError):
            raise
        raise CompareError(f"cannot read {path.name}: {exc}") from exc
    return ids


def _identity(older: dict[str, Any], newer: dict[str, Any], key: str) -> str:
    left, right = older.get(key), newer.get(key)
    if not isinstance(left, str) or not left or not isinstance(right, str) or not right:
        return "unknown"
    return "same" if left == right else "changed"


def _category(older: str | None, newer: str | None) -> str:
    if newer is None:
        return "removed"
    if older is None and newer in {"Blocked", "Not Executed", "EngineError"}:
        return "newly_blocked"
    if older is None:
        # A test with no earlier result is not a regression, but a failing one
        # must not be filed under plain "new_coverage" where it hides.
        return "new_failing_coverage" if newer == "Fail" else "new_coverage"
    if newer in {"Blocked", "Not Executed", "EngineError"}:
        return "newly_blocked" if older == "Pass" or older == "Fail" else "blocked"
    if older in {"Blocked", "Not Executed", "EngineError"}:
        return "resumed"
    if older == "Pass" and newer == "Fail":
        return "new_failure"
    if older == "Fail" and newer == "Pass":
        return "fixed"
    if older == "Fail":
        return "persistent_failure"
    return "stable_pass"


def compare_runs(older_dir: Path, newer_dir: Path) -> Comparison:
    """Classify ID transitions, retaining drift and unknown identity as evidence."""
    older, newer = _verified_run(older_dir), _verified_run(newer_dir)
    drift = {
        "environment": _identity(older.manifest, newer.manifest, "environment"),
        "target": _identity(older.manifest, newer.manifest, "target_fingerprint"),
        "spec": _identity(older.manifest, newer.manifest, "spec_sha256"),
        "engine": _identity(older.manifest, newer.manifest, "vqa_version"),
        "plan": "same" if older.plan_digest == newer.plan_digest else "changed",
    }
    # (a differing row implies differing plan.json bytes, so the digest above
    # already covers per-row changes.)
    transitions = tuple(
        Transition(test_id, older.results.get(test_id), newer.results.get(test_id),
                   _category(older.results.get(test_id), newer.results.get(test_id)))
        for test_id in sorted(older.results.keys() | newer.results.keys())
    )
    return Comparison(drift, transitions)
