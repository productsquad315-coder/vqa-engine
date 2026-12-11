from __future__ import annotations

import json
import sys

import yaml

from vqa.orchestrate import qa_run_full


def test_external_junit_is_merged_into_run_report_and_exit_code(widget_project, live_server):
    writer = widget_project / "external_writer.py"
    writer.write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text(\n"
        "    '<testsuite name=\"security\"><testcase classname=\"headers\" name=\"missing CSP\">'\n"
        "    '<failure message=\"Content-Security-Policy was absent\" /></testcase></testsuite>',\n"
        "    encoding='utf-8',\n"
        ")\n",
        encoding="utf-8",
    )
    qa_path = widget_project / "qa.yaml"
    config = yaml.safe_load(qa_path.read_text(encoding="utf-8"))
    config["integrations"] = [
        {
            "name": "local-security-tool",
            "command": [sys.executable, str(writer), "{output}"],
        }
    ]
    qa_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))["results"]
    external = [item for item in payload if item["rule"] == "EXT"]
    assert len(external) == 1
    assert external[0]["status"] == "Fail"
    assert external[0]["metadata"]["tool"] == "local-security-tool"
    assert result.counts["Fail"] >= 1
    assert result.pytest_exit_code == 1
    assert result.report_path.is_file()


def test_external_sarif_preserves_finding_evidence_in_full_run(widget_project, live_server):
    writer = widget_project / "sarif_writer.py"
    payload = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "Local SAST",
                        "rules": [
                            {
                                "id": "hardcoded-secret",
                                "name": "Hardcoded secret",
                                "helpUri": "https://example.test/hardcoded-secret",
                            }
                        ],
                    }
                },
                "results": [
                    {
                        "ruleId": "hardcoded-secret",
                        "level": "error",
                        "message": {"text": "A credential is embedded in source"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/settings.py"},
                                    "region": {"startLine": 7},
                                }
                            }
                        ],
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
    qa_path = widget_project / "qa.yaml"
    config = yaml.safe_load(qa_path.read_text(encoding="utf-8"))
    config["integrations"] = [
        {
            "name": "local-sast",
            "format": "sarif",
            "command": [sys.executable, str(writer), "{output}"],
        }
    ]
    qa_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))["results"]
    finding = next(item for item in payload if item.get("metadata", {}).get("external_format") == "sarif")
    assert finding["status"] == "Fail"
    assert finding["metadata"]["rule_id"] == "hardcoded-secret"
    assert finding["metadata"]["severity"] == "error"
    assert finding["metadata"]["location"]["uri"] == "src/settings.py"
    assert finding["metadata"]["location"]["start_line"] == 7
    assert result.pytest_exit_code == 1
    assert (result.run_dir / "integrations" / "local_sast.sarif").is_file()


def test_external_k6_thresholds_are_merged_with_performance_evidence(widget_project, live_server):
    writer = widget_project / "k6_writer.py"
    writer.write_text(
        "import json, os, pathlib\n"
        "payload = {'state': {'testRunDurationMs': 1000}, 'metrics': "
        "{'http_req_duration': {'type': 'trend', 'contains': 'time', "
        "'values': {'avg': 125, 'p(95)': 340}, "
        "'thresholds': {'p(95)<300': {'ok': False}}}}}\n"
        "pathlib.Path(os.environ['VQA_K6_SUMMARY']).write_text(json.dumps(payload), encoding='utf-8')\n",
        encoding="utf-8",
    )
    qa_path = widget_project / "qa.yaml"
    config = yaml.safe_load(qa_path.read_text(encoding="utf-8"))
    config["integrations"] = [
        {
            "name": "local-load",
            "format": "k6",
            "command": [sys.executable, str(writer)],
            "env": {"VQA_K6_SUMMARY": "{output}"},
        }
    ]
    qa_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))["results"]
    threshold = next(item for item in payload if item.get("metadata", {}).get("external_format") == "k6")
    assert threshold["status"] == "Fail"
    assert threshold["metadata"]["metric"] == "http_req_duration"
    assert threshold["metadata"]["threshold"] == "p(95)<300"
    assert threshold["metadata"]["values"]["p(95)"] == 340
    assert threshold["elapsed_ms"] == 1000
    assert result.pytest_exit_code == 1
    assert (result.run_dir / "integrations" / "local_load.json").is_file()


def test_external_playwright_json_preserves_project_retries_and_trace(widget_project, live_server):
    writer = widget_project / "playwright_writer.py"
    writer.write_text(
        "import json, os, pathlib\n"
        "trace = pathlib.Path('test-results/checkout/trace.zip')\n"
        "trace.parent.mkdir(parents=True, exist_ok=True)\n"
        "trace.write_bytes(b'playwright trace')\n"
        "payload = {'config': {'projects': [{'name': 'Desktop Chrome', "
        "'metadata': {'browserName': 'chromium'}}]}, 'suites': [{'title': 'checkout.spec.ts', "
        "'specs': [{'title': 'submits order', 'file': 'tests/checkout.spec.ts', 'line': 9, "
        "'tests': [{'projectName': 'Desktop Chrome', 'expectedStatus': 'passed', 'results': ["
        "{'status': 'failed', 'duration': 20, 'retry': 0}, "
        "{'status': 'passed', 'duration': 10, 'retry': 1, 'attachments': ["
        "{'name': 'trace', 'contentType': 'application/zip', 'path': str(trace)}]}]}]}]}]}\n"
        "pathlib.Path(os.environ['PLAYWRIGHT_JSON_OUTPUT_FILE']).write_text(json.dumps(payload), encoding='utf-8')\n",
        encoding="utf-8",
    )
    qa_path = widget_project / "qa.yaml"
    config = yaml.safe_load(qa_path.read_text(encoding="utf-8"))
    config["integrations"] = [
        {
            "name": "existing-playwright",
            "format": "playwright",
            "command": [sys.executable, str(writer)],
            "env": {"PLAYWRIGHT_JSON_OUTPUT_FILE": "{output}"},
        }
    ]
    qa_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))["results"]
    browser_test = next(
        item for item in payload if item.get("metadata", {}).get("external_format") == "playwright"
    )
    assert browser_test["status"] == "Pass"
    assert browser_test["metadata"]["project"] == "Desktop Chrome"
    assert browser_test["metadata"]["attempt_count"] == 2
    assert browser_test["metadata"]["flaky"] is True
    assert browser_test["metadata"]["project_metadata"]["browserName"] == "chromium"
    trace_path = result.run_dir / browser_test["metadata"]["trace"]
    assert trace_path.read_bytes() == b"playwright trace"
    assert (result.run_dir / "integrations" / "existing_playwright.json").is_file()
