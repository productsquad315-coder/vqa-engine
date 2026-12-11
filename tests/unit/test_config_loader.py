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


def test_external_integration_configuration_loads(tmp_path):
    _write_project(tmp_path)
    import yaml

    path = tmp_path / "qa.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["integrations"] = [
        {
            "name": "schemathesis",
            "command": ["schemathesis", "run", "{spec}", "--url", "{base_url}", "--junit-xml", "{output}"],
        }
    ]
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    project = load_qa_project(tmp_path)

    assert project.qa_config.integrations[0].name == "schemathesis"


def test_missing_qa_yaml_is_reported(tmp_path):
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    messages = [str(e) for e in exc_info.value.errors]
    assert any("No qa.yaml in" in m and "`qa init`" in m and "`qa new openapi.json`" in m and "`qa demo`" in m for m in messages)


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


def test_resources_generated_id_field_must_exist_in_the_create_request_body(tmp_path):
    # Part 1 of the client-settable-id fix (plan/fixture_proposals.py):
    # `generated_id.field` names a request-body field createWidget actually
    # accepts. sample_api's WidgetCreate has no "id" property at all, so this
    # is a typo/mismatch the loader must catch, not silently accept.
    _write_project(
        tmp_path,
        resources={
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.widget_id",
                    "generated_id": {"field": "id", "kind": "integer"},
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            }
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any(
        e.field == "resources.widget.generated_id.field" and "'id'" in e.message
        for e in exc_info.value.errors
    )


def test_resources_generated_id_field_that_exists_loads_cleanly(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "resources": {
                "widget": {
                    "created_by": ["createWidget"],
                    "id": "$.app_id",
                    "generated_id": {"field": "app_id", "kind": "uuid"},
                    "cleanup": {"operation": "deleteWidget", "path": {"widget_id": "{id}"}},
                }
            }
        },
    )
    project = load_qa_project(tmp_path)
    assert project.resources.resources["widget"].generated_id.field == "app_id"
    assert project.resources.resources["widget"].generated_id.kind == "uuid"


def test_explicit_fixture_dependency_cycle_is_rejected_before_execution(tmp_path):
    _write_project(tmp_path, resources={
        "fixtures": {
            "first": [{"operation": "createWidget", "body": {"app_id": "<fixture:second>"}}],
            "second": [{"operation": "createWidget", "body": {"app_id": "<fixture:first>"}}],
        },
    })
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("dependency cycle" in error.message for error in exc_info.value.errors)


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
                "active_widget": {
                    "after_step": 0,
                    "override": {"body": {"action": "not_a_real_action"}},
                    "state_check": {
                        "operation": "getWidget",
                        "path": {"widget_id": "<fixture:widget>"},
                        "expect": {"status": 200, "body": {"status": "draft"}},
                    },
                },
            },
        },
    )
    project = load_qa_project(tmp_path)
    assert "active_widget" in project.resources.transactional_integrity
    assert project.resources.transactional_integrity["active_widget"].after_step == 0
    assert project.resources.transactional_integrity["active_widget"].state_check.operation == "getWidget"


def test_transactional_integrity_state_check_unknown_operation_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "fixtures": {"active_widget": ["createWidget", "patchWidget"]},
            "transactional_integrity": {
                "active_widget": {
                    "after_step": 0,
                    "override": {"body": {"action": "not_a_real_action"}},
                    "state_check": {"operation": "notAnOperation", "expect": {"status": 200}},
                },
            },
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("state_check.operation" in e.field for e in exc_info.value.errors)


def test_transactional_integrity_state_check_requires_status_expectation(tmp_path):
    _write_project(
        tmp_path,
        resources={
            "fixtures": {"active_widget": ["createWidget", "patchWidget"]},
            "transactional_integrity": {
                "active_widget": {
                    "after_step": 0,
                    "override": {"body": {"action": "not_a_real_action"}},
                    "state_check": {"operation": "getWidget"},
                },
            },
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("state_check" in e.field for e in exc_info.value.errors)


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


def test_duplicate_case_names_in_one_file_are_a_config_error_not_a_plan_crash(tmp_path):
    case = {"name": "No key", "operation": "getWidget", "remove_headers": ["X"], "expect": {"status": 401}}
    _write_project(tmp_path, cases={"auth.yaml": [case, {**case, "name": "no key!"}]})
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    assert any("duplicate case name" in str(e) for e in exc_info.value.errors)


def test_case_path_override_naming_an_unknown_path_parameter_is_a_config_error(tmp_path):
    _write_project(
        tmp_path,
        cases={
            "typo.yaml": [
                {"name": "typo", "operation": "getWidget", "path": {"widget_idd": "w1"}, "expect": {"status": 404}},
                {
                    "name": "wf typo",
                    "workflow": [{"operation": "getWidget", "path": {"id": "w1"}}],
                },
                {"name": "ok", "operation": "getWidget", "path": {"widget_id": "w1"}, "expect": {"status": 404}},
            ]
        },
    )
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    messages = [str(e) for e in exc_info.value.errors]
    assert sum("has no path parameter" in m for m in messages) == 2


# -- workflow variables ------------------------------------------------------


def _workflow(*steps, cleanup=None):
    case = {"name": "journey", "workflow": list(steps), "source": "test"}
    if cleanup:
        case["cleanup"] = cleanup
    return {"journey.yaml": [case]}


def _errors_for(tmp_path, cases):
    _write_project(tmp_path, cases=cases)
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(tmp_path)
    return [str(error) for error in exc_info.value.errors]


def test_a_workflow_variable_that_no_earlier_step_saves_is_a_config_error(tmp_path):
    errors = _errors_for(tmp_path, _workflow(
        {"operation": "getWidget", "path": {"widget_id": "${widget_id}"}},
        {"operation": "createWidget", "save": {"widget_id": "$.widget_id"}},
    ))

    assert any("${widget_id} is used before any earlier step saves it" in e and "step 2" in e for e in errors)


def test_saving_the_same_name_twice_in_one_workflow_is_a_config_error(tmp_path):
    errors = _errors_for(tmp_path, _workflow(
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
    ))

    assert any("${id} is already saved by step 1" in e for e in errors)


def test_a_cleanup_variable_that_is_never_saved_is_a_config_error(tmp_path):
    errors = _errors_for(tmp_path, _workflow(
        {"operation": "createWidget", "save": {"id": "$.widget_id"}},
        cleanup={"operation": "deleteWidget", "path": {"widget_id": "${widget}"}},
    ))

    assert any("${widget} is never saved" in e for e in errors)


def test_correctly_ordered_variables_run_id_and_secret_tokens_are_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_SECRET", "value-123456")
    _write_project(tmp_path, cases=_workflow(
        {"operation": "createWidget", "body": {"label": "w-${run_id}"}, "save": {"id": "$.widget_id"}},
        {"operation": "patchWidget", "path": {"widget_id": "${id}"}, "body": {"action": "activate"},
         "headers": {"X-Token": "${secret:SOME_SECRET}"}},
        cleanup={"operation": "deleteWidget", "path": {"widget_id": "${id}"}},
    ))

    assert load_qa_project(tmp_path).cases.by_file
