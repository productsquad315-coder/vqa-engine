"""Durable, append-only record of every resource a run creates and removes.

One JSON line per event is appended (open/append/close, so the bytes are in
the OS before the next request is sent) to ``resource-ledger.jsonl`` in the
run folder.  The in-memory ``ResourceLedger`` is what drives cleanup; this
journal is the evidence that survives a killed process and feeds the
resource-integrity gate and the emergency cleanup manifest.

Events (all carry ``ref``, which ties one created resource to its later
events, so a reused id is never confused with an earlier one):
  created, cleanup_attempted, cleanup_succeeded, cleanup_failed,
  absent_verified, still_readable.

Best-effort by design: a journal write failure must never fail a test.
Each pytest process (an xdist worker is one) configures its own journal.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from ..atomic_io import write_text_atomic

LEDGER_JOURNAL_NAME = "resource-ledger.jsonl"
REDACTED_ID = "[REDACTED]"

EVENTS = {
    "created", "cleanup_attempted", "cleanup_succeeded", "cleanup_failed",
    "absent_verified", "still_readable",
}


class LedgerJournal:
    def __init__(
        self, path: Path, secrets: Iterable[str] = (), id_redacted_resources: Iterable[str] = ()
    ) -> None:
        self.path = Path(path)
        self.secrets = {s for s in secrets if s}
        self.id_redacted_resources = set(id_redacted_resources)
        self.test_id: Optional[str] = None

    def emit(self, event: str, **fields: Any) -> None:
        from .redact import scrub_text

        record: dict[str, Any] = {
            "event": event,
            "ts": datetime.now(timezone.utc).isoformat(),
            "test_id": self.test_id,
        }
        record.update({k: v for k, v in fields.items() if v is not None or k == "resource_id"})
        if record.get("resource_name") in self.id_redacted_resources and record.get("resource_id") is not None:
            record["resource_id"] = REDACTED_ID
            record["id_redacted"] = True
        if isinstance(record.get("reason"), str):
            record["reason"] = scrub_text(record["reason"], self.secrets)
        if isinstance(record.get("resource_id"), (int, float)):
            record["resource_id"] = str(record["resource_id"])
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, sort_keys=True, ensure_ascii=True, default=str) + "\n")
                fh.flush()
        except Exception:
            pass


_active: Optional[LedgerJournal] = None


def configure_ledger_journal(journal: Optional[LedgerJournal]) -> None:
    global _active
    _active = journal


def set_journal_test(test_id: Optional[str]) -> None:
    if _active is not None:
        _active.test_id = test_id


def new_ref() -> str:
    return uuid.uuid4().hex[:12]


def journal_event(event: str, **fields: Any) -> None:
    if _active is not None:
        _active.emit(event, **fields)


def read_events(path: Path) -> list[dict[str, Any]]:
    """Parse a journal, skipping the line being written when a process died."""
    path = Path(path)
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("event") in EVENTS:
            events.append(record)
    return events


def merge_ledger_journals(path: Path) -> None:
    """Fold sibling per-worker journals into ``path`` (ordered by timestamp)."""
    path = Path(path)
    workers = sorted(path.parent.glob(f"{path.stem}.worker-*{path.suffix}"))
    if not workers:
        return
    events = read_events(path)
    for worker in workers:
        events.extend(read_events(worker))
    events.sort(key=lambda e: e.get("ts", ""))  # stable: ties keep file order
    write_text_atomic(
        path, "".join(json.dumps(record, sort_keys=True, ensure_ascii=True, default=str) + "\n" for record in events)
    )
    for worker in workers:
        worker.unlink()
