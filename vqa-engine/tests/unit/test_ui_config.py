"""qa.yaml's `ui:` section, the UI-only project shape (no spec, no API url),
declared UI case validation, and the loader's cross-checks."""

import pytest
import yaml

from vqa.config import ConfigValidationError, QAConfig, UICaseDef, UIConfig, load_qa_project
from vqa.execution.transport import Transport

SAMPLE_SPEC = None  # these projects deliberately have no spec


def _write(tmp_path, qa=None, cases=None):
    base = {"environments": {"local": {"ui_url": "http://127.0.0.1:1"}}, "ui": {"pages": ["/"]}}
    base.update(qa or {})
    (tmp_path / "qa.yaml").write_text(yaml.safe_dump(base), encoding="utf-8")
    if cases is not None:
        (tmp_path / "ui_cases").mkdir(exist_ok=True)
        (tmp_path / "ui_cases" / "c.yaml").write_text(yaml.safe_dump(cases), encoding="utf-8")


# -- UIConfig ---------------------------------------------------------------


def test_ui_config_defaults():
    ui = UIConfig()
    assert ui.pages == ["/"] and ui.a11y is True and ui.a11y_min_impact == "serious"
    assert ui.navigation_timeout_ms == 15000 and ui.navigation_retries == 1
    assert ui.screenshots is True
    assert ui.navigation_timeout_ms > ui.timeout_ms  # opening a page gets longer than a click


@pytest.mark.parametrize(
    "bad",
    [
        {"pages": []},
        {"pages": ["chat"]},
        {"ignore_console": ["("]},
        {"ignore_requests": ["[unclosed"]},
        {"timeout_ms": 0},
        {"navigation_timeout_ms": 0},
        {"navigation_retries": -1},
        {"navigation_retries": 6},
        {"a11y_min_impact": "catastrophic"},
        {"nonsense": True},
    ],
)
def test_ui_config_rejects_bad_values(bad):
    with pytest.raises(Exception):
        UIConfig(**bad)


# -- QAConfig: spec/url/status are optional for a UI-only project ---------------


def test_ui_only_config_needs_no_spec_url_or_validation_status():
    cfg = QAConfig.model_validate({"environments": {"local": {"ui_url": "http://x"}}, "ui": {"pages": ["/"]}})
    assert cfg.spec is None and cfg.validation_error_status is None
    assert cfg.environments["local"].url is None


def test_a_spec_still_requires_validation_error_status():
    with pytest.raises(Exception, match="validation_error_status is required"):
        QAConfig.model_validate({"spec": "x.json", "environments": {"local": {"url": "http://x"}}})


def test_transport_accepts_no_api_url():
    assert Transport(None).base_url == ""
    # Exactly one trailing slash, always -- required so a base_url with its
    # own sub-path (an API Gateway stage, say) survives being joined with a
    # request path instead of being silently replaced by it. See
    # test_execution_transport.py for the end-to-end regression.
    assert Transport("http://x/").base_url == "http://x/"
    assert Transport("http://x").base_url == "http://x/"
    assert Transport("http://x/prod").base_url == "http://x/prod/"


# -- UICaseDef ----------------------------------------------------------------


def _case(**overrides):
    base = {"name": "n", "steps": [{"click": "#a"}]}
    base.update(overrides)
    return UICaseDef.model_validate(base)


def test_case_steps_are_normalized_at_load_time():
    case = _case(steps=[{"click": "#a"}, {"fill": {"selector": "#b", "value": "v"}}])
    assert case.steps[0] == {"action": "click", "selector": "#a"}


def test_case_defaults_and_required_passes():
    assert _case().page == "/" and _case().repeat == 1 and _case().required_passes == 1
    assert _case(repeat=5).required_passes == 5  # default: all runs must pass
    assert _case(repeat=5, min_pass=3).required_passes == 3


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"steps": []}, "at least one step"),
        ({"steps": [{"teleport": "#x"}]}, r"steps\[0\]: unknown step action"),
        ({"page": "chat"}, "starting with '/'"),
        ({"repeat": 0}, "at least 1"),
        ({"repeat": 3, "min_pass": 4}, "min_pass must be between"),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_case_rejects_bad_input(overrides, message):
    with pytest.raises(Exception, match=message):
        _case(**overrides)


# -- loader ---------------------------------------------------------------------


def test_a_ui_only_project_loads_with_an_empty_contract(tmp_path):
    _write(tmp_path, cases=[{"name": "c", "steps": [{"click": "#a"}]}])
    project = load_qa_project(tmp_path)
    assert project.contract.operations == ()
    assert len(project.ui_cases.by_file["c.yaml"]) == 1


def test_ui_checks_require_a_ui_url_on_every_environment(tmp_path):
    _write(
        tmp_path,
        qa={"environments": {"local": {"ui_url": "http://x"}, "staging": {"url": "http://api"}}},
    )
    with pytest.raises(ConfigValidationError) as exc:
        load_qa_project(tmp_path)
    fields = [e.field for e in exc.value.errors]
    assert "environments.staging.ui_url" in fields
    assert "environments.local.ui_url" not in fields


def test_a_project_with_no_ui_needs_no_ui_url(tmp_path):
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump({"environments": {"local": {"url": "http://api"}}}), encoding="utf-8"
    )
    assert load_qa_project(tmp_path).ui_cases.by_file == {}


def test_a_bad_step_is_a_clean_config_error_naming_file_and_step(tmp_path):
    _write(tmp_path, cases=[{"name": "c", "steps": [{"click": "#a"}, {"fill": {"selector": "#b"}}]}])
    with pytest.raises(ConfigValidationError) as exc:
        load_qa_project(tmp_path)
    error = exc.value.errors[0]
    assert error.file == "ui_cases/c.yaml"
    assert "steps[1]" in error.message or "steps" in error.field


def test_secret_tokens_in_ui_steps_stay_literal_and_need_no_secret_at_load(tmp_path, monkeypatch):
    monkeypatch.delenv("UI_PW", raising=False)
    _write(
        tmp_path,
        cases=[{"name": "c", "steps": [{"fill": {"selector": "#p", "value": "${secret:UI_PW}"}}]}],
    )
    project = load_qa_project(tmp_path)  # would raise if the secret were resolved at load time
    assert project.ui_cases.by_file["c.yaml"][0].steps[0]["value"] == "${secret:UI_PW}"


# -- UIAccessibilityAccept ----------------------------------------------------


def test_a11y_accepted_defaults_to_empty():
    assert UIConfig().a11y_accepted == []


def test_a11y_accepted_parses_a_full_entry():
    ui = UIConfig(a11y_accepted=[{
        "rule": "color-contrast",
        "page": "/",
        "target": "footer",
        "reason": "pre-existing marketing footer issue, JIRA-456",
        "expires": "2099-12-31",
    }])
    entry = ui.a11y_accepted[0]
    assert entry.rule == "color-contrast" and entry.page == "/" and entry.target == "footer"
    assert entry.expires.isoformat() == "2099-12-31"


def test_a11y_accepted_rule_is_required():
    with pytest.raises(Exception):
        UIConfig(a11y_accepted=[{"page": "/"}])


def test_a11y_accepted_page_must_be_a_path():
    with pytest.raises(Exception):
        UIConfig(a11y_accepted=[{"rule": "color-contrast", "page": "no-leading-slash"}])


def test_a11y_accepted_rejects_unknown_keys():
    with pytest.raises(Exception):
        UIConfig(a11y_accepted=[{"rule": "color-contrast", "nonsense": True}])


# -- LoginDef / ui.login --------------------------------------------------------


def test_login_defaults_to_none():
    assert UIConfig().login is None


def test_login_normalizes_its_steps_the_same_way_a_case_does():
    ui = UIConfig(login={"steps": [{"goto": "/login"}, {"fill": {"selector": "#u", "value": "x"}}, {"click": "#go"}]})
    assert ui.login.steps == [
        {"action": "goto", "path": "/login"},
        {"action": "fill", "selector": "#u", "value": "x"},
        {"action": "click", "selector": "#go"},
    ]


def test_login_requires_at_least_one_step():
    with pytest.raises(Exception):
        UIConfig(login={"steps": []})


def test_login_rejects_a_bad_step_naming_its_index():
    with pytest.raises(Exception, match=r"steps\[1\]"):
        UIConfig(login={"steps": [{"goto": "/login"}, {"nonsense_action": "x"}]})


def test_login_accepts_a_secret_token_without_resolving_it():
    ui = UIConfig(login={"steps": [{"fill": {"selector": "#p", "value": "${secret:UI_PASSWORD}"}}]})
    assert ui.login.steps[0]["value"] == "${secret:UI_PASSWORD}"


# -- ui.anonymous_pages -----------------------------------------------------


def test_anonymous_pages_defaults_to_empty():
    assert UIConfig().anonymous_pages == []


def test_anonymous_pages_accepts_an_entry_also_in_pages():
    ui = UIConfig(pages=["/", "/dashboard"], anonymous_pages=["/dashboard"])
    assert ui.anonymous_pages == ["/dashboard"]


def test_anonymous_pages_rejects_an_entry_not_in_pages():
    with pytest.raises(Exception, match="must also be listed in ui.pages"):
        UIConfig(pages=["/"], anonymous_pages=["/dashboard"])


# -- ui.devices --------------------------------------------------------------


def test_devices_defaults_to_empty():
    assert UIConfig().devices == []


def test_devices_accepts_a_list_of_names():
    ui = UIConfig(devices=["Desktop Chrome", "iPhone 13"])
    assert ui.devices == ["Desktop Chrome", "iPhone 13"]


def test_devices_rejects_a_duplicate_name():
    with pytest.raises(Exception, match="more than once"):
        UIConfig(devices=["iPhone 13", "iPhone 13"])


# -- ui.video / ui.trace ------------------------------------------------------


def test_video_and_trace_default_to_off():
    ui = UIConfig()
    assert ui.video is False and ui.trace is False


# -- ui.settle_ms -------------------------------------------------------------


def test_settle_ms_defaults_to_300():
    assert UIConfig().settle_ms == 300


def test_settle_ms_rejects_zero_or_negative():
    with pytest.raises(Exception, match="must be positive"):
        UIConfig(settle_ms=0)
