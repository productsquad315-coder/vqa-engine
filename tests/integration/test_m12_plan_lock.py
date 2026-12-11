"""qa run's plan.lock.json awareness, end to end: qa_run_full reports drift
(or its absence) via RunFolderResult.plan_diff, backed by a real plan.json
written to a real run folder."""

from pathlib import Path

from vqa.orchestrate import qa_run_full
from vqa.plan import lock_path, write_lock, build_plan
from vqa.config import load_qa_project


def test_no_lockfile_means_plan_diff_is_none(widget_project, live_server):
    result = qa_run_full(widget_project, environment="local")
    assert result.plan_diff is None


def test_locked_and_unchanged_plan_has_no_drift(widget_project, live_server):
    project = load_qa_project(widget_project)
    plan = build_plan(project, "local")
    write_lock(plan, lock_path(widget_project))

    result = qa_run_full(widget_project, environment="local")
    assert result.plan_diff is not None
    assert not result.plan_diff.has_drift


def test_a_changed_qa_yaml_shows_up_as_drift(widget_project, live_server):
    import yaml

    project = load_qa_project(widget_project)
    plan = build_plan(project, "local")
    write_lock(plan, lock_path(widget_project))

    qa_yaml_path = Path(widget_project) / "qa.yaml"
    config = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8"))
    config["validation_error_status"] = 400
    qa_yaml_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = qa_run_full(widget_project, environment="local")
    assert result.plan_diff.has_drift
    assert len(result.plan_diff.changed) > 0
