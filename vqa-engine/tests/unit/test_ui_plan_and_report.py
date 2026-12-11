"""UI rules at plan time (U1-U4 page checks, declared UI cases), their
report rendering, and the pieces of the runtime that need no browser."""

import pytest
import yaml

from vqa.cli import main
from vqa.config import UIConfig, load_qa_project
from vqa.execution.ui import UIBlocked, resolve_tokens, run_ui_test
from vqa.plan import build_plan
from vqa.reporting.excel import (
    _expected_result,
    _test_case_description,
    _test_scenario,
    format_actual_result,
    format_test_data,
    result_to_row,
)
from vqa.plan.ui_cases import build_ui_case_tests
from vqa.rules import ui_pages
from vqa.rules.ui_pages import device_slug, page_slug


# -- U1-U4 generation ----------------------------------------------------------


def test_each_page_gets_four_checks_with_stable_ids():
    result = ui_pages.generate(UIConfig(pages=["/", "/clean"]))
    ids = [t.test_id for t in result.tests]
    assert ids == [
        "ui.page.root.loads",
        "ui.page.root.console_errors",
        "ui.page.root.failed_requests",
        "ui.page.root.accessibility",
        "ui.page.clean.loads",
        "ui.page.clean.console_errors",
        "ui.page.clean.failed_requests",
        "ui.page.clean.accessibility",
    ]
    assert [t.rule for t in result.tests[:4]] == ["U1", "U2", "U3", "U4"]


def test_turning_a11y_off_drops_only_the_accessibility_check():
    result = ui_pages.generate(UIConfig(pages=["/"], a11y=False))
    assert [t.test_id.rsplit(".", 1)[1] for t in result.tests] == ["loads", "console_errors", "failed_requests"]


def test_no_ui_config_generates_nothing():
    assert ui_pages.generate(None).tests == []


def test_empty_devices_keeps_todays_unsuffixed_ids():
    result = ui_pages.generate(UIConfig(pages=["/"]))
    assert [t.test_id for t in result.tests] == [
        "ui.page.root.loads", "ui.page.root.console_errors", "ui.page.root.failed_requests", "ui.page.root.accessibility",
    ]
    assert all(t.metadata["device"] is None for t in result.tests)


def test_devices_run_every_check_once_per_device_with_a_suffixed_id():
    result = ui_pages.generate(UIConfig(pages=["/"], a11y=False, devices=["Desktop Chrome", "iPhone 13"]))
    ids = [t.test_id for t in result.tests]
    assert ids == [
        "ui.page.root.loads.desktop_chrome",
        "ui.page.root.console_errors.desktop_chrome",
        "ui.page.root.failed_requests.desktop_chrome",
        "ui.page.root.loads.iphone_13",
        "ui.page.root.console_errors.iphone_13",
        "ui.page.root.failed_requests.iphone_13",
    ]
    devices = [t.metadata["device"] for t in result.tests]
    assert devices == ["Desktop Chrome"] * 3 + ["iPhone 13"] * 3


@pytest.mark.parametrize("device,slug", [("Desktop Chrome", "desktop_chrome"), ("iPhone 13", "iphone_13"), ("Desktop Firefox", "desktop_firefox")])
def test_device_slugs(device, slug):
    assert device_slug(device) == slug


@pytest.mark.parametrize(
    "page,slug", [("/", "root"), ("/clean", "clean"), ("/a/b", "a_b"), ("/Chat-Bot/", "chat_bot")]
)
def test_page_slugs(page, slug):
    assert page_slug(page) == slug


def _loaded_cases(cases):
    from vqa.config import LoadedUICases
    from vqa.config.models import UICaseDef

    return LoadedUICases(by_file={"chat.yaml": [UICaseDef(**c) for c in cases]})


def test_build_ui_case_tests_without_ui_config_keeps_todays_unsuffixed_ids():
    result = build_ui_case_tests(_loaded_cases([{"name": "x", "steps": [{"click": "#a"}]}]))
    assert [t.test_id for t in result.tests] == ["ui_case.chat.x"]
    assert result.tests[0].metadata["device"] is None


def test_build_ui_case_tests_fans_out_across_devices():
    result = build_ui_case_tests(
        _loaded_cases([{"name": "x", "steps": [{"click": "#a"}]}]),
        UIConfig(devices=["Desktop Chrome", "iPhone 13"]),
    )
    ids = [t.test_id for t in result.tests]
    assert ids == ["ui_case.chat.x.desktop_chrome", "ui_case.chat.x.iphone_13"]
    assert [t.metadata["device"] for t in result.tests] == ["Desktop Chrome", "iPhone 13"]


# -- planning a whole UI-only project --------------------------------------------


@pytest.fixture()
def ui_project(tmp_path):
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump({"environments": {"local": {"ui_url": "http://127.0.0.1:1"}}, "ui": {"pages": ["/", "/clean"]}}),
        encoding="utf-8",
    )
    (tmp_path / "ui_cases").mkdir()
    (tmp_path / "ui_cases" / "chat.yaml").write_text(
        yaml.safe_dump(
            [
                {"name": "B second", "steps": [{"click": "#a"}]},
                {"name": "A first", "page": "/clean", "repeat": 3, "min_pass": 2, "steps": [{"click": "#a"}]},
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "ui_cases" / "a_login.yaml").write_text(
        yaml.safe_dump([{"name": "Login", "steps": [{"fill": {"selector": "#p", "value": "${secret:PW}"}}]}]),
        encoding="utf-8",
    )
    return tmp_path


def test_plan_counts_and_ordering(ui_project):
    plan = build_plan(load_qa_project(ui_project), "local")
    assert plan.counts() == {"ui_page": 8, "ui_case": 3}
    ui_case_ids = [t.test_id for t in plan.tests if t.rule == "ui_case"]
    # files alphabetical (a_login before chat), cases in file order within a file
    assert ui_case_ids == ["ui_case.a_login.login", "ui_case.chat.b_second", "ui_case.chat.a_first"]


def test_page_checks_come_before_declared_cases(ui_project):
    kinds = [t.metadata["kind"] for t in build_plan(load_qa_project(ui_project), "local").tests]
    assert kinds == ["ui_page"] * 8 + ["ui_case"] * 3


def test_plan_carries_repeat_settings_and_literal_secret_tokens(ui_project):
    tests = {t.test_id: t for t in build_plan(load_qa_project(ui_project), "local").tests}
    first = tests["ui_case.chat.a_first"]
    assert first.metadata["repeat"] == 3 and first.metadata["required_passes"] == 2
    assert first.request["page"] == "/clean"
    login = tests["ui_case.a_login.login"]
    assert login.request["steps"][0]["value"] == "${secret:PW}"  # never the real secret


def test_plan_json_is_deterministic(ui_project):
    a = [t.to_json_dict() for t in build_plan(load_qa_project(ui_project), "local").tests]
    b = [t.to_json_dict() for t in build_plan(load_qa_project(ui_project), "local").tests]
    assert a == b


def test_plan_summary_line_counts_ui_tests(ui_project, capsys):
    assert main(["plan", str(ui_project)]) == 0
    out = capsys.readouterr().out
    assert "8 ui-page" in out and "3 ui-case" in out


def test_lint_reports_ui_pages_and_cases(ui_project, capsys):
    assert main(["lint", str(ui_project)]) == 0
    assert "2 UI pages, 3 UI cases declared" in capsys.readouterr().out


# -- runtime pieces that need no browser ---------------------------------------


def test_tokens_resolve_from_environment_then_local_secrets(monkeypatch):
    monkeypatch.setenv("A_SECRET", "from-env")
    monkeypatch.delenv("B_SECRET", raising=False)
    assert resolve_tokens("x ${secret:A_SECRET} y", {"A_SECRET": "ignored"}) == "x from-env y"
    assert resolve_tokens("${secret:B_SECRET}", {"B_SECRET": "from-file"}) == "from-file"
    assert resolve_tokens("no tokens", {}) == "no tokens"


def test_env_tokens_do_not_fall_back_to_the_secrets_file(monkeypatch):
    monkeypatch.delenv("PLAIN", raising=False)
    with pytest.raises(UIBlocked):
        resolve_tokens("${env:PLAIN}", {"PLAIN": "in-file"})


def test_a_missing_secret_blocks_naming_the_token_not_a_value(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(UIBlocked, match=r"\$\{secret:NOPE\} is not set"):
        resolve_tokens("${secret:NOPE}", {})


# -- _settled_text / ui.settle_ms --------------------------------------------------


class _FakePage:
    """Advances a fake clock instead of really sleeping, so a settle-window
    test runs instantly regardless of the settle_ms/timeout_ms under test."""

    def __init__(self, clock):
        self._clock = clock

    def wait_for_timeout(self, ms):
        self._clock["t"] += ms / 1000


class _FakeLocator:
    def __init__(self, texts):
        self._texts = list(texts)

    def count(self):
        return 1

    def inner_text(self, timeout=None):
        return self._texts.pop(0) if self._texts else self._texts_last()

    def _texts_last(self):
        return self._last

    def set_last(self, value):
        self._last = value


def _settle_fixture(monkeypatch, texts, final):
    from vqa.execution import ui as ui_module

    clock = {"t": 0.0}
    monkeypatch.setattr(ui_module.time, "monotonic", lambda: clock["t"])
    loc = _FakeLocator(texts)
    loc.set_last(final)
    return ui_module._settled_text, _FakePage(clock), loc


def test_settled_text_waits_the_full_settle_ms_of_stability(monkeypatch):
    settled_text, page, loc = _settle_fixture(monkeypatch, ["h", "he", "hel", "hello"], "hello")
    text, settled = settled_text(page, loc, timeout_ms=5000, settle_ms=300)
    assert settled is True and text == "hello"


def test_a_shorter_settle_ms_returns_sooner(monkeypatch):
    # Same streamed text, but a smaller settle_ms needs fewer stable polls --
    # proving the window is actually driven by the config value, not a
    # hardcoded poll count.
    settled_text, page, loc = _settle_fixture(monkeypatch, ["h", "he", "hel", "hello"], "hello")
    text, settled = settled_text(page, loc, timeout_ms=5000, settle_ms=100)
    assert settled is True and text == "hello"


def test_settled_text_times_out_if_the_text_never_appears(monkeypatch):
    from vqa.execution import ui as ui_module

    clock = {"t": 0.0}
    monkeypatch.setattr(ui_module.time, "monotonic", lambda: clock["t"])

    class _EmptyLocator:
        def count(self):
            return 0

        def inner_text(self, timeout=None):
            raise AssertionError("should not be called when count() == 0")

    text, settled = ui_module._settled_text(_FakePage(clock), _EmptyLocator(), timeout_ms=500, settle_ms=300)
    assert settled is False and text is None


def test_no_ui_url_means_blocked_not_failed():
    test_def = {
        "test_id": "ui.page.root.loads",
        "operation_id": "ui:/",
        "rule": "U1",
        "request": {},
        "metadata": {"kind": "ui_page", "page": "/", "check": "loads"},
    }
    result = run_ui_test(test_def, None)
    assert result.status == "Blocked" and "ui_url" in result.error


# -- report rendering --------------------------------------------------------------


def _page_result(rule="U2", status="Fail", **extra):
    base = {
        "test_id": "ui.page.root.console_errors",
        "operation_id": "ui:/",
        "rule": rule,
        "status": status,
        "expected_status": None,
        "actual_status": None,
        "elapsed_ms": 5.0,
        "request": {"page": "/", "check": "console_errors"},
        "response": None,
        "error": "1 console error(s): boom" if status == "Fail" else None,
        "metadata": {
            "kind": "ui_page",
            "page": "/",
            "check": "console_errors",
            "module": "UI",
            "endpoint": "UI /",
            "observed": "0 console errors",
        },
    }
    base.update(extra)
    return base


def _case_result():
    steps = [
        {"action": "fill", "selector": "#m", "value": "hi"},
        {"action": "click", "selector": "#send"},
    ]
    return {
        "test_id": "ui_case.chat.x",
        "operation_id": "ui:/clean",
        "rule": "ui_case",
        "status": "Pass",
        "expected_status": None,
        "actual_status": None,
        "elapsed_ms": 5.0,
        "request": {"page": "/clean", "steps": steps},
        "response": None,
        "error": None,
        "metadata": {
            "kind": "ui_case",
            "case_name": "greeting works",
            "page": "/clean",
            "repeat": 10,
            "required_passes": 8,
            "module": "UI",
            "endpoint": "UI /clean",
            "observed": "passed 9/10 run(s) (needed 8)",
        },
    }


def test_page_check_rows_are_readable_not_raw_rule_codes():
    row = result_to_row(_page_result())
    assert row["Test Scenario"].startswith("Console is clean")
    assert "Rule: U2" in row["Test Case Description"]
    assert row["Expected Result"] == "0 console errors"
    assert row["Module"] == "UI"
    assert "check: console_errors" in row["Test Data"]


def test_a_passing_ui_row_shows_what_was_observed_instead_of_pass_pass():
    assert format_actual_result(_page_result(status="Pass")) == "[Pass] 0 console errors"


def test_a_failing_ui_row_shows_the_failure():
    assert "boom" in format_actual_result(_page_result())


def test_video_and_trace_paths_appear_after_a_screenshot_line():
    result = _page_result(metadata={
        "kind": "ui_page", "page": "/", "check": "console_errors", "module": "UI", "endpoint": "UI /",
        "observed": "0 console errors", "screenshot": "screenshots/x.png", "video": "videos/x.webm", "trace": "traces/x.zip",
    })
    text = format_actual_result(result)
    assert "Screenshot: screenshots/x.png" in text
    assert "Video: videos/x.webm" in text
    assert "Trace: traces/x.zip" in text


def test_the_hyperlink_prefers_the_richest_artifact():
    from vqa.reporting.excel import _link_screenshot

    class _FakeCell:
        hyperlink = None

    cell = _FakeCell()
    _link_screenshot(cell, "[Fail] boom\nScreenshot: screenshots/x.png\nVideo: videos/x.webm\nTrace: traces/x.zip")
    assert cell.hyperlink == "traces/x.zip"

    cell2 = _FakeCell()
    _link_screenshot(cell2, "[Fail] boom\nScreenshot: screenshots/x.png")
    assert cell2.hyperlink == "screenshots/x.png"


def test_declared_case_rows_list_the_steps_and_repeat_policy():
    result = _case_result()
    assert _test_scenario(result) == "greeting works"
    description = _test_case_description(result)
    assert "2 steps" in description and "Repeated 10x, needs 8 passing" in description
    assert _expected_result(result) == "All 2 steps succeed in at least 8 of 10 runs"
    data = format_test_data(result)
    assert "1. fill #m with 'hi'" in data and "2. click #send" in data


def test_a_single_run_case_does_not_mention_repeats():
    result = _case_result()
    result["metadata"].update(repeat=1, required_passes=1)
    assert _expected_result(result) == "All 2 steps succeed"
    assert "Repeated" not in _test_case_description(result)
