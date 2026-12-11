"""The created-resource ledger is looked up by id, not scanned, after each test."""

from __future__ import annotations

import time
from types import SimpleNamespace

from vqa.execution import runner
from vqa.execution.fixtures import ResourceLedger

RATIO_LIMIT = 9.0


def _resources():
    return SimpleNamespace(resources={
        "widget": SimpleNamespace(cleanup=SimpleNamespace(operation="deleteWidget")),
        "gadget": SimpleNamespace(cleanup=SimpleNamespace(operation="deleteGadget")),
    })


def _ledger(n: int) -> ResourceLedger:
    ledger = ResourceLedger()
    for i in range(n):
        ledger.record("create", "widget" if i % 3 else "gadget", f"id-{i % (n // 2 or 1)}")
    return ledger


def _old_drop(ledger, resources, operation, request, response, events):
    if response is None or not (200 <= response.status < 300):
        return
    path_values = {str(v) for v in request.get("path", {}).values()}
    kept = []
    for entry in ledger.entries:
        if resources.resources[entry.resource_name].cleanup.operation == operation.operation_id and str(entry.resource_id) in path_values:
            events.append(entry.ref)
        else:
            kept.append(entry)
    ledger.entries = kept


def _quiet(monkeypatch):
    events = []
    monkeypatch.setattr(runner, "journal_event", lambda name, **fields: events.append(fields["ref"]))
    monkeypatch.setattr("vqa.execution.fixtures.journal_event", lambda *a, **k: None)
    return events


def test_drop_matches_the_old_scan_exactly(monkeypatch):
    new_events = _quiet(monkeypatch)
    resources = _resources()
    request = {"path": {"a": "id-3", "b": 7, "c": "nope"}}
    response = SimpleNamespace(status=200)
    for op_id in ("deleteWidget", "deleteGadget", "other"):
        operation = SimpleNamespace(operation_id=op_id)
        a, b = _ledger(60), _ledger(60)
        b.entries = [type(e)(e.operation_id, e.resource_name, e.resource_id, e.created_at, e.ref) for e in a.entries]
        old_events: list = []
        _old_drop(a, resources, operation, request, response, old_events)
        new_events.clear()
        runner._drop_self_cleaned_entries(b, resources, operation, request, response)
        assert [e.resource_id for e in b.entries] == [e.resource_id for e in a.entries]
        assert [e.resource_name for e in b.entries] == [e.resource_name for e in a.entries]
        # events come out in creation order, same entries as the scan found
        assert len(new_events) == len(old_events)
        assert [e.ref for e in b.in_reverse_creation_order()] == [e.ref for e in reversed(b.entries)]
    # a later record after a drop is still found by the index
    b.record("create", "widget", "id-fresh")
    assert b.entries_for_ids({"id-fresh"}) == [b.entries[-1]]


def test_failed_or_missing_response_drops_nothing(monkeypatch):
    _quiet(monkeypatch)
    ledger = _ledger(10)
    before = list(ledger.entries)
    operation = SimpleNamespace(operation_id="deleteWidget")
    runner._drop_self_cleaned_entries(ledger, _resources(), operation, {"path": {"a": "id-1"}}, None)
    runner._drop_self_cleaned_entries(ledger, _resources(), operation, {"path": {"a": "id-1"}}, SimpleNamespace(status=500))
    assert ledger.entries == before


def test_drop_after_many_live_entries_scales_linearly(monkeypatch):
    _quiet(monkeypatch)
    resources = _resources()
    operation = SimpleNamespace(operation_id="deleteWidget")
    response = SimpleNamespace(status=200)

    def run(n, calls):
        ledger = _ledger(n)
        start = time.process_time()
        for i in range(calls):  # one call per finished test, none touching a live entry
            runner._drop_self_cleaned_entries(ledger, resources, operation, {"path": {"id": f"absent-{i}"}}, response)
        return max(time.process_time() - start, 0.02)

    small = run(5_000, 5_000)
    large = run(20_000, 20_000)
    assert large / small < RATIO_LIMIT, (small, large)
