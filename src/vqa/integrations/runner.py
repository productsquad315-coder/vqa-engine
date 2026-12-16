"""Run external QA engines and normalize their reports into Govi Testing Engine TestResults."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from urllib.parse import quote, quote_plus
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..config import ExternalIntegrationDef, QAProject
from ..results import TestResult


@dataclass
class IntegrationRun:
    results: list[TestResult]
    failed: bool


def _slug(value: str) -> str:
    slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in value).strip("_")
    return slug or "unnamed"


def command_available(command: str, project_dir: Path) -> bool:
    candidate = Path(command)
    if candidate.is_absolute():
        return candidate.is_file()
    if candidate.parent != Path("."):
        return (project_dir / candidate).is_file()
    return shutil.which(command) is not None


def _message(node: ET.Element | None, fallback: str) -> str:
    if node is None:
        return fallback
    detail = (node.get("message") or (node.text or "")).strip()
    return detail[:4000] or fallback


def _scrub(text: str, secret_values: set[str]) -> str:
    for value in sorted(secret_values, key=len, reverse=True):
        if len(value) >= 4:
            representations = {
                value,
                html.escape(value, quote=True),
                json.dumps(value, ensure_ascii=True)[1:-1],
                json.dumps(value, ensure_ascii=False)[1:-1],
                quote(value, safe=""),
                quote_plus(value),
            }
            for representation in representations:
                text = text.replace(representation, "***REDACTED***")
    return text


def _scrub_value(value, secret_values: set[str]):
    if isinstance(value, str):
        return _scrub(value, secret_values)
    if isinstance(value, dict):
        return {key: _scrub_value(item, secret_values) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, secret_values) for item in value]
    return value


def _known_secret_values(definition: ExternalIntegrationDef, project: QAProject, environment: str) -> set[str]:
    config = project.qa_config.environments[environment]
    return {
        value
        for value in (
            *definition.env.values(),
            *config.headers.values(),
            *config.secondary_tenant_headers.values(),
            *(getattr(project, "secret_values", None) or {}),
        )
        if value
    }


# What an integration child inherits from Govi Testing Engine's own environment. Everything
# else (API keys, cloud credentials, tokens exported for ${env:...}) stays
# out: a child gets only what its definition's `env:` lists.
_INHERITED_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "USERNAME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ",
    "TERM", "JAVA_HOME", "DOTNET_ROOT", "GOROOT", "CARGO_HOME", "RUSTUP_HOME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
}


def _child_environment(extra: dict[str, str]) -> dict[str, str]:
    inherited = {
        key: value for key, value in os.environ.items()
        if key.upper() in _INHERITED_ENV or key.upper().startswith("LC_")
    }
    inherited.update(extra)
    return inherited


_CMD_UNSAFE = set('&|<>^%!"' + chr(13) + chr(10))


def _argument_problem(template: str, expanded: str, command_is_cmd_shim: bool) -> str | None:
    """Why an expanded argument must not reach a process, or None.

    Placeholders take values from project config, which a reviewer may not
    have read line by line: a value must not smuggle a new option (`-x`), a
    line break or NUL, or -- for a Windows .cmd/.bat, which cmd.exe parses --
    a shell metacharacter."""
    if any(ch in expanded for ch in (chr(0), chr(13), chr(10))):
        return "contains a NUL or line break"
    if expanded != template and expanded.startswith("-") and not template.startswith("-"):
        return "a placeholder expanded into something that looks like a command-line option"
    if command_is_cmd_shim and any(ch in _CMD_UNSAFE for ch in expanded):
        return "contains a character cmd.exe would interpret (a .cmd/.bat launcher cannot take it safely)"
    return None


def _resolve_executable(command: str, project_dir: Path) -> str | None:
    """An absolute path, so the OS never searches the working directory (the
    Windows default) and a file planted in the project cannot shadow a tool."""
    candidate = Path(command)
    if candidate.is_absolute():
        return str(candidate) if candidate.is_file() else None
    if candidate.parent != Path("."):
        found = project_dir / candidate
        return str(found.resolve()) if found.is_file() else None
    found_on_path = shutil.which(command, path=os.environ.get("PATH", ""))
    if found_on_path is None:
        return None
    resolved = Path(found_on_path).resolve()
    try:
        # shutil.which on Windows also finds ./tool.exe in the working directory.
        if resolved.parent == Path.cwd().resolve() and str(Path.cwd().resolve()) not in os.environ.get("PATH", ""):
            return None
    except OSError:
        pass
    return str(resolved)


def _expand_known_placeholders(value: str, placeholders: dict[str, str]) -> str:
    """Expand Govi Testing Engine placeholders without interpreting braces inside secrets."""
    for name, replacement in placeholders.items():
        value = value.replace(f"{{{name}}}", replacement)
    return value


_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _unknown_placeholder(templates: Iterable[str], known: dict[str, str]) -> str | None:
    """First `{identifier}` that is not a Govi Testing Engine placeholder (a typo such as
    `{outptu}`). Anything else in braces -- a JSON argument, `{0}`, `{}` --
    is literal tool syntax and is passed through untouched."""
    for template in templates:
        for name in _PLACEHOLDER.findall(template):
            if name not in known:
                return name
    return None


def _junit_suites(path: Path) -> list[ET.Element]:
    reports = [path] if path.is_file() else sorted(path.rglob("*.xml"))
    if not reports:
        raise ValueError("JUnit report directory contained no XML files")
    suites: list[ET.Element] = []
    for report in reports:
        root = ET.parse(report).getroot()
        if root.tag == "testsuite":
            suites.append(root)
        elif root.tag == "testsuites":
            suites.extend(root.findall("testsuite"))
        else:
            raise ValueError(f"unsupported JUnit root element <{root.tag}> in {report.name}")
    return suites


def parse_junit(
    path: Path,
    integration_name: str,
    playwright_language: str | None = None,
    *,
    browser_framework: str | None = None,
    framework_language: str | None = None,
    api_protocol: str | None = None,
) -> list[TestResult]:
    """Parse both <testsuite> and <testsuites> JUnit dialects."""
    suites: Iterable[ET.Element] = _junit_suites(path)

    results: list[TestResult] = []
    seen: dict[str, int] = {}
    for suite in suites:
        suite_name = suite.get("name") or "suite"
        for case in suite.iter("testcase"):
            case_name = case.get("name") or "test"
            classname = case.get("classname") or ""
            base_id = f"external.{_slug(integration_name)}.{_slug(classname or suite_name)}.{_slug(case_name)}"
            seen[base_id] = seen.get(base_id, 0) + 1
            test_id = base_id if seen[base_id] == 1 else f"{base_id}.{seen[base_id]}"
            failure = case.find("failure")
            error = case.find("error")
            skipped = case.find("skipped")
            if failure is not None:
                status, reason = "Fail", _message(failure, "external check failed")
            elif error is not None:
                status, reason = "EngineError", _message(error, "external check errored")
            elif skipped is not None:
                status, reason = "Not Executed", _message(skipped, "external check skipped")
            else:
                status, reason = "Pass", None
            try:
                elapsed_ms = float(case.get("time", "0")) * 1000
            except ValueError:
                elapsed_ms = None
            metadata = {
                "kind": "external",
                "tool": integration_name,
                "suite": suite_name,
                "classname": classname,
                "case_name": case_name,
                "module": f"External / {integration_name}",
                "source": f"External tool: {integration_name}",
            }
            if api_protocol:
                metadata["api_protocol"] = api_protocol
            framework = browser_framework or ("playwright" if playwright_language else None)
            language = framework_language or playwright_language
            if framework:
                metadata.update(
                    {
                        "external_format": f"{framework}-junit",
                        "framework": framework,
                        "language": language,
                        "module": f"Browser / {integration_name}",
                        "source": f"{framework.title()} {language or 'suite'}: {integration_name}",
                    }
                )
            results.append(
                TestResult(
                    test_id=test_id,
                    operation_id=f"external:{integration_name}",
                    rule="EXT",
                    status=status,
                    expected_status=None,
                    actual_status=None,
                    elapsed_ms=elapsed_ms,
                    request={},
                    response=None,
                    error=reason,
                    metadata=metadata,
                )
            )
    return results


_PLAYWRIGHT_FINAL_STATUS = {
    "passed": "Pass",
    "failed": "Fail",
    "timedOut": "Fail",
    "skipped": "Not Executed",
    "interrupted": "EngineError",
}


def _playwright_error(result: dict) -> str | None:
    errors = result.get("errors") or []
    if not errors and result.get("error"):
        errors = [result["error"]]
    messages: list[str] = []
    for error in errors:
        if isinstance(error, dict):
            message = error.get("message") or error.get("stack") or error.get("value")
        else:
            message = error
        if message:
            messages.append(str(message))
    return "\n\n".join(messages)[:8000] or None


def _retain_playwright_attachments(
    attachments: list,
    project_dir: Path | None,
    artifact_dir: Path | None,
    run_dir: Path | None,
) -> tuple[list[dict], dict[str, str]]:
    retained: list[dict] = []
    primary: dict[str, str] = {}
    for index, attachment in enumerate(attachments):
        if not isinstance(attachment, dict):
            continue
        evidence = {
            key: attachment[key]
            for key in ("name", "contentType")
            if attachment.get(key) is not None
        }
        raw_path = attachment.get("path")
        if raw_path:
            source = Path(str(raw_path))
            if not source.is_absolute() and project_dir is not None:
                source = project_dir / source
            source_is_safe = False
            if project_dir is not None:
                try:
                    source_is_safe = source.resolve().is_relative_to(project_dir.resolve())
                except OSError:
                    source_is_safe = False
            if source_is_safe and source.is_file() and artifact_dir is not None:
                artifact_dir.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:10]
                destination = artifact_dir / f"{index + 1:02d}_{digest}_{source.name}"
                shutil.copy2(source, destination)
                display_path = (
                    destination.relative_to(run_dir).as_posix()
                    if run_dir is not None
                    else str(destination)
                )
                evidence["path"] = display_path
                content_type = str(attachment.get("contentType") or "").lower()
                name = str(attachment.get("name") or "").lower()
                suffix = source.suffix.lower()
                if "trace" in name or suffix == ".zip":
                    primary["trace"] = display_path
                elif content_type.startswith("video/") or suffix in {".webm", ".mp4"}:
                    primary["video"] = display_path
                elif content_type.startswith("image/") or suffix in {".png", ".jpg", ".jpeg"}:
                    primary["screenshot"] = display_path
            else:
                evidence["original_path"] = str(raw_path)
                evidence["retained"] = False
        elif attachment.get("body") is not None:
            evidence["inline_body_present"] = True
        retained.append(evidence)
    return retained, primary


def _walk_playwright_suites(suites: list, titles: tuple[str, ...] = ()):
    for suite in suites:
        if not isinstance(suite, dict):
            raise ValueError("Playwright suites must contain objects")
        title = str(suite.get("title") or "").strip()
        path = (*titles, title) if title else titles
        for spec in suite.get("specs") or []:
            if not isinstance(spec, dict):
                raise ValueError("Playwright specs must contain objects")
            yield path, spec
        yield from _walk_playwright_suites(suite.get("suites") or [], path)


def parse_playwright_json(
    path: Path,
    integration_name: str,
    *,
    project_dir: Path | None = None,
    artifact_dir: Path | None = None,
    run_dir: Path | None = None,
) -> list[TestResult]:
    """Normalize Playwright Test's JSON reporter, including attempts and artifacts."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("suites"), list):
        raise ValueError("expected a Playwright Test JSON report with a suites list")

    normalized: list[TestResult] = []
    seen: dict[str, int] = {}
    config = payload.get("config") or {}
    projects = config.get("projects") or [] if isinstance(config, dict) else []
    project_details = {
        str(project.get("name") or project.get("id")): project
        for project in projects
        if isinstance(project, dict) and (project.get("name") or project.get("id"))
    }
    for suite_titles, spec in _walk_playwright_suites(payload["suites"]):
        spec_title = str(spec.get("title") or "test")
        tests = spec.get("tests") or []
        if not isinstance(tests, list):
            raise ValueError("Playwright spec tests must be a list")
        for test in tests:
            if not isinstance(test, dict):
                raise ValueError("Playwright tests must contain objects")
            project_name = str(test.get("projectName") or test.get("projectId") or "default")
            attempts = test.get("results") or []
            if not isinstance(attempts, list):
                raise ValueError("Playwright test results must be a list")
            final = attempts[-1] if attempts else {"status": "skipped", "duration": 0}
            if not isinstance(final, dict):
                raise ValueError("Playwright test attempts must contain objects")
            raw_status = str(final.get("status") or "interrupted")
            expected_status = str(test.get("expectedStatus") or "passed")
            if raw_status == expected_status and raw_status == "failed":
                status = "Pass"
            elif raw_status != expected_status and expected_status != "skipped":
                status = "Fail" if raw_status != "interrupted" else "EngineError"
            else:
                status = _PLAYWRIGHT_FINAL_STATUS.get(raw_status, "EngineError")
            flaky = status == "Pass" and any(
                isinstance(attempt, dict) and attempt.get("status") not in {expected_status, "skipped"}
                for attempt in attempts[:-1]
            )
            attachments, primary = _retain_playwright_attachments(
                final.get("attachments") or [], project_dir, artifact_dir, run_dir
            )
            location = {
                key: spec.get(key)
                for key in ("file", "line", "column")
                if spec.get(key) is not None
            }
            identity = json.dumps([suite_titles, spec_title, project_name, location], sort_keys=True)
            base_id = (
                f"external.{_slug(integration_name)}.playwright.{_slug(project_name)}."
                f"{_slug(spec_title)}.{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:10]}"
            )
            seen[base_id] = seen.get(base_id, 0) + 1
            test_id = base_id if seen[base_id] == 1 else f"{base_id}.{seen[base_id]}"
            metadata = {
                "kind": "external",
                "external_format": "playwright",
                "framework": "playwright",
                "language": "javascript-typescript",
                "tool": integration_name,
                "project": project_name,
                "suite_path": list(suite_titles),
                "case_name": spec_title,
                "location": location,
                "expected_status": expected_status,
                "playwright_status": raw_status,
                "retry": final.get("retry", max(len(attempts) - 1, 0)),
                "attempt_count": len(attempts),
                "attempts": [
                    {
                        key: attempt.get(key)
                        for key in ("status", "duration", "retry", "workerIndex", "parallelIndex")
                        if attempt.get(key) is not None
                    }
                    for attempt in attempts
                    if isinstance(attempt, dict)
                ],
                "flaky": flaky,
                "tags": spec.get("tags") or [],
                "annotations": test.get("annotations") or [],
                "attachments": attachments,
                "project_metadata": (project_details.get(project_name) or {}).get("metadata") or {},
                "module": f"Browser / {integration_name}",
                "source": "Playwright Test JSON",
                **primary,
            }
            error = _playwright_error(final)
            if flaky and not error:
                error = f"passed after {len(attempts) - 1} failed attempt(s)"
            normalized.append(
                TestResult(
                    test_id=test_id,
                    operation_id=f"external:{integration_name}",
                    rule="EXT",
                    status=status,
                    expected_status=None,
                    actual_status=None,
                    elapsed_ms=float(final.get("duration", 0)),
                    request={},
                    response=None,
                    error=error,
                    metadata=metadata,
                )
            )
    return normalized


_SARIF_LEVEL_RANK = {"none": 0, "note": 1, "warning": 2, "error": 3}


def _sarif_rule_map(run: dict) -> dict[str, dict]:
    rules: dict[str, dict] = {}
    tool = run.get("tool") or {}
    components = [tool.get("driver") or {}, *(tool.get("extensions") or [])]
    for component in components:
        if not isinstance(component, dict):
            continue
        for rule in component.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            rule_id = rule.get("id")
            if rule_id:
                rules[rule_id] = rule
    return rules


def _sarif_message(result: dict) -> str:
    message = result.get("message") or {}
    return str(message.get("text") or message.get("markdown") or "security finding")[:4000]


def _sarif_location(result: dict) -> dict:
    locations = result.get("locations") or []
    if not locations or not isinstance(locations[0], dict):
        return {}
    physical = (locations[0].get("physicalLocation") or {})
    artifact = physical.get("artifactLocation") or {}
    region = physical.get("region") or {}
    return {
        key: value
        for key, value in {
            "uri": artifact.get("uri"),
            "uri_base_id": artifact.get("uriBaseId"),
            "start_line": region.get("startLine"),
            "start_column": region.get("startColumn"),
            "end_line": region.get("endLine"),
            "end_column": region.get("endColumn"),
        }.items()
        if value is not None
    }


def _sarif_fingerprint(result: dict, rule_id: str, location: dict, message: str) -> str:
    fingerprints = result.get("partialFingerprints") or result.get("fingerprints") or {}
    if isinstance(fingerprints, dict) and fingerprints:
        first_key = sorted(fingerprints)[0]
        return str(fingerprints[first_key])
    identity = json.dumps([rule_id, location, message], sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def _sarif_status(result: dict, level: str, fail_on: str) -> str:
    if result.get("suppressions"):
        return "Not Executed"
    kind = result.get("kind")
    if kind == "pass":
        return "Pass"
    if kind == "notApplicable":
        return "Not Executed"
    if fail_on == "never":
        return "Pass"
    threshold = _SARIF_LEVEL_RANK[fail_on]
    return "Fail" if _SARIF_LEVEL_RANK.get(level, 1) >= threshold else "Pass"


def parse_sarif(path: Path, integration_name: str, fail_on: str = "warning") -> list[TestResult]:
    """Normalize SARIF 2.1 findings without discarding security evidence."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if fail_on not in {"note", "warning", "error", "never"}:
        raise ValueError(f"unsupported SARIF failure threshold: {fail_on}")
    if not isinstance(payload, dict) or payload.get("version") != "2.1.0" or not isinstance(payload.get("runs"), list):
        raise ValueError("expected a SARIF 2.1.0 document with a runs list")

    normalized: list[TestResult] = []
    seen: dict[str, int] = {}
    for run_index, run in enumerate(payload["runs"], start=1):
        if not isinstance(run, dict):
            raise ValueError(f"runs[{run_index - 1}] must be an object")
        driver = ((run.get("tool") or {}).get("driver") or {})
        tool_name = driver.get("name") or integration_name
        rules = _sarif_rule_map(run)
        findings = run.get("results") or []
        if not findings:
            normalized.append(
                TestResult(
                    test_id=f"external.{_slug(integration_name)}.sarif.run_{run_index}.clean",
                    operation_id=f"external:{integration_name}",
                    rule="EXT",
                    status="Pass",
                    expected_status=None,
                    actual_status=None,
                    elapsed_ms=None,
                    request={},
                    response=None,
                    error=None,
                    metadata={
                        "kind": "external",
                        "external_format": "sarif",
                        "tool": integration_name,
                        "scanner": tool_name,
                        "case_name": "No SARIF findings",
                        "module": f"Security / {integration_name}",
                        "source": f"SARIF: {tool_name}",
                    },
                )
            )
            continue

        for finding in findings:
            if not isinstance(finding, dict):
                raise ValueError(f"runs[{run_index - 1}].results contains a non-object finding")
            rule_id = str(finding.get("ruleId") or "unknown-rule")
            rule = rules.get(rule_id) or {}
            level = str(
                finding.get("level")
                or (rule.get("defaultConfiguration") or {}).get("level")
                or "warning"
            )
            message = _sarif_message(finding)
            location = _sarif_location(finding)
            fingerprint = _sarif_fingerprint(finding, rule_id, location, message)
            base_id = f"external.{_slug(integration_name)}.sarif.{_slug(rule_id)}.{_slug(fingerprint)}"
            seen[base_id] = seen.get(base_id, 0) + 1
            test_id = base_id if seen[base_id] == 1 else f"{base_id}.{seen[base_id]}"
            status = _sarif_status(finding, level, fail_on)
            properties = rule.get("properties") or {}
            help_uri = rule.get("helpUri")
            metadata = {
                "kind": "external",
                "external_format": "sarif",
                "tool": integration_name,
                "scanner": tool_name,
                "rule_id": rule_id,
                "severity": level,
                "security_severity": properties.get("security-severity"),
                "tags": properties.get("tags") or [],
                "location": location,
                "fingerprint": fingerprint,
                "baseline_state": finding.get("baselineState"),
                "suppressed": bool(finding.get("suppressions")),
                "help_uri": help_uri,
                "case_name": rule.get("name") or rule_id,
                "module": f"Security / {integration_name}",
                "source": f"SARIF: {tool_name}",
            }
            normalized.append(
                TestResult(
                    test_id=test_id,
                    operation_id=f"external:{integration_name}",
                    rule="EXT",
                    status=status,
                    expected_status=None,
                    actual_status=None,
                    elapsed_ms=None,
                    request={},
                    response=None,
                    error=message,
                    metadata={key: value for key, value in metadata.items() if value is not None},
                )
            )
    return normalized


_ZAP_RISK_RANK = {"informational": 0, "low": 1, "medium": 2, "high": 3}


def _zap_risk(alert: dict) -> str:
    code = str(alert.get("riskcode") or "").strip()
    if code in {"0", "1", "2", "3"}:
        return {"0": "informational", "1": "low", "2": "medium", "3": "high"}[code]
    description = str(alert.get("riskdesc") or alert.get("risk") or "").strip().lower()
    return next((risk for risk in ("high", "medium", "low", "informational") if description.startswith(risk)), "informational")


def parse_zap_json(path: Path, integration_name: str, fail_on: str = "medium") -> list[TestResult]:
    """Normalize ZAP Traditional JSON while retaining alert and endpoint evidence."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if fail_on not in {"low", "medium", "high", "never"}:
        raise ValueError(f"unsupported ZAP failure threshold: {fail_on}")
    if not isinstance(payload, dict) or not isinstance(payload.get("site"), list):
        raise ValueError("expected a ZAP Traditional JSON report with a site list")
    results: list[TestResult] = []
    seen: dict[str, int] = {}
    for site_index, site in enumerate(payload["site"]):
        if not isinstance(site, dict):
            raise ValueError(f"site[{site_index}] must be an object")
        site_name = str(site.get("@name") or site.get("name") or f"site-{site_index + 1}")
        alerts = site.get("alerts") or []
        if not isinstance(alerts, list):
            raise ValueError(f"site[{site_index}].alerts must be a list")
        for alert_index, alert in enumerate(alerts):
            if not isinstance(alert, dict):
                raise ValueError(f"site[{site_index}].alerts[{alert_index}] must be an object")
            risk = _zap_risk(alert)
            rule_id = str(alert.get("pluginid") or alert.get("alertRef") or alert.get("alert") or "unknown-alert")
            alert_name = str(alert.get("alert") or alert.get("name") or rule_id)
            instances = alert.get("instances") or [{}]
            if not isinstance(instances, list):
                raise ValueError(f"ZAP alert {rule_id!r} instances must be a list")
            for instance_index, instance in enumerate(instances):
                if not isinstance(instance, dict):
                    raise ValueError(f"ZAP alert {rule_id!r} instance {instance_index} must be an object")
                location = {key: instance.get(key) for key in ("uri", "method", "param") if instance.get(key) is not None}
                identity = json.dumps([rule_id, site_name, location, alert_name], sort_keys=True)
                fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
                base_id = f"external.{_slug(integration_name)}.zap.{_slug(rule_id)}.{fingerprint}"
                seen[base_id] = seen.get(base_id, 0) + 1
                test_id = base_id if seen[base_id] == 1 else f"{base_id}.{seen[base_id]}"
                fails = fail_on != "never" and _ZAP_RISK_RANK[risk] >= _ZAP_RISK_RANK[fail_on]
                evidence = {key: instance.get(key) for key in ("attack", "evidence", "otherinfo") if instance.get(key)}
                metadata = {
                    "kind": "external", "external_format": "zap_json", "tool": integration_name,
                    "scanner": "OWASP ZAP", "rule_id": rule_id, "alert_ref": alert.get("alertRef"),
                    "severity": risk, "confidence": alert.get("confidence"), "site": site_name,
                    "location": location, "evidence": evidence, "fingerprint": fingerprint,
                    "cwe_id": alert.get("cweid"), "wasc_id": alert.get("wascid"),
                    "description": alert.get("desc"), "solution": alert.get("solution"),
                    "reference": alert.get("reference"), "case_name": alert_name,
                    "module": f"Security / {integration_name}", "source": "OWASP ZAP Traditional JSON",
                }
                results.append(TestResult(
                    test_id=test_id, operation_id=f"external:{integration_name}", rule="EXT",
                    status="Fail" if fails else "Pass", expected_status=None, actual_status=None,
                    elapsed_ms=None, request={}, response=None, error=alert_name if fails else None,
                    metadata={key: value for key, value in metadata.items() if value not in (None, {}, "")},
                ))
    if results:
        return results
    return [TestResult(
        test_id=f"external.{_slug(integration_name)}.zap.clean", operation_id=f"external:{integration_name}",
        rule="EXT", status="Pass", expected_status=None, actual_status=None, elapsed_ms=None,
        request={}, response=None, error=None,
        metadata={"kind": "external", "external_format": "zap_json", "tool": integration_name,
                  "scanner": "OWASP ZAP", "case_name": "No ZAP alerts", "module": f"Security / {integration_name}",
                  "source": "OWASP ZAP Traditional JSON"},
    )]


def parse_k6_summary(path: Path, integration_name: str) -> list[TestResult]:
    """Normalize the JSON object passed by k6 to ``handleSummary(data)``.

    Each configured k6 threshold remains an independently visible release
    assertion. Metric aggregates are retained as evidence instead of being
    flattened into a generic test-case message.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("metrics"), dict):
        raise ValueError("expected a k6 handleSummary JSON object with a metrics object")
    if not payload["metrics"]:
        raise ValueError("k6 summary metrics object must contain at least one metric")

    state = payload.get("state") or {}
    if not isinstance(state, dict):
        raise ValueError("k6 summary state must be an object")
    duration_ms = state.get("testRunDurationMs")
    if duration_ms is not None and not isinstance(duration_ms, (int, float)):
        raise ValueError("k6 state.testRunDurationMs must be numeric")

    normalized: list[TestResult] = []
    for metric_name, metric in payload["metrics"].items():
        if not isinstance(metric_name, str) or not isinstance(metric, dict):
            raise ValueError("k6 metrics must map metric names to objects")
        values = metric.get("values") or {}
        thresholds = metric.get("thresholds") or {}
        if not isinstance(values, dict):
            raise ValueError(f"k6 metric {metric_name!r} values must be an object")
        if not isinstance(thresholds, dict):
            raise ValueError(f"k6 metric {metric_name!r} thresholds must be an object")
        for expression, outcome in thresholds.items():
            if isinstance(outcome, bool):
                ok = outcome
            elif isinstance(outcome, dict) and isinstance(outcome.get("ok"), bool):
                ok = outcome["ok"]
            else:
                raise ValueError(
                    f"k6 threshold {metric_name!r} / {expression!r} must contain a boolean ok value"
                )
            status = "Pass" if ok else "Fail"
            observed = json.dumps(values, sort_keys=True, ensure_ascii=False)
            identity = f"{metric_name}\0{expression}"
            normalized.append(
                TestResult(
                    test_id=(
                        f"external.{_slug(integration_name)}.k6."
                        f"{_slug(metric_name)}.{_slug(str(expression))}."
                        f"{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:8]}"
                    ),
                    operation_id=f"external:{integration_name}",
                    rule="EXT",
                    status=status,
                    expected_status=None,
                    actual_status=None,
                    elapsed_ms=float(duration_ms) if duration_ms is not None else None,
                    request={},
                    response=None,
                    error=None if ok else f"k6 threshold failed: {expression}; metric values: {observed}",
                    metadata={
                        "kind": "external",
                        "external_format": "k6",
                        "tool": integration_name,
                        "metric": metric_name,
                        "metric_type": metric.get("type"),
                        "contains": metric.get("contains"),
                        "threshold": str(expression),
                        "threshold_ok": ok,
                        "values": values,
                        "duration_ms": duration_ms,
                        "case_name": f"{metric_name}: {expression}",
                        "module": f"Performance / {integration_name}",
                        "source": f"k6 summary: {integration_name}",
                    },
                )
            )

    if normalized:
        return normalized

    return [
        TestResult(
            test_id=f"external.{_slug(integration_name)}.k6.summary",
            operation_id=f"external:{integration_name}",
            rule="EXT",
            status="Pass",
            expected_status=None,
            actual_status=None,
            elapsed_ms=float(duration_ms) if duration_ms is not None else None,
            request={},
            response=None,
            error=None,
            metadata={
                "kind": "external",
                "external_format": "k6",
                "tool": integration_name,
                "metric_count": len(payload["metrics"]),
                "metrics": {
                    name: {
                        key: metric.get(key)
                        for key in ("type", "contains", "values")
                        if metric.get(key) is not None
                    }
                    for name, metric in payload["metrics"].items()
                },
                "duration_ms": duration_ms,
                "case_name": "Performance summary (no thresholds configured)",
                "module": f"Performance / {integration_name}",
                "source": f"k6 summary: {integration_name}",
            },
        )
    ]


def _engine_result(definition: ExternalIntegrationDef, status: str, reason: str) -> TestResult:
    return TestResult(
        test_id=f"external.{_slug(definition.name)}.engine",
        operation_id=f"external:{definition.name}",
        rule="EXT",
        status=status,
        expected_status=None,
        actual_status=None,
        elapsed_ms=None,
        request={},
        response=None,
        error=reason,
        metadata={
            "kind": "external",
            "tool": definition.name,
            "case_name": "Integration execution",
            "module": f"External / {definition.name}",
            "source": f"External tool: {definition.name}",
        },
    )


def run_integration(
    definition: ExternalIntegrationDef,
    project: QAProject,
    environment: str,
    run_dir: Path,
) -> IntegrationRun:
    env_config = project.qa_config.environments[environment]
    secret_values = _known_secret_values(definition, project, environment)
    suffix = {
        "junit": ".xml",
        "sarif": ".sarif",
        "zap_json": ".zap.json",
        "k6": ".json",
        "playwright": ".json",
    }[definition.format]
    if definition.output_kind == "directory":
        suffix = "_reports"
    output = run_dir / "integrations" / f"{_slug(definition.name)}{suffix}"
    output.parent.mkdir(parents=True, exist_ok=True)
    values = {
        "output": str(output.resolve()),
        "project_dir": str(project.project_dir.resolve()),
        "spec": str((project.project_dir / project.qa_config.spec).resolve()) if project.qa_config.spec else "",
        "base_url": env_config.url or "",
        "environment": environment,
    }
    unknown = _unknown_placeholder(definition.command, values)
    if unknown is not None:
        result = _engine_result(definition, "EngineError", f"unknown integration placeholder: {unknown}")
        return IntegrationRun([result], True)
    command = [_expand_known_placeholders(part, values) for part in definition.command]
    integration_env = {
        key: _expand_known_placeholders(value, values)
        for key, value in definition.env.items()
    }

    # A credential on the command line is visible to every local user in the
    # process list and lands in shell history/CI logs; credentials go in `env:`.
    in_argv = [
        part for part in definition.command
        if any(len(secret) >= 4 and secret in part for secret in (getattr(project, "secret_values", None) or {}))
    ]
    if in_argv:
        result = _engine_result(
            definition, "EngineError",
            "a ${secret:...} value is used in the command line; pass credentials through this integration's env: instead",
        )
        return IntegrationRun([result], True)

    resolved_executable = _resolve_executable(command[0], project.project_dir)
    if resolved_executable is None:
        status = "EngineError" if definition.required else "Blocked"
        result = _engine_result(definition, status, f"executable not found: {command[0]}")
        return IntegrationRun([result], definition.required)
    is_cmd_shim = resolved_executable.lower().endswith((".cmd", ".bat"))
    for template, expanded in zip(definition.command, command):
        problem = _argument_problem(template, expanded, is_cmd_shim)
        if problem is not None:
            result = _engine_result(definition, "EngineError", f"refusing to run: an argument of {command[0]!r} {problem}")
            return IntegrationRun([result], True)
    for key, value in integration_env.items():
        if chr(0) in key or chr(0) in value or "=" in key or not key:
            result = _engine_result(definition, "EngineError", f"refusing to run: invalid environment variable name or value for {key!r}")
            return IntegrationRun([result], True)
    command[0] = resolved_executable

    process_env = _child_environment(integration_env)
    try:
        completed = subprocess.run(
            command,
            cwd=project.project_dir,
            env=process_env,
            capture_output=True,
            text=True,
            timeout=definition.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result = _engine_result(definition, "EngineError", f"timed out after {definition.timeout_seconds}s")
        return IntegrationRun([result], True)
    except OSError as exc:
        result = _engine_result(definition, "EngineError", f"could not start integration: {exc}")
        return IntegrationRun([result], True)

    output_exists = output.is_file() or (definition.output_kind == "directory" and output.is_dir())
    if not output_exists:
        # Scrub the whole text first: cutting first could leave a prefix of a
        # secret at the boundary that no longer matches.
        detail = _scrub((completed.stderr or completed.stdout or "no diagnostic output").strip(), secret_values)[:2000]
        result = _engine_result(
            definition,
            "EngineError",
            f"command exited {completed.returncode} without writing {definition.format.upper()} output to {output.name}: {detail}",
        )
        return IntegrationRun([result], True)
    try:
        # External tools own their raw report generation. Scrub credentials
        # known to Govi Testing Engine immediately, before parsing or retaining the artifact.
        report_files = [output] if output.is_file() else sorted(output.rglob("*.xml"))
        if not report_files:
            raise ValueError(f"{definition.format.upper()} report directory contained no report files")
        for report_file in report_files:
            report_text = report_file.read_text(encoding="utf-8")
            sanitized = _scrub(report_text, secret_values)
            if sanitized != report_text:
                report_file.write_text(sanitized, encoding="utf-8")
        if definition.format == "sarif":
            results = parse_sarif(output, definition.name, definition.sarif_fail_on)
        elif definition.format == "zap_json":
            results = parse_zap_json(output, definition.name, definition.zap_fail_on)
        elif definition.format == "k6":
            results = parse_k6_summary(output, definition.name)
        elif definition.format == "playwright":
            results = parse_playwright_json(
                output,
                definition.name,
                project_dir=project.project_dir,
                artifact_dir=output.parent / f"{_slug(definition.name)}_artifacts",
                run_dir=run_dir,
            )
        else:
            results = parse_junit(
                output,
                definition.name,
                definition.playwright_language,
                browser_framework=definition.browser_framework,
                framework_language=definition.framework_language,
                api_protocol=definition.api_protocol,
            )
        for parsed in results:
            if parsed.error is not None:
                parsed.error = _scrub(parsed.error, secret_values)
            parsed.metadata = _scrub_value(parsed.metadata, secret_values)
    except (ET.ParseError, json.JSONDecodeError, OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        result = _engine_result(definition, "EngineError", f"invalid {definition.format.upper()} report: {exc}")
        return IntegrationRun([result], True)
    if not results:
        result = _engine_result(definition, "EngineError", f"{definition.format.upper()} report contained no results")
        return IntegrationRun([result], True)
    failed = completed.returncode != 0 or any(item.status in {"Fail", "EngineError"} for item in results)
    if completed.returncode != 0 and all(item.status not in {"Fail", "EngineError"} for item in results):
        results.append(_engine_result(definition, "EngineError", f"command exited with code {completed.returncode}"))
    return IntegrationRun(results, failed)


def run_integrations(project: QAProject, environment: str, run_dir: Path) -> IntegrationRun:
    results: list[TestResult] = []
    failed = False
    for definition in project.qa_config.integrations:
        run = run_integration(definition, project, environment, run_dir)
        results.extend(run.results)
        failed = failed or run.failed
    return IntegrationRun(results, failed)
