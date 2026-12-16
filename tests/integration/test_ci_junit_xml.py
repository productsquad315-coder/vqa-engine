"""`qa run --junit-xml`: CI integration via pytest's own --junitxml, not a
format Govi Testing Engine invents -- so GitHub Actions/GitLab/Jenkins test-result widgets
work without Govi Testing Engine building anything dashboard-shaped itself. The engine's
own exit code (0 only if every test Passed) is already enough to fail a
build; --junit-xml is for systems that want to *show* individual results.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

from vqa.cli import main
from vqa.config import load_qa_project
from vqa.plan import build_plan


def test_junit_xml_is_written_with_one_testcase_per_planned_test(widget_project, live_server, tmp_path):
    junit_path = tmp_path / "junit.xml"
    main(["run", str(widget_project), "--junit-xml", str(junit_path)])

    assert junit_path.is_file()
    root = ET.parse(junit_path).getroot()
    testcases = root.findall(".//testcase")

    plan = build_plan(load_qa_project(widget_project), "local")
    assert len(testcases) == len(plan.tests)
    assert all(tc.get("classname") and tc.get("name") for tc in testcases)


def test_junit_xml_is_not_written_when_the_option_is_omitted(widget_project, live_server, tmp_path):
    main(["run", str(widget_project)])
    assert list(tmp_path.rglob("*.xml")) == []


def test_exit_code_is_nonzero_when_junit_xml_records_a_failure(widget_project, live_server, tmp_path):
    junit_path = tmp_path / "junit.xml"
    exit_code = main(["run", str(widget_project), "--junit-xml", str(junit_path)])

    root = ET.parse(junit_path).getroot()
    any_failed = root.find(".//testcase/failure") is not None or root.find(".//testcase/error") is not None
    assert exit_code == (1 if any_failed else 0)
