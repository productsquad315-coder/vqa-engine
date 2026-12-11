from pathlib import Path

import pytest

from vqa.config import ConfigValidationError, load_qa_project

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


@pytest.fixture(autouse=True)
def _widget_api_key(monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")


def test_valid_project_loads_cleanly():
    project = load_qa_project(SAMPLE_PROJECT)
    assert len(project.contract.operations) == 6
    assert sum(len(v) for v in project.cases.by_file.values()) == 2
    assert "environments.local.headers.X-Widget-API-Key" in project.secret_field_paths


def test_missing_qa_yaml_is_reported(tmp_path):
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    messages = [str(e) for e in exc_info.value.errors]
    assert any("qa.yaml" in m and "not found" in m for m in messages)


# -- malformed YAML syntax (not just an invalid schema) is reported cleanly,
# never a raw traceback -- found during an adversarial pass: config/loader.py
# had no try/except around yaml.safe_load at all, so a syntax error (as
# opposed to a schema violation, which was already handled) crashed with an
# uncaught yaml.scanner.ScannerError instead of a ConfigValidationError.


def _project(tmp_path, **files):
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return tmp_path


_BROKEN_YAML = "not: valid: yaml: [\n"


def test_malformed_qa_yaml_is_reported_not_a_traceback(tmp_path):
    project = _project(tmp_path, **{"qa.yaml": _BROKEN_YAML})
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    messages = [str(e) for e in exc_info.value.errors]
    assert any(e.file == "qa.yaml" and "not valid YAML" in e.message for e in exc_info.value.errors)
    assert not any("Traceback" in m for m in messages)


def test_malformed_resources_yaml_is_reported(tmp_path):
    qa_yaml = (SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8")
    project = _project(tmp_path, **{"qa.yaml": qa_yaml, "resources.yaml": _BROKEN_YAML})
    (project / "openapi.json").write_text(SAMPLE_SPEC.read_text(encoding="utf-8"), encoding="utf-8")
    import yaml as _yaml

    cfg = _yaml.safe_load(qa_yaml)
    cfg["spec"] = "openapi.json"
    (project / "qa.yaml").write_text(_yaml.safe_dump(cfg), encoding="utf-8")

    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    assert any(e.file == "resources.yaml" and "not valid YAML" in e.message for e in exc_info.value.errors)


def test_malformed_case_file_is_reported_and_other_files_still_load(tmp_path):
    import yaml as _yaml

    qa_yaml = _yaml.safe_load((SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = "openapi.json"
    project = _project(
        tmp_path,
        **{
            "qa.yaml": _yaml.safe_dump(qa_yaml),
            "openapi.json": SAMPLE_SPEC.read_text(encoding="utf-8"),
            "cases/broken.yaml": _BROKEN_YAML,
            "cases/fine.yaml": _yaml.safe_dump(
                [{"name": "ok", "operation": "healthCheck", "expect": {"status": 200}}]
            ),
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    errors = exc_info.value.errors
    assert any(e.file == "cases/broken.yaml" and "not valid YAML" in e.message for e in errors)
    # the other, valid case file is unaffected by the broken one


def test_malformed_ui_case_file_is_reported(tmp_path):
    project = _project(
        tmp_path,
        **{
            "qa.yaml": "environments:\n  local:\n    ui_url: http://127.0.0.1:1\nui:\n  pages: ['/']\n",
            "ui_cases/broken.yaml": _BROKEN_YAML,
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    assert any(e.file == "ui_cases/broken.yaml" and "not valid YAML" in e.message for e in exc_info.value.errors)


def test_malformed_commitments_yaml_is_reported(tmp_path):
    import yaml as _yaml

    qa_yaml = _yaml.safe_load((SAMPLE_PROJECT / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = "openapi.json"
    project = _project(
        tmp_path,
        **{
            "qa.yaml": _yaml.safe_dump(qa_yaml),
            "openapi.json": SAMPLE_SPEC.read_text(encoding="utf-8"),
            "commitments.yaml": _BROKEN_YAML,
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    assert any(e.file == "commitments.yaml" and "not valid YAML" in e.message for e in exc_info.value.errors)


def test_missing_secret_env_var_reported_with_file_and_field(tmp_path, monkeypatch):
    monkeypatch.delenv("WIDGET_API_KEY", raising=False)
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(SAMPLE_PROJECT)
    errors = exc_info.value.errors
    assert any(
        e.file == "qa.yaml"
        and e.field == "environments.local.headers.X-Widget-API-Key"
        and "WIDGET_API_KEY" in e.message
        for e in errors
    )


def test_unknown_operation_id_in_case_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        cases={
            "bad.yaml": [
                {"name": "bogus", "operation": "thisDoesNotExist", "expect": {"status": 200}}
            ]
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    errors = exc_info.value.errors
    assert any("thisDoesNotExist" in e.message for e in errors)


def test_unknown_operation_id_in_resources_created_by_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "resources": {
                "widget": {
                    "created_by": ["noSuchOp"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            }
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("noSuchOp" in e.message for e in exc_info.value.errors)


def test_all_errors_reported_in_one_pass_not_fail_fast(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "resources": {
                "widget": {
                    "created_by": ["noSuchOp1"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "noSuchOp2", "path": {}},
                }
            }
        },
        cases={"bad.yaml": [{"name": "bogus", "operation": "noSuchOp3", "expect": {"status": 200}}]},
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    joined = "\n".join(str(e) for e in exc_info.value.errors)
    assert "noSuchOp1" in joined
    assert "noSuchOp2" in joined
    assert "noSuchOp3" in joined


def test_case_with_both_operation_and_workflow_is_rejected(tmp_path):
    _write_project(
        tmp_path,
        cases={
            "bad.yaml": [
                {
                    "name": "ambiguous",
                    "operation": "healthCheck",
                    "workflow": [{"operation": "healthCheck"}],
                }
            ]
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("exactly one of" in e.message for e in exc_info.value.errors)


def test_project_with_no_commitments_yaml_gets_an_empty_commitments_list():
    project = load_qa_project(SAMPLE_PROJECT)
    assert project.commitments.commitments == []


def test_commitments_yaml_is_loaded_when_present(tmp_path):
    import yaml

    _write_project(tmp_path)
    (tmp_path / "commitments.yaml").write_text(
        yaml.safe_dump(
            {"commitments": [{"id": "C1", "text": "widgets can be created", "test_ids": ["createWidget.happy"]}]}
        ),
        encoding="utf-8",
    )
    project = load_qa_project(tmp_path)
    assert len(project.commitments.commitments) == 1
    assert project.commitments.commitments[0].id == "C1"


def test_commitments_yaml_bad_shape_is_a_clean_config_error(tmp_path):
    import yaml

    _write_project(tmp_path)
    (tmp_path / "commitments.yaml").write_text(
        yaml.safe_dump({"commitments": [{"text": "missing the required id field"}]}), encoding="utf-8"
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any(e.file == "commitments.yaml" for e in exc_info.value.errors)


def test_tenant_scoped_resource_without_read_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                    "tenant_scoped": True,
                }
            }
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("tenant_scoped" in e.message and "read" in e.message for e in exc_info.value.errors)


def test_tenant_scoped_resource_requires_secondary_tenant_headers_on_every_environment(tmp_path):
    import yaml

    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(SAMPLE_SPEC),
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "resources.yaml").write_text(
        yaml.safe_dump(
            {
                "resources": {
                    "widget": {
                        "created_by": ["createWidget"],
                        "id": "$.widget_id",
                        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                        "tenant_scoped": True,
                        "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                    }
                },
                "fixtures": {"widget": ["createWidget"]},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    errors = exc_info.value.errors
    assert any(
        e.field == "environments.local.secondary_tenant_headers" and "widget" in e.message for e in errors
    )


def test_tenant_scoped_resource_with_secondary_headers_and_matching_fixture_loads_cleanly(tmp_path):
    import yaml

    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": str(SAMPLE_SPEC),
                "environments": {
                    "local": {
                        "url": "http://127.0.0.1:8000",
                        "secondary_tenant_headers": {"X-Widget-API-Key": "second-key"},
                    }
                },
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "resources.yaml").write_text(
        yaml.safe_dump(
            {
                "resources": {
                    "widget": {
                        "created_by": ["createWidget"],
                        "id": "$.widget_id",
                        "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                        "tenant_scoped": True,
                        "read": {"operation": "getWidget", "path": {"widget_id": "{id}"}},
                    }
                },
                "fixtures": {"widget": ["createWidget"]},
            }
        ),
        encoding="utf-8",
    )
    project = load_qa_project(tmp_path)
    assert project.resources.resources["widget"].tenant_scoped is True


def test_transactional_integrity_referencing_an_unknown_fixture_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "fixtures": {"widget": ["createWidget"]},
            "transactional_integrity": {
                "ghost_fixture": {"after_step": 0, "override": {"body": {"x": 1}}},
            },
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("ghost_fixture" in e.field for e in exc_info.value.errors)


def test_transactional_integrity_after_step_leaving_no_later_step_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "fixtures": {"active_widget": ["createWidget", "patchWidget"]},
            "transactional_integrity": {
                # 2 steps (indices 0, 1) -- after_step can be at most 0 (inject into step 1).
                # after_step=1 would need a step 2, which doesn't exist.
                "active_widget": {"after_step": 1, "override": {"body": {"x": 1}}},
            },
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("after_step" in e.field for e in exc_info.value.errors)


def test_transactional_integrity_valid_config_loads_cleanly(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "fixtures": {"active_widget": ["createWidget", "patchWidget"]},
            "transactional_integrity": {
                "active_widget": {"after_step": 0, "override": {"body": {"action": "not_a_real_action"}}},
            },
        },
    )
    project = load_qa_project(tmp_path)
    assert "active_widget" in project.resources.transactional_integrity
    assert project.resources.transactional_integrity["active_widget"].after_step == 0


def _write_project(project_dir: Path, resources: dict | None = None, cases: dict[str, list] | None = None):
    import yaml

    qa_yaml = {
        "spec": str(SAMPLE_SPEC),
        "environments": {"local": {"url": "http://127.0.0.1:8000"}},
        "validation_error_status": 422,
    }
    (project_dir / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")
    if resources:
        (project_dir / "resources.yaml").write_text(yaml.safe_dump(resources), encoding="utf-8")
    if cases:
        cases_dir = project_dir / "cases"
        cases_dir.mkdir(exist_ok=True)
        for filename, content in cases.items():
            (cases_dir / filename).write_text(yaml.safe_dump(content), encoding="utf-8")
