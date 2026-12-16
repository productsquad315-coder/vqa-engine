"""Crash-safe file writes and a small cross-process advisory lock.

Every evidence file the engine writes (plan, results, manifest, ledger
summaries, findings, resources.yaml...) goes through here so that Ctrl-C,
power loss, a full disk or an antivirus scanner holding the file can never
leave a half-written file at the final path: bytes are written to a sibling
temporary file, flushed and fsynced, then moved into place with ``os.replace``.

Text is encoded and written as bytes, so ``\\n`` is never translated to CRLF
on Windows: the output is byte-identical on every platform (the files are
hashed into the run manifest).
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

_IS_WINDOWS = os.name == "nt"
# Delays between os.replace attempts when Windows reports the target busy
# (antivirus / search indexer / a reader holding it open). Patched to () in tests.
_REPLACE_DELAYS: tuple[float, ...] = (0.02, 0.05, 0.1, 0.2, 0.4, 0.8, 1.0)
# winerror codes: access denied, sharing violation, lock violation
_BUSY_WINERRORS = {5, 32, 33}


class AtomicWriteError(OSError):
    """A write failed; the message is one sentence naming the path and cause."""


def describe_os_error(path: Path | str, exc: BaseException, action: str = "write") -> str:
    code = getattr(exc, "errno", None)
    winerror = getattr(exc, "winerror", None)
    if code == errno.ENOSPC or winerror == 112:
        cause = "the disk is full"
    elif code == errno.EROFS:
        cause = "the location is read-only"
    elif winerror in (32, 33):
        cause = "the file is locked by another program (antivirus, indexer or an open viewer)"
    elif isinstance(exc, PermissionError) or code in (errno.EACCES, errno.EPERM):
        cause = "permission denied (read-only file or folder, or locked by another program)"
    elif code == errno.ENAMETOOLONG or winerror == 206:
        cause = "the path is too long"
    elif isinstance(exc, FileNotFoundError):
        cause = "the folder does not exist"
    else:
        cause = str(getattr(exc, "strerror", None) or exc)
    return f"Cannot {action} {path}: {cause}."


def fs_path(path: Path | str) -> str:
    """Extended-length form on Windows so paths over 260 characters work."""
    text = os.path.abspath(os.fspath(path))
    if _IS_WINDOWS and len(text) >= 248 and not text.startswith("\\\\?\\"):
        if text.startswith("\\\\"):
            return "\\\\?\\UNC\\" + text[2:]
        return "\\\\?\\" + text
    return text


def _fsync_dir(directory: str) -> None:
    if _IS_WINDOWS:
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _replace_with_retry(src: str, dst: str) -> None:
    attempt = 0
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            busy = _IS_WINDOWS and (getattr(exc, "winerror", None) in _BUSY_WINERRORS or exc.errno == errno.EACCES)
            if not busy or attempt >= len(_REPLACE_DELAYS):
                raise
            time.sleep(_REPLACE_DELAYS[attempt])
            attempt += 1


def write_bytes_atomic(path: Path | str, data: bytes) -> Path:
    """Replace ``path`` with ``data`` all-or-nothing. Creates parent folders."""
    path = Path(path)
    target = fs_path(path)
    directory = os.path.dirname(target)
    tmp = os.path.join(directory, f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        os.makedirs(directory, exist_ok=True)
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            _replace_with_retry(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(directory)
    except OSError as exc:
        if isinstance(exc, AtomicWriteError):
            raise
        raise AtomicWriteError(describe_os_error(path, exc)) from exc
    return path


@contextmanager
def atomic_writer(path: Path | str, *, buffering: int = 1 << 20) -> Iterator[Any]:
    """Streaming twin of :func:`write_bytes_atomic`: yields a binary handle on a
    sibling temp file; on a clean exit it is flushed, fsynced and moved over
    ``path``. Any exception (including KeyboardInterrupt) removes the temp file
    and leaves the previous ``path`` untouched."""
    path = Path(path)
    target = fs_path(path)
    directory = os.path.dirname(target)
    tmp = os.path.join(directory, f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        os.makedirs(directory, exist_ok=True)
        handle = open(tmp, "wb", buffering=buffering)
        try:
            try:
                yield handle
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                handle.close()
            _replace_with_retry(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(directory)
    except OSError as exc:
        if isinstance(exc, AtomicWriteError):
            raise
        raise AtomicWriteError(describe_os_error(path, exc)) from exc


def write_text_atomic(path: Path | str, text: str, encoding: str = "utf-8") -> Path:
    return write_bytes_atomic(path, text.encode(encoding))


def json_text(
    payload: Any, *, indent: Optional[int] = 2, sort_keys: bool = True, ensure_ascii: bool = True,
    default: Any = None,
) -> str:
    return json.dumps(payload, sort_keys=sort_keys, indent=indent, ensure_ascii=ensure_ascii, default=default) + "\n"


def write_json_atomic(
    path: Path | str, payload: Any, *, indent: Optional[int] = 2, sort_keys: bool = True,
    ensure_ascii: bool = True, default: Any = None,
) -> Path:
    # Serialize first: an unserializable payload must not even create a temp file.
    return write_text_atomic(
        path, json_text(payload, indent=indent, sort_keys=sort_keys, ensure_ascii=ensure_ascii, default=default)
    )


# --------------------------------------------------------------------------
# Cross-process advisory lock (exclusive-create lock file, PID + start time).

class LockTimeoutError(RuntimeError):
    """Another live process holds the lock; the message says who and how to proceed."""


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _IS_WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel32.GetLastError() == 5  # access denied => exists
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_owner(lock: str) -> dict[str, Any]:
    try:
        with open(lock, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _unlink_retry(path: str) -> None:
    # Windows refuses to delete a file another thread/process has open for a
    # moment (a waiter reading the owner record); a lock that is never
    # released would block everyone until the owner PID dies.
    for _ in range(40):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            time.sleep(0.05)
        except OSError:
            return


@contextmanager
def advisory_lock(
    lock_path: Path | str, *, purpose: str = "a Govi Testing Engine command", timeout: float = 30.0, poll: float = 0.1,
) -> Iterator[None]:
    """Hold ``lock_path`` exclusively; never wait longer than ``timeout`` seconds.

    A lock whose owner PID is gone is stale and is taken over. A lock file that
    is unreadable and older than 60s is also treated as stale (owner died
    between create and write)."""
    lock = fs_path(lock_path)
    deadline = time.monotonic() + timeout
    token = secrets.token_hex(8)
    record = json.dumps({"pid": os.getpid(), "started": time.time(), "purpose": purpose, "token": token})
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            owner = _read_lock_owner(lock)
            pid = owner.get("pid")
            stale = False
            if isinstance(pid, int):
                stale = not pid_alive(pid)
            else:
                try:
                    stale = time.time() - os.path.getmtime(lock) > 60
                except OSError:
                    continue  # vanished between checks; retry create
            if stale:
                if _read_lock_owner(lock) == owner:  # not re-taken since we looked
                    _unlink_retry(lock)
                continue
            if time.monotonic() >= deadline:
                who = f"process {pid}" if isinstance(pid, int) else "another process"
                raise LockTimeoutError(
                    f"Another Govi Testing Engine command ({owner.get('purpose', 'unknown')}, {who}) has held {lock_path} "
                    f"for over {timeout:g}s; wait for it to finish, or delete that file if it is left over."
                ) from None
            time.sleep(poll)
            continue
        except OSError as exc:
            raise AtomicWriteError(describe_os_error(lock_path, exc, "create lock file")) from exc
        else:
            try:
                os.write(fd, record.encode("utf-8"))
            finally:
                os.close(fd)
            break
    try:
        yield
    finally:
        if _read_lock_owner(lock).get("token") == token:
            _unlink_retry(lock)


__all__ = [
    "AtomicWriteError", "LockTimeoutError", "advisory_lock", "atomic_writer", "describe_os_error", "fs_path",
    "json_text", "pid_alive", "write_bytes_atomic", "write_json_atomic", "write_text_atomic",
]
