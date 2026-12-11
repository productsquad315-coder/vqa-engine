"""`retry_cleanup` against the local fake Widget API: only listed ids, only the
configured cleanup operation, and refusal when the target differs."""

import json

import httpx
import pytest
import yaml

from vqa.cleanup import CLEANUP_FILE_NAME, retry_cleanup, write_cleanup_manifest
from vqa.config import load_qa_project
from vqa.execution.ledger_journal import LEDGER_JOURNAL_NAME, LedgerJournal, new_ref
from vqa.resource_integrity import evaluate_resource_integrity
from vqa.run_bundle import verify_run_manifest, write_run_manifest

HEADERS = {"X-Widget-API-Key": "test-secret-value"}


def _create_widget(live_server) -> str:
    response = httpx.post(f"{live_server.base_url}/widgets", json={"app_id": "app_1", "label": "cleanup-test", "quantity": 1, "asset_type": "badge", "metadata": {"note": "n"}}, headers=HEADERS)
    assert response.status_code == 201, response.text
    return response.json()["widget_id"]


def _status(live_server, widget_id: str) -> int:
    return httpx.get(f"{live_server.base_url}/widgets/{widget_id}", headers=HEADERS).status_code


def _record_created(run_dir, widget_ids):
    journal = LedgerJournal(run_dir / LEDGER_JOURNAL_NAME)
    for widget_id in widget_ids:
        journal.emit("created", ref=new_ref(), operation_id="createWidget", resource_name="widget", resource_id=widget_id)


def _with_lifecycle(project_dir):
    path = project_dir / "resources.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["resources"]["widget"]["read"] = {"operation": "getWidget", "path": {"widget_id": "{id}"}}
    doc["resources"]["widget"]["lifecycle"] = {"not_found_status": 404}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


@pytest.fixture()
def run_dir(tmp_path):
    path = tmp_path / "run"
    path.mkdir()
    return path


def test_only_the_ledger_proven_ids_are_deleted(widget_project, live_server, run_dir):
    ours = [_create_widget(live_server), _create_widget(live_server)]
    bystander = _create_widget(live_server)
    _record_created(run_dir, ours)
    project = load_qa_project(widget_project)
    assert write_cleanup_manifest(run_dir, project, "local") is not None
    listed = json.loads((run_dir / CLEANUP_FILE_NAME).read_text(encoding="utf-8"))
    assert [e["id"] for e in listed["resources"]] == ours
    assert listed["resources"][0]["cleanup"] == {
        "operation": "deleteWidget", "method": "DELETE", "path_template": "/widgets/{widget_id}",
        "path": {"widget_id": ours[0]}, "query": {}, "body": None,
    }

    dry = retry_cleanup(run_dir, widget_project, environment="local")
    assert dry.dry_run and [a.outcome for a in dry.actions] == ["planned", "planned"]
    assert [a.request for a in dry.actions] == [f"DELETE /widgets/{i}" for i in ours]
    assert all(_status(live_server, i) == 200 for i in ours), "a dry run must not delete anything"

    report = retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert report.ok and report.remaining == 0
    assert [_status(live_server, i) for i in ours] == [404, 404]
    assert _status(live_server, bystander) == 200
    assert evaluate_resource_integrity(run_dir).passed
    assert json.loads((run_dir / CLEANUP_FILE_NAME).read_text(encoding="utf-8"))["complete"] is True


def test_delete_404_is_gone_only_if_the_resource_declares_that_absent_status(widget_project, live_server, run_dir):
    _record_created(run_dir, ["w_never_existed"])
    project = load_qa_project(widget_project)
    write_cleanup_manifest(run_dir, project, "local")

    # No lifecycle: a 404 does not prove "already gone" -- it stays outstanding.
    report = retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert not report.ok and report.remaining == 1
    assert report.actions[0].outcome == "failed" and "404" in report.actions[0].detail
    assert json.loads((run_dir / CLEANUP_FILE_NAME).read_text(encoding="utf-8"))["resources"][0]["id"] == "w_never_existed"

    # With lifecycle.not_found_status: 404 it is treated as gone (and the re-read confirms it).
    _with_lifecycle(widget_project)
    report = retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert report.ok and report.actions[0].outcome == "already_gone" and report.remaining == 0
    assert evaluate_resource_integrity(run_dir).passed


def test_environment_or_target_mismatch_is_refused(widget_project, live_server, run_dir):
    widget_id = _create_widget(live_server)
    _record_created(run_dir, [widget_id])
    write_cleanup_manifest(run_dir, load_qa_project(widget_project), "local")

    qa_path = widget_project / "qa.yaml"
    qa = yaml.safe_load(qa_path.read_text(encoding="utf-8"))
    qa["environments"]["staging"] = {**qa["environments"]["local"], "url": "http://127.0.0.1:9"}
    qa_path.write_text(yaml.safe_dump(qa), encoding="utf-8")

    report = retry_cleanup(run_dir, widget_project, environment="staging", dry_run=False)
    assert report.refused and "environment" in report.refused and report.actions == []
    assert _status(live_server, widget_id) == 200

    # Same environment name, but the URL behind it changed since the run.
    qa["environments"]["local"]["url"] = "http://127.0.0.1:9"
    qa_path.write_text(yaml.safe_dump(qa), encoding="utf-8")
    report = retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert report.refused and "fingerprint" in report.refused


def test_retry_refreshes_the_run_manifest_so_the_bundle_still_verifies(widget_project, live_server, run_dir):
    widget_id = _create_widget(live_server)
    _record_created(run_dir, [widget_id])
    (run_dir / "results.json").write_text("{}", encoding="utf-8")
    write_cleanup_manifest(run_dir, load_qa_project(widget_project), "local")
    write_run_manifest(run_dir, environment="local", counts={}, artifacts={"results": run_dir / "results.json"})
    assert verify_run_manifest(run_dir).valid

    retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert verify_run_manifest(run_dir).valid
    (run_dir / "results.json").write_text("{ }", encoding="utf-8")  # other evidence is still protected
    assert not verify_run_manifest(run_dir).valid


def test_a_resource_missing_from_config_or_with_a_changed_cleanup_is_skipped_not_guessed(widget_project, live_server, run_dir):
    widget_id = _create_widget(live_server)
    _record_created(run_dir, [widget_id])
    write_cleanup_manifest(run_dir, load_qa_project(widget_project), "local")
    path = run_dir / CLEANUP_FILE_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["resources"][0]["cleanup"]["operation"] = "somethingElse"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    report = retry_cleanup(run_dir, widget_project, environment="local", dry_run=False)
    assert report.actions[0].outcome == "skipped" and report.remaining == 1
    assert _status(live_server, widget_id) == 200
