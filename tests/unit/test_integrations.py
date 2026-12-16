from __future__ import annotations

import json
import sys
from pathlib import Path

from vqa.config.models import EnvironmentConfig, ExternalIntegrationDef, QAConfig
from vqa.integrations import (
    parse_junit,
    parse_k6_summary,
    parse_playwright_json,
    parse_sarif,
    parse_zap_json,
    run_integration,
)


def test_parse_junit_normalizes_pass_fail_skip_and_duplicate_ids(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(
        """<testsuite name="api">
        <testcase classname="users" name="create" time="0.01" />
        <testcase classname="users" name="create"><failure message="bad status" /></testcase>
        <testcase classname="users" name="delete"><skipped message="not supported" /></testcase>
        </testsuite>""",
        encoding="utf-8",
    )

    results = parse_junit(report, "Schemathesis")

    assert [item.status for item in results] == ["Pass", "Fail", "Not Executed"]
    assert results[0].elapsed_ms == 10
    assert results[1].test_id.endswith(".2")
    assert results[1].error == "bad status"
    assert results[0].metadata["source"] == "External tool: Schemathesis"


def test_parse_junit_preserves_the_declared_api_protocol(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text('<testsuite name="contracts"><testcase name="ok" /></testsuite>', encoding="utf-8")

    [result] = parse_junit(report, "pact", api_protocol="pact")

    assert result.metadata["api_protocol"] == "pact"


def test_run_integration_expands_placeholders_and_reads_real_subprocess_junit(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "openapi.json").write_text("{}", encoding="utf-8")
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text('<testsuite name=\"tool\"><testcase name=\"ok\" /></testsuite>', encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="local-tool",
        command=[sys.executable, str(writer), "{output}", "{base_url}"],
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(
                spec="openapi.json",
                validation_error_status=422,
                environments={"local": EnvironmentConfig(url="http://127.0.0.1:9999")},
            ),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is False
    assert len(run.results) == 1
    assert run.results[0].status == "Pass"


def test_missing_optional_tool_is_blocked_but_does_not_fail_run(tmp_path):
    definition = ExternalIntegrationDef(
        name="optional",
        command=["definitely-not-an-installed-vqa-tool", "--junit", "{output}"],
        required=False,
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": tmp_path,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is False
    assert run.results[0].status == "Blocked"


def test_integration_config_rejects_shell_string_and_missing_output_placeholder():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ExternalIntegrationDef(name="bad", command=["tool", "--junit", "report.xml"])


def test_external_results_are_json_serializable(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text('<testsuite><testcase name="ok" /></testsuite>', encoding="utf-8")
    payload = [item.to_json_dict() for item in parse_junit(report, "tool")]
    assert json.loads(json.dumps(payload))[0]["rule"] == "EXT"


def test_known_credentials_are_scrubbed_from_external_junit(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text('<testsuite><testcase name=\"x\"><failure message=\"token super-secret-token\" /></testcase></testsuite>', encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="scrubber",
        command=[sys.executable, str(writer), "{output}"],
        env={"TOOL_TOKEN": "super-secret-token"},
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert "super-secret-token" not in run.results[0].error
    xml = next((tmp_path / "run" / "integrations").glob("*.xml")).read_text(encoding="utf-8")
    assert "super-secret-token" not in xml
    assert "***REDACTED***" in xml


def test_parse_zap_json_preserves_web_security_evidence_and_risk_threshold(tmp_path):
    report = tmp_path / "zap.json"
    report.write_text(json.dumps({"site": [{"@name": "https://app.example.test", "alerts": [{
        "pluginid": "40012", "alertRef": "40012", "alert": "Cross Site Scripting (Reflected)",
        "riskcode": "3", "confidence": "Medium", "cweid": "79", "wascid": "8",
        "desc": "Input is reflected", "solution": "Encode output", "reference": "https://cwe.mitre.org/data/definitions/79.html",
        "instances": [{"uri": "https://app.example.test/search?q=x", "method": "GET", "param": "q", "attack": "<script>", "evidence": "<script>", "otherinfo": "reflected"}],
    }, {
        "pluginid": "10021", "alert": "X-Content-Type-Options Header Missing", "riskcode": "1", "instances": [{"uri": "https://app.example.test/"}],
    }]}]}), encoding="utf-8")

    results = parse_zap_json(report, "zap", fail_on="medium")

    assert [item.status for item in results] == ["Fail", "Pass"]
    finding = results[0]
    assert finding.metadata["rule_id"] == "40012" and finding.metadata["severity"] == "high"
    assert finding.metadata["location"] == {"uri": "https://app.example.test/search?q=x", "method": "GET", "param": "q"}
    assert finding.metadata["evidence"]["attack"] == "<script>"
    assert finding.metadata["cwe_id"] == "79" and finding.metadata["solution"] == "Encode output"


def test_parse_zap_json_emits_a_visible_clean_result(tmp_path):
    report = tmp_path / "clean.zap.json"
    report.write_text(json.dumps({"site": [{"@name": "https://app.example.test", "alerts": []}]}), encoding="utf-8")
    result = parse_zap_json(report, "zap")[0]
    assert result.status == "Pass" and result.metadata["case_name"] == "No ZAP alerts"


def test_run_integration_dispatches_zap_json_and_scrubs_secrets(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "zap_writer.py"
    writer.write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'site': [{'@name': 'https://app.test', 'alerts': [{'pluginid': '1', 'alert': 'Leak super-secret-token', 'riskcode': '3', 'instances': [{'uri': 'https://app.test'}]}]}]}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="zap", format="zap_json", command=[sys.executable, str(writer), "{output}"],
        env={"TOKEN": "super-secret-token"},
    )
    project = type("Project", (), {"project_dir": project_dir, "qa_config": QAConfig(environments={"local": EnvironmentConfig()})})()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is True and run.results[0].status == "Fail"
    assert "super-secret-token" not in run.results[0].error
    retained = next((tmp_path / "run" / "integrations").glob("*.zap.json")).read_text(encoding="utf-8")
    assert "super-secret-token" not in retained and "***REDACTED***" in retained


def test_parse_sarif_preserves_security_evidence_and_applies_threshold(tmp_path):
    report = tmp_path / "security.sarif"
    report.write_text(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [
                    {
                        "tool": {
                            "driver": {
                                "name": "Semgrep",
                                "rules": [
                                    {
                                        "id": "python.lang.security.audit.eval",
                                        "name": "Dangerous eval",
                                        "helpUri": "https://example.test/rules/eval",
                                        "properties": {"tags": ["security", "CWE-95"]},
                                    }
                                ],
                            }
                        },
                        "results": [
                            {
                                "ruleId": "python.lang.security.audit.eval",
                                "level": "warning",
                                "message": {"text": "User input reaches eval"},
                                "partialFingerprints": {"primaryLocationLineHash": "abc123"},
                                "baselineState": "new",
                                "locations": [
                                    {
                                        "physicalLocation": {
                                            "artifactLocation": {"uri": "src/app.py"},
                                            "region": {"startLine": 42, "startColumn": 9},
                                        }
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    passing = parse_sarif(report, "semgrep", fail_on="error")[0]
    failing = parse_sarif(report, "semgrep", fail_on="warning")[0]

    assert passing.status == "Pass"
    assert failing.status == "Fail"
    assert failing.error == "User input reaches eval"
    assert failing.metadata["rule_id"] == "python.lang.security.audit.eval"
    assert failing.metadata["severity"] == "warning"
    assert failing.metadata["location"] == {
        "uri": "src/app.py",
        "start_line": 42,
        "start_column": 9,
    }
    assert failing.metadata["fingerprint"] == "abc123"
    assert failing.metadata["baseline_state"] == "new"
    assert failing.metadata["help_uri"] == "https://example.test/rules/eval"
    assert "CWE-95" in failing.metadata["tags"]


def test_parse_sarif_marks_suppressed_findings_not_executed(tmp_path):
    report = tmp_path / "suppressed.sarif"
    report.write_text(
        json.dumps(
            {
                "version": "2.1.0",
                "runs": [
                    {
                        "tool": {"driver": {"name": "scanner"}},
                        "results": [
                            {
                                "ruleId": "accepted-risk",
                                "level": "error",
                                "message": {"text": "accepted finding"},
                                "suppressions": [{"kind": "external", "status": "accepted"}],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = parse_sarif(report, "scanner")[0]

    assert result.status == "Not Executed"
    assert result.metadata["suppressed"] is True


def test_clean_sarif_run_produces_visible_pass_result(tmp_path):
    report = tmp_path / "clean.sarif"
    report.write_text(
        json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "Trivy"}}, "results": []}]}),
        encoding="utf-8",
    )

    result = parse_sarif(report, "trivy")[0]

    assert result.status == "Pass"
    assert result.metadata["case_name"] == "No SARIF findings"


def test_run_integration_dispatches_sarif_and_scrubs_secrets(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "sarif_writer.py"
    payload = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "scanner"}},
                "results": [
                    {
                        "ruleId": "leak",
                        "level": "error",
                        "message": {"text": "found super-secret-token"},
                    }
                ],
            }
        ],
    }
    writer.write_text(
        "import json, pathlib, sys\n"
        f"payload = {payload!r}\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(payload), encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="security",
        format="sarif",
        command=[sys.executable, str(writer), "{output}"],
        env={"TOKEN": "super-secret-token"},
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is True
    assert run.results[0].status == "Fail"
    assert "super-secret-token" not in run.results[0].error
    retained = next((tmp_path / "run" / "integrations").glob("*.sarif")).read_text(encoding="utf-8")
    assert "super-secret-token" not in retained


def test_parse_sarif_rejects_wrong_version_cleanly(tmp_path):
    import pytest

    report = tmp_path / "old.sarif"
    report.write_text(json.dumps({"version": "1.0.0", "runs": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="SARIF 2.1.0"):
        parse_sarif(report, "scanner")


def test_parse_k6_summary_preserves_metrics_and_threshold_outcomes(tmp_path):
    report = tmp_path / "summary.json"
    report.write_text(
        json.dumps(
            {
                "state": {"testRunDurationMs": 1250.5},
                "metrics": {
                    "http_req_duration": {
                        "type": "trend",
                        "contains": "time",
                        "values": {"avg": 120.4, "p(95)": 245.7, "max": 301.2},
                        "thresholds": {
                            "p(95)<300": {"ok": True},
                            "max<300": {"ok": False},
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    results = parse_k6_summary(report, "load-smoke")

    assert [item.status for item in results] == ["Pass", "Fail"]
    assert all(item.elapsed_ms == 1250.5 for item in results)
    failed = results[1]
    assert failed.metadata["external_format"] == "k6"
    assert failed.metadata["metric"] == "http_req_duration"
    assert failed.metadata["metric_type"] == "trend"
    assert failed.metadata["contains"] == "time"
    assert failed.metadata["threshold"] == "max<300"
    assert failed.metadata["values"]["max"] == 301.2
    assert "max<300" in failed.error


def test_parse_k6_summary_without_thresholds_produces_visible_evidence(tmp_path):
    report = tmp_path / "summary.json"
    report.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_reqs": {
                        "type": "counter",
                        "contains": "default",
                        "values": {"count": 12, "rate": 4.0},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    result = parse_k6_summary(report, "load-smoke")[0]

    assert result.status == "Pass"
    assert result.metadata["metric_count"] == 1
    assert result.metadata["metrics"]["http_reqs"]["values"]["count"] == 12
    assert "no thresholds" in result.metadata["case_name"].lower()


def test_parse_k6_summary_rejects_malformed_threshold_outcome(tmp_path):
    import pytest

    report = tmp_path / "summary.json"
    report.write_text(
        json.dumps({"metrics": {"checks": {"values": {}, "thresholds": {"rate>0.9": {}}}}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="boolean ok"):
        parse_k6_summary(report, "load-smoke")


def test_parse_k6_summary_rejects_empty_metrics(tmp_path):
    import pytest

    report = tmp_path / "summary.json"
    report.write_text(json.dumps({"metrics": {}}), encoding="utf-8")

    with pytest.raises(ValueError, match="at least one metric"):
        parse_k6_summary(report, "load-smoke")


def test_run_integration_dispatches_k6_and_expands_output_in_environment(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "k6_writer.py"
    writer.write_text(
        "import json, os, pathlib\n"
        "payload = {'state': {'testRunDurationMs': 25}, 'metrics': {'checks': "
        "{'type': 'rate', 'contains': 'default', 'values': {'rate': 1}, "
        "'thresholds': {'rate>0.99': {'ok': False}}}}}\n"
        "pathlib.Path(os.environ['VQA_K6_SUMMARY']).write_text(json.dumps(payload), encoding='utf-8')\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="local-k6",
        format="k6",
        command=[sys.executable, str(writer)],
        env={"VQA_K6_SUMMARY": "{output}"},
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is True
    assert len(run.results) == 1
    assert run.results[0].status == "Fail"
    assert run.results[0].metadata["threshold"] == "rate>0.99"
    assert (tmp_path / "run" / "integrations" / "local_k6.json").is_file()


def test_parse_playwright_json_preserves_projects_retries_and_artifacts(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    artifact = project_dir / "test-results" / "checkout" / "trace.zip"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"trace evidence")
    report = tmp_path / "playwright.json"
    report.write_text(
        json.dumps(
            {
                "config": {
                    "projects": [
                        {"name": "Desktop Chrome", "metadata": {"browserName": "chromium"}}
                    ]
                },
                "suites": [
                    {
                        "title": "checkout.spec.ts",
                        "specs": [
                            {
                                "title": "submits an order",
                                "file": "tests/checkout.spec.ts",
                                "line": 12,
                                "tags": ["@smoke"],
                                "tests": [
                                    {
                                        "projectName": "Desktop Chrome",
                                        "expectedStatus": "passed",
                                        "annotations": [{"type": "issue", "description": "QA-12"}],
                                        "results": [
                                            {"status": "failed", "duration": 40, "retry": 0},
                                            {
                                                "status": "passed",
                                                "duration": 25,
                                                "retry": 1,
                                                "attachments": [
                                                    {
                                                        "name": "trace",
                                                        "contentType": "application/zip",
                                                        "path": "test-results/checkout/trace.zip",
                                                    }
                                                ],
                                            },
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"

    result = parse_playwright_json(
        report,
        "existing-e2e",
        project_dir=project_dir,
        artifact_dir=run_dir / "integrations" / "existing_e2e_artifacts",
        run_dir=run_dir,
    )[0]

    assert result.status == "Pass"
    assert result.elapsed_ms == 25
    assert result.metadata["project"] == "Desktop Chrome"
    assert result.metadata["project_metadata"]["browserName"] == "chromium"
    assert result.metadata["attempt_count"] == 2
    assert result.metadata["attempts"][0]["status"] == "failed"
    assert result.metadata["flaky"] is True
    assert result.metadata["retry"] == 1
    assert result.metadata["location"]["line"] == 12
    assert result.metadata["tags"] == ["@smoke"]
    assert result.metadata["trace"].endswith("trace.zip")
    assert (run_dir / result.metadata["trace"]).read_bytes() == b"trace evidence"


def test_parse_playwright_json_handles_expected_failures_skips_and_timeouts(tmp_path):
    report = tmp_path / "playwright.json"
    report.write_text(
        json.dumps(
            {
                "suites": [
                    {
                        "specs": [
                            {
                                "title": "expected failure",
                                "tests": [
                                    {
                                        "projectName": "chromium",
                                        "expectedStatus": "failed",
                                        "results": [{"status": "failed", "duration": 1}],
                                    }
                                ],
                            },
                            {
                                "title": "skipped",
                                "tests": [
                                    {
                                        "projectName": "chromium",
                                        "expectedStatus": "skipped",
                                        "results": [{"status": "skipped", "duration": 0}],
                                    }
                                ],
                            },
                            {
                                "title": "timeout",
                                "tests": [
                                    {
                                        "projectName": "webkit",
                                        "expectedStatus": "passed",
                                        "results": [
                                            {
                                                "status": "timedOut",
                                                "duration": 30000,
                                                "errors": [{"message": "Test timeout exceeded"}],
                                            }
                                        ],
                                    }
                                ],
                            },
                        ]
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    results = parse_playwright_json(report, "e2e")

    assert [result.status for result in results] == ["Pass", "Not Executed", "Fail"]
    assert results[2].error == "Test timeout exceeded"


def test_playwright_attachment_outside_project_is_not_copied(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("must not be copied", encoding="utf-8")
    report = tmp_path / "playwright.json"
    report.write_text(
        json.dumps(
            {
                "suites": [
                    {
                        "specs": [
                            {
                                "title": "unsafe attachment",
                                "tests": [
                                    {
                                        "projectName": "chromium",
                                        "results": [
                                            {
                                                "status": "passed",
                                                "attachments": [
                                                    {
                                                        "name": "trace",
                                                        "contentType": "application/zip",
                                                        "path": str(outside),
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    artifact_dir = tmp_path / "run" / "artifacts"

    result = parse_playwright_json(
        report,
        "e2e",
        project_dir=project_dir,
        artifact_dir=artifact_dir,
        run_dir=tmp_path / "run",
    )[0]

    assert result.metadata["attachments"][0]["retained"] is False
    assert "trace" not in result.metadata
    assert not artifact_dir.exists()


def test_playwright_junit_profile_marks_language_and_browser_module(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite name="pytest"><testcase classname="test_login" name="works" /></testsuite>',
        encoding="utf-8",
    )

    result = parse_junit(report, "python-e2e", playwright_language="python")[0]

    assert result.metadata["external_format"] == "playwright-junit"
    assert result.metadata["framework"] == "playwright"
    assert result.metadata["language"] == "python"
    assert result.metadata["module"] == "Browser / python-e2e"


def test_playwright_java_profile_ingests_junit_report_directory(tmp_path):
    reports = tmp_path / "surefire-reports"
    reports.mkdir()
    (reports / "TEST-login.xml").write_text(
        '<testsuite name="LoginTest"><testcase classname="LoginTest" name="works" /></testsuite>',
        encoding="utf-8",
    )
    (reports / "TEST-checkout.xml").write_text(
        '<testsuite name="CheckoutTest"><testcase classname="CheckoutTest" name="works" /></testsuite>',
        encoding="utf-8",
    )

    results = parse_junit(reports, "java-e2e", playwright_language="java")

    assert len(results) == 2
    assert {item.metadata["language"] for item in results} == {"java"}
    assert {item.metadata["suite"] for item in results} == {"LoginTest", "CheckoutTest"}


def test_selenium_cypress_and_puppeteer_junit_profiles_are_distinct(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite name="browser"><testcase classname="login" name="works" /></testsuite>',
        encoding="utf-8",
    )

    for framework, language in (
        ("selenium", "python"),
        ("cypress", "javascript-typescript"),
        ("puppeteer", "javascript-typescript"),
    ):
        result = parse_junit(
            report,
            f"{framework}-e2e",
            browser_framework=framework,
            framework_language=language,
        )[0]
        assert result.metadata["external_format"] == f"{framework}-junit"
        assert result.metadata["framework"] == framework
        assert result.metadata["language"] == language
        assert result.metadata["module"] == f"Browser / {framework}-e2e"


def test_browser_framework_configuration_rejects_incompatible_native_format():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="requires browser_framework: playwright"):
        ExternalIntegrationDef(
            name="bad-cypress",
            format="playwright",
            browser_framework="cypress",
            command=["cypress", "run", "{output}"],
        )


def test_run_integration_dispatches_playwright_json(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "playwright_writer.py"
    writer.write_text(
        "import json, os, pathlib\n"
        "payload = {'suites': [{'specs': [{'title': 'loads home', 'tests': "
        "[{'projectName': 'firefox', 'expectedStatus': 'passed', "
        "'results': [{'status': 'passed', 'duration': 15}]}]}]}]}\n"
        "pathlib.Path(os.environ['PLAYWRIGHT_JSON_OUTPUT_FILE']).write_text(json.dumps(payload), encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="existing-playwright",
        format="playwright",
        command=[sys.executable, str(writer)],
        env={"PLAYWRIGHT_JSON_OUTPUT_FILE": "{output}"},
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is False
    assert run.results[0].status == "Pass"
    assert run.results[0].metadata["project"] == "firefox"
    assert (tmp_path / "run" / "integrations" / "existing_playwright.json").is_file()


def test_run_integration_accepts_playwright_java_junit_directory(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "junit_directory_writer.py"
    writer.write_text(
        "import pathlib, sys\n"
        "out = pathlib.Path(sys.argv[1])\n"
        "out.mkdir(parents=True)\n"
        "(out / 'TEST-browser.xml').write_text("
        "'<testsuite name=\"BrowserTest\"><testcase name=\"loads\" /></testsuite>', encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="java-playwright",
        command=[sys.executable, str(writer), "{output}"],
        output_kind="directory",
        playwright_language="java",
    )
    project = type(
        "Project",
        (),
        {
            "project_dir": project_dir,
            "qa_config": QAConfig(environments={"local": EnvironmentConfig()}),
        },
    )()

    run = run_integration(definition, project, "local", tmp_path / "run")

    assert run.failed is False
    assert run.results[0].metadata["language"] == "java"
    assert (
        tmp_path
        / "run"
        / "integrations"
        / "java_playwright_reports"
        / "TEST-browser.xml"
    ).is_file()


def _local_project(project_dir):
    return type(
        "Project",
        (),
        {"project_dir": project_dir, "qa_config": QAConfig(environments={"local": EnvironmentConfig()})},
    )()


def test_command_arguments_with_literal_braces_are_passed_through_not_crashed_on(tmp_path):
    """A JSON argument or a stray `{0}` is not a Govi Testing Engine placeholder; str.format
    used to raise IndexError/ValueError for those and abort the whole run."""
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import pathlib, sys\n"
        "arg = sys.argv[2]\n"
        "ok = arg == '{\"a\": 1} {0} {}'\n"
        "pathlib.Path(sys.argv[1]).write_text("
        "'<testsuite><testcase name=\"x\">' + ('' if ok else '<failure message=\"arg mangled\" />') + '</testcase></testsuite>', "
        "encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="braces", command=[sys.executable, str(writer), "{output}", '{"a": 1} {0} {}']
    )

    run = run_integration(definition, _local_project(project_dir), "local", tmp_path / "run")

    assert [item.status for item in run.results] == ["Pass"]


def test_sarif_with_a_non_object_message_is_an_engine_error_not_a_crash(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import json, pathlib, sys\n"
        "doc = {'version': '2.1.0', 'runs': [{'results': [{'ruleId': 'r', 'message': 'plain string'}]}]}\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(doc), encoding='utf-8')\n",
        encoding="utf-8",
    )
    definition = ExternalIntegrationDef(
        name="sloppy", format="sarif", command=[sys.executable, str(writer), "{output}"]
    )

    run = run_integration(definition, _local_project(project_dir), "local", tmp_path / "run")

    assert run.failed is True
    assert run.results[0].status == "EngineError"
    assert "invalid SARIF report" in run.results[0].error
