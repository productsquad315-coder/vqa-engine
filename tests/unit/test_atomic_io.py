"""Crash-safety, run-folder claiming and the advisory lock."""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
import threading
from pathlib import Path

import pytest

from vqa import atomic_io
from vqa.atomic_io import (
    AtomicWriteError,
    LockTimeoutError,
    advisory_lock,
    write_bytes_atomic,
    write_json_atomic,
    write_text_atomic,
)
from vqa.orchestrate import create_run_dir
from vqa.plan.model import Plan, write_plan_json
from vqa.results.model import write_results_json
from vqa.run_bundle import (
    INCOMPLETE_MARKER_NAME,
    discard_run_dir_if_empty,
    is_run_incomplete,
    clear_run_incomplete,
    mark_run_incomplete,
    verify_run_manifest,
    write_run_manifest,
)


def _litter(folder: Path) -> list[str]:
    return [p.name for p in folder.iterdir() if p.name.endswith(".tmp")]


def test_bytes_are_written_verbatim_with_lf(tmp_path):
    target = tmp_path / "sub" / "a.json"
    write_text_atomic(target, "a\nb\n")
    assert target.read_bytes() == b"a\nb\n"  # no CRLF translation on Windows
    write_json_atomic(target, {"b": 1, "a": "\u00e9"})
    assert target.read_bytes() == b'{\n  "a": "\\u00e9",\n  "b": 1\n}\n'


def test_plan_bytes_are_unchanged_by_atomic_write(tmp_path):
    path = tmp_path / "plan.json"
    write_plan_json(Plan(tests=[], skips=[]), path)
    assert path.read_bytes() == json.dumps({"skips": [], "tests": []}, sort_keys=True, indent=2).encode() + b"\n"


def test_crash_before_replace_keeps_previous_file_and_leaves_no_temp(tmp_path, monkeypatch):
    target = tmp_path / "results.json"
    write_text_atomic(target, "OLD\n")

    def boom(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(KeyboardInterrupt):
        write_text_atomic(target, "NEW-HALF-WRITTEN\n")
    assert target.read_text() == "OLD\n"
    assert _litter(tmp_path) == []


def test_crash_while_writing_keeps_previous_file(tmp_path, monkeypatch):
    target = tmp_path / "results.json"
    write_text_atomic(target, "OLD\n")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")))
    with pytest.raises(AtomicWriteError) as caught:
        write_results_json([], target)
    assert str(target) in str(caught.value) and "disk is full" in str(caught.value)
    assert target.read_text() == "OLD\n"
    assert _litter(tmp_path) == []


def test_unserializable_payload_never_touches_the_target(tmp_path):
    target = tmp_path / "x.json"
    write_text_atomic(target, "OLD\n")
    with pytest.raises(TypeError):
        write_json_atomic(target, {"a": object()})
    assert target.read_text() == "OLD\n"
    assert _litter(tmp_path) == []


def test_permission_error_is_one_sentence_naming_path(tmp_path, monkeypatch):
    target = tmp_path / "plan.json"

    def deny(src, dst):
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(os, "replace", deny)
    monkeypatch.setattr(atomic_io, "_REPLACE_DELAYS", ())
    with pytest.raises(AtomicWriteError) as caught:
        write_bytes_atomic(target, b"x")
    message = str(caught.value)
    assert str(target) in message and "permission denied" in message and "\n" not in message
    assert isinstance(caught.value, OSError)
    assert _litter(tmp_path) == []


def test_transient_lock_on_windows_is_retried(tmp_path, monkeypatch):
    target = tmp_path / "plan.json"
    real = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            err = PermissionError(errno.EACCES, "sharing violation")
            err.winerror = 32
            raise err
        return real(src, dst)

    monkeypatch.setattr(atomic_io, "_IS_WINDOWS", True)
    monkeypatch.setattr(atomic_io, "_REPLACE_DELAYS", (0, 0, 0))
    monkeypatch.setattr(atomic_io.os, "replace", flaky)
    write_text_atomic(target, "ok\n")
    assert target.read_text() == "ok\n" and calls["n"] == 3


def test_directory_in_the_way_is_a_clean_error(tmp_path):
    (tmp_path / "plan.json").mkdir()
    with pytest.raises(AtomicWriteError):
        write_text_atomic(tmp_path / "plan.json", "x")
    assert _litter(tmp_path) == []


# ---- run-folder claiming -------------------------------------------------

def test_create_run_dir_suffixes_existing_names(tmp_path):
    runs = tmp_path / "runs"
    names = [create_run_dir(runs, "r").name for _ in range(3)]
    assert names == ["r", "r-2", "r-3"]


def test_create_run_dir_is_race_free_across_threads(tmp_path):
    runs = tmp_path / "runs"
    got: list[str] = []
    barrier = threading.Barrier(16)

    def claim():
        barrier.wait()
        got.append(create_run_dir(runs, "same-second").name)

    threads = [threading.Thread(target=claim) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(got)) == 16


def _claim_in_process(runs: str, queue) -> None:
    queue.put(create_run_dir(Path(runs), "same-second").name)


def test_create_run_dir_is_race_free_across_processes(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_claim_in_process, args=(str(tmp_path / "runs"), queue)) for _ in range(6)]
    [p.start() for p in procs]
    names = [queue.get(timeout=60) for _ in procs]
    [p.join(60) for p in procs]
    assert len(set(names)) == 6


# ---- incomplete-run marker ----------------------------------------------

def _bundle(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    for name in ("plan.json", "results.json"):
        (run / name).write_text("{}\n")
    return run


def test_marker_makes_verify_fail_and_is_not_hashed(tmp_path):
    run = _bundle(tmp_path)
    mark_run_incomplete(run)
    assert is_run_incomplete(run)
    write_run_manifest(run, environment="e", counts={}, artifacts={"plan": run / "plan.json"})
    manifest = json.loads((run / "run-manifest.json").read_text())
    assert INCOMPLETE_MARKER_NAME not in manifest["artifacts"]
    result = verify_run_manifest(run)
    assert not result.valid and "interrupted" in result.messages[0]
    clear_run_incomplete(run)
    assert verify_run_manifest(run).valid


def test_manifest_bytes_identical_with_and_without_marker(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    a, b = _bundle(tmp_path / "x"), _bundle(tmp_path / "y")
    mark_run_incomplete(a)
    write_run_manifest(a, environment="e", counts={}, artifacts={"plan": a / "plan.json"})
    write_run_manifest(b, environment="e", counts={}, artifacts={"plan": b / "plan.json"})
    assert (a / "run-manifest.json").read_bytes() == (b / "run-manifest.json").read_bytes()


def test_discard_only_removes_a_dir_holding_just_the_marker(tmp_path):
    run = tmp_path / "r"
    run.mkdir()
    mark_run_incomplete(run)
    assert discard_run_dir_if_empty(run) and not run.exists()
    run.mkdir()
    mark_run_incomplete(run)
    (run / "resource-ledger.jsonl").write_text("{}\n")
    assert not discard_run_dir_if_empty(run) and run.exists()


# ---- advisory lock -------------------------------------------------------

def test_lock_is_exclusive_and_released(tmp_path):
    lock = tmp_path / "x.lock"
    with advisory_lock(lock):
        assert lock.exists()
        with pytest.raises(LockTimeoutError) as caught:
            with advisory_lock(lock, timeout=0.2, poll=0.05):
                pass
        assert str(lock) in str(caught.value)
    assert not lock.exists()
    with advisory_lock(lock, timeout=0.2):
        pass


def test_stale_lock_from_dead_process_is_taken_over(tmp_path):
    lock = tmp_path / "x.lock"
    lock.write_text(json.dumps({"pid": 2**22 + 12345, "started": 0, "purpose": "old"}))
    with advisory_lock(lock, timeout=1):
        assert json.loads(lock.read_text())["pid"] == os.getpid()
    assert not lock.exists()


def test_write_lock_serialises_threads(tmp_path):
    from vqa.plan import write_lock

    path = tmp_path / "plan.lock.json"
    errors: list[BaseException] = []

    def go():
        try:
            for _ in range(5):
                write_lock(Plan(tests=[], skips=[]), path)
                json.loads(path.read_text())  # never half-written
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.lock.json"]
