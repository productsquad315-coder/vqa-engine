"""Tamper-evident manifests for the portable artifacts from one Govi Testing Engine run.

The local runner remains intentionally simple: a run is a directory that can
be copied to CI storage or an external results platform.  A manifest records
the digest and size of the evidence files Govi Testing Engine produced, so a recipient can
verify the bundle without trusting its transport or inventing a GOVI-specific
database.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_io import AtomicWriteError, describe_os_error, write_json_atomic, write_text_atomic


MANIFEST_FILE_NAME = "run-manifest.json"
MANIFEST_SCHEMA_VERSION = 1
# Written first, removed only after the manifest: its presence means the run
# was interrupted. Never inventoried or hashed, so completed bundles are
# byte-identical to ones produced without it.
INCOMPLETE_MARKER_NAME = "run-incomplete"


def mark_run_incomplete(run_dir: Path) -> Path:
    marker = Path(run_dir) / INCOMPLETE_MARKER_NAME
    write_text_atomic(marker, "This run did not finish; its evidence may be partial. Re-run it.\n")
    return marker


def clear_run_incomplete(run_dir: Path) -> None:
    try:
        (Path(run_dir) / INCOMPLETE_MARKER_NAME).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise AtomicWriteError(describe_os_error(Path(run_dir) / INCOMPLETE_MARKER_NAME, exc, "remove")) from exc


def is_run_incomplete(run_dir: Path) -> bool:
    return (Path(run_dir) / INCOMPLETE_MARKER_NAME).exists()


def discard_run_dir_if_empty(run_dir: Path) -> bool:
    """Remove ``run_dir`` when nothing but the incomplete marker is in it."""
    run_dir = Path(run_dir)
    try:
        names = {entry.name for entry in run_dir.iterdir()}
        if names <= {INCOMPLETE_MARKER_NAME}:
            (run_dir / INCOMPLETE_MARKER_NAME).unlink(missing_ok=True)
            run_dir.rmdir()
            return True
    except OSError:
        pass
    return False


def _is_office_lock_file(path: Path) -> bool:
    """Ignore Excel's ephemeral `~$report.xlsx` file, never real evidence."""
    return path.name.startswith("~$") and path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}


@dataclass(frozen=True)
class BundleVerification:
    valid: bool
    messages: list[str]


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def write_run_manifest(
    run_dir: Path,
    *,
    environment: str,
    counts: dict[str, int],
    artifacts: dict[str, Path],
    spec_sha256: str | None = None,
    target_fingerprint: str | None = None,
    vqa_version: str | None = None,
    partial_note: str | None = None,
    profile: str | None = None,
) -> Path:
    """Write a deterministic inventory of a completed run's evidence files.

    Artifact paths must be direct children of ``run_dir``.  Keeping the
    manifest relative makes a bundle safe to copy or archive anywhere while
    rejecting accidental references to credentials or files outside the run.
    """
    run_dir = Path(run_dir).resolve()
    # First protect the core contract: a caller cannot cause this manifest to
    # disclose an arbitrary file by passing a path outside the run directory.
    for name, artifact in artifacts.items():
        artifact = Path(artifact).resolve()
        if artifact.parent != run_dir:
            raise ValueError(f"run-bundle artifact {artifact} is not directly inside {run_dir}")
        if not artifact.is_file():
            raise ValueError(f"run-bundle artifact is missing: {artifact}")
    # Then inventory *all* files already in the completed run: screenshots,
    # traces and specialist-tool output are evidence too, not second-class
    # attachments.  The manifest itself is excluded so re-verification does
    # not recursively hash its own changing bytes.
    files: dict[str, dict[str, Any]] = {}
    for artifact in sorted(
        (path for path in run_dir.rglob("*") if path.is_file() and not _is_office_lock_file(path)),
        key=lambda path: str(path),
    ):
        relative = artifact.relative_to(run_dir).as_posix()
        if relative in (MANIFEST_FILE_NAME, INCOMPLETE_MARKER_NAME):
            continue
        files[relative] = {
            "path": relative,
            "sha256": _digest(artifact),
            "bytes": artifact.stat().st_size,
        }
    payload = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "environment": environment,
        "counts": dict(sorted(counts.items())),
        "artifacts": files,
    }
    if spec_sha256:
        payload["spec_sha256"] = spec_sha256
    if target_fingerprint:
        payload["target_fingerprint"] = target_fingerprint
    if vqa_version:
        payload["vqa_version"] = vqa_version
    if partial_note:
        payload["partial_run"] = partial_note
    if profile and profile != "observe":
        payload["profile"] = profile
    manifest = run_dir / MANIFEST_FILE_NAME
    write_json_atomic(manifest, payload)
    return manifest


def verify_run_manifest(run_dir: Path) -> BundleVerification:
    """Verify that a copied run still has exactly the evidence it declared."""
    run_dir = Path(run_dir).resolve()
    manifest_path = run_dir / MANIFEST_FILE_NAME
    if is_run_incomplete(run_dir):
        return BundleVerification(False, [f"run was interrupted before it finished ({INCOMPLETE_MARKER_NAME} is present); re-run it"])
    if not manifest_path.is_file():
        return BundleVerification(False, [f"missing {MANIFEST_FILE_NAME}"])
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return BundleVerification(False, [f"cannot read {MANIFEST_FILE_NAME}: {exc}"])
    if payload.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        return BundleVerification(False, ["unsupported run-manifest schema version"])
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        return BundleVerification(False, ["run-manifest has no artifacts"])

    messages: list[str] = []
    for name, entry in artifacts.items():
        if not isinstance(entry, dict):
            messages.append(f"{name}: invalid artifact entry")
            continue
        raw_path = entry.get("path")
        expected_digest = entry.get("sha256")
        expected_bytes = entry.get("bytes")
        relative_path = Path(raw_path) if isinstance(raw_path, str) else None
        if (
            relative_path is None
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or relative_path.as_posix() != name
        ):
            messages.append(f"{name}: unsafe artifact path")
            continue
        artifact = run_dir / relative_path
        if not artifact.is_file():
            messages.append(f"{name}: missing {raw_path}")
            continue
        if artifact.stat().st_size != expected_bytes:
            messages.append(f"{name}: byte size differs for {raw_path}")
            continue
        if _digest(artifact) != expected_digest:
            messages.append(f"{name}: SHA-256 differs for {raw_path}")
    declared_paths = set(artifacts)
    actual_paths = {
        path.relative_to(run_dir).as_posix()
        for path in run_dir.rglob("*")
        if path.is_file() and path.name not in (MANIFEST_FILE_NAME, INCOMPLETE_MARKER_NAME) and not _is_office_lock_file(path)
    }
    for unexpected in sorted(actual_paths - declared_paths):
        messages.append(f"unexpected artifact: {unexpected}")
    return BundleVerification(not messages, messages or ["all declared run artifacts match their SHA-256 digests"])


def refresh_manifest_entries(run_dir: Path, relative_paths: list[str]) -> None:
    """Re-hash files a post-run step (``qa cleanup``) legitimately rewrote, so
    the bundle still verifies.  A no-op without a manifest; any other file
    keeps its original digest, so tampering elsewhere is still detected."""
    run_dir = Path(run_dir).resolve()
    manifest_path = run_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        return
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, dict):
        return
    for relative in relative_paths:
        path = run_dir / relative
        if path.is_file():
            artifacts[relative] = {"path": relative, "sha256": _digest(path), "bytes": path.stat().st_size}
    payload["cleanup_retried"] = int(payload.get("cleanup_retried", 0)) + 1
    write_json_atomic(manifest_path, payload)
