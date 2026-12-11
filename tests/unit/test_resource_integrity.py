"""The resource-integrity gate and the durable ledger journal."""

import json

from vqa.execution.ledger_journal import (
    LEDGER_JOURNAL_NAME, LedgerJournal, merge_ledger_journals, read_events,
)
from vqa.resource_integrity import evaluate_resource_integrity, write_integrity_files


def _journal(tmp_path, **kwargs):
    return LedgerJournal(tmp_path / LEDGER_JOURNAL_NAME, **kwargs)


def _clean(journal, ref, rid="1", resource="pet"):
    base = dict(ref=ref, resource_name=resource, resource_id=rid)
    journal.emit("cleanup_attempted", operation_id="deletePet", **base)
    journal.emit("cleanup_succeeded", operation_id="deletePet", status=200, **base)
    journal.emit("absent_verified", operation_id="getPet", status=404, **base)


def _create(journal, ref, rid="1", resource="pet"):
    journal.emit("created", ref=ref, operation_id="addPet", resource_name=resource, resource_id=rid)


def test_clean_run_passes(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a"); _clean(j, "a")
    result = evaluate_resource_integrity(tmp_path)
    assert result.passed and (result.created, result.cleaned, result.orphans, result.problems) == (1, 1, [], [])


def test_empty_or_missing_ledger_passes(tmp_path):
    assert evaluate_resource_integrity(tmp_path).passed


def test_created_but_never_cleaned_fails(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    result = evaluate_resource_integrity(tmp_path)
    assert not result.passed and "never cleaned up" in result.problems[0]
    assert result.orphans[0]["id"] == "1" and result.orphans[0]["resource"] == "pet"


def test_failed_deletion_fails_with_the_recorded_reason(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    j.emit("cleanup_attempted", ref="a", resource_name="pet", resource_id="1")
    j.emit("cleanup_failed", ref="a", resource_name="pet", resource_id="1", status=500, reason="returned 500")
    result = evaluate_resource_integrity(tmp_path)
    assert not result.passed and "deletion failed: returned 500" in result.problems[0]


def test_a_later_successful_retry_clears_an_earlier_failure(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    j.emit("cleanup_failed", ref="a", resource_name="pet", resource_id="1", reason="boom")
    _clean(j, "a")
    assert evaluate_resource_integrity(tmp_path).passed


def test_successful_read_after_delete_fails(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    j.emit("cleanup_succeeded", ref="a", resource_name="pet", resource_id="1", status=200)
    j.emit("still_readable", ref="a", resource_name="pet", resource_id="1", status=200)
    result = evaluate_resource_integrity(tmp_path)
    assert not result.passed and "still readable after deletion (HTTP 200)" in result.problems[0]
    assert result.cleaned == 0 and len(result.orphans) == 1


def test_created_without_an_id_fails_and_is_not_an_orphan(tmp_path):
    j = _journal(tmp_path)
    j.emit("created", ref="a", operation_id="addPet", resource_name="pet", resource_id=None, reason="no $.id")
    result = evaluate_resource_integrity(tmp_path)
    assert not result.passed and result.problems[0].startswith("missing cleanup id")
    assert result.orphans == []


def test_a_reused_id_is_judged_per_creation(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a", "7"); _clean(j, "a", "7")
    _create(j, "b", "7")  # same id created again and left behind
    result = evaluate_resource_integrity(tmp_path)
    assert not result.passed and result.created == 2 and result.cleaned == 1 and len(result.orphans) == 1


def test_torn_last_line_from_a_killed_process_is_ignored(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    with (tmp_path / LEDGER_JOURNAL_NAME).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "cleanup_succ')
    assert [e["event"] for e in read_events(tmp_path / LEDGER_JOURNAL_NAME)] == ["created"]
    assert not evaluate_resource_integrity(tmp_path).passed


def test_each_event_is_on_disk_as_soon_as_it_is_emitted(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a")
    lines = (tmp_path / LEDGER_JOURNAL_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["resource_id"] == "1"


def test_secrets_are_scrubbed_from_reasons_but_ids_are_kept(tmp_path):
    j = _journal(tmp_path, secrets=["hunter2-secret"])
    _create(j, "a", "abc")
    j.emit("cleanup_failed", ref="a", resource_name="pet", resource_id="abc", reason="denied for hunter2-secret")
    text = (tmp_path / LEDGER_JOURNAL_NAME).read_text(encoding="utf-8")
    assert "hunter2-secret" not in text and '"resource_id": "abc"' in text


def test_ids_of_resources_named_sensitive_are_masked(tmp_path):
    j = _journal(tmp_path, id_redacted_resources=["session"])
    _create(j, "a", "tok-123", resource="session")
    assert "tok-123" not in (tmp_path / LEDGER_JOURNAL_NAME).read_text(encoding="utf-8")


def test_worker_journals_merge_in_time_order_and_are_removed(tmp_path):
    main = tmp_path / LEDGER_JOURNAL_NAME
    LedgerJournal(main.with_name("resource-ledger.worker-gw0.jsonl")).emit("created", ref="a", resource_name="pet", resource_id="1")
    LedgerJournal(main.with_name("resource-ledger.worker-gw1.jsonl")).emit("created", ref="b", resource_name="pet", resource_id="2")
    merge_ledger_journals(main)
    assert [e["ref"] for e in read_events(main)] == ["a", "b"]
    assert not list(tmp_path.glob("resource-ledger.worker-*"))


def test_summary_files_are_written(tmp_path):
    j = _journal(tmp_path)
    _create(j, "a"); _create(j, "b", "2")
    _clean(j, "a")
    result = write_integrity_files(tmp_path)
    summary = json.loads((tmp_path / "resource-ledger.json").read_text(encoding="utf-8"))
    assert (summary["created"], summary["cleaned"], summary["failed"]) == (2, 1, 0)
    assert summary["orphans"][0]["id"] == "2"
    assert json.loads((tmp_path / "resource-integrity.json").read_text(encoding="utf-8"))["passed"] is result.passed is False
