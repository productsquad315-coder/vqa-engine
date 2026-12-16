"""Zero-configuration entry points: `qa demo`, `qa try SPEC`, `qa new SPEC`, `qa open`.

A newcomer should see Govi Testing Engine find something real within seconds, without writing
a config file first. This module turns a contract (or the built-in demo API)
into a runnable project; the CLI prints the result.
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

import yaml

MAX_SPEC_BYTES = 50 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 15


class QuickstartError(Exception):
    """A problem a beginner can fix; the message says how."""


# -- the built-in demo ---------------------------------------------------------


def write_demo_project(directory: Path, base_url: str) -> Path:
    """Write the demo's spec, qa.yaml and resources.yaml (always regenerated)."""
    from .demo.api import API_KEY, OPENAPI, RESOURCES

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "openapi.json").write_text(json.dumps(OPENAPI, indent=2) + "\n", encoding="utf-8")
    (directory / "qa.yaml").write_text(yaml.safe_dump({
        "spec": "openapi.json",
        "validation_error_status": 422,
        "environments": {"demo": {"url": base_url, "headers": {"X-API-Key": API_KEY}}},
    }, sort_keys=False), encoding="utf-8")
    (directory / "resources.yaml").write_text(yaml.safe_dump(RESOURCES, sort_keys=False), encoding="utf-8")
    return directory


def run_demo(directory: Path):
    """Start the demo API on a free localhost port and run the full engine on it."""
    from .demo.api import DemoServer
    from .orchestrate import qa_run_full

    with DemoServer() as server:
        write_demo_project(directory, server.url)
        return qa_run_full(Path(directory), environment="demo"), server.url


# -- a project from any contract ------------------------------------------------


@dataclass
class GeneratedProject:
    directory: Path
    spec_path: Path
    base_url: str
    environment: str
    validation_error_status: int
    coverage_exceptions: list[str] = field(default_factory=list)
    protected_operations: int = 0
    operations: int = 0
    notes: list[str] = field(default_factory=list)


def fetch_spec(source: str) -> tuple[str, str]:
    """Return (text, origin) for a local path or an http(s) URL."""
    if re.match(r"^https?://", source, re.IGNORECASE):
        request = urllib.request.Request(source, headers={"User-Agent": "vqa-engine", "Accept": "application/json, application/yaml, */*"})
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310 - the user typed this URL
                raw = response.read(MAX_SPEC_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise QuickstartError(f"Could not download the spec: {source} answered HTTP {exc.code}.") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise QuickstartError(f"Could not download the spec from {source}: {reason}.") from exc
        origin = source
    else:
        path = Path(source)
        if not path.is_file():
            raise QuickstartError(f"Spec file not found: {path}. Give a path to an OpenAPI/Swagger file, or an https:// link to one.")
        try:
            raw = path.read_bytes()[: MAX_SPEC_BYTES + 1]
        except OSError as exc:
            raise QuickstartError(f"Could not read {path}: {exc.strerror or exc}.") from exc
        origin = str(path)
    if len(raw) > MAX_SPEC_BYTES:
        raise QuickstartError(f"The spec is larger than {MAX_SPEC_BYTES // (1024 * 1024)} MB; refusing to load it.")
    try:
        return raw.decode("utf-8-sig"), origin
    except UnicodeDecodeError as exc:
        raise QuickstartError(f"{origin} is not UTF-8 text. Re-save it as UTF-8.") from exc


def _parse_document(text: str, origin: str) -> dict[str, Any]:
    from .safe_input import SPEC_LIMITS, SafeInputError, parse_document

    try:
        document = parse_document(text, origin, SPEC_LIMITS, json_normalize=True)
    except SafeInputError as exc:
        raise QuickstartError(str(exc)) from exc
    if not isinstance(document, dict) or not ("openapi" in document or "swagger" in document):
        raise QuickstartError(
            f"{origin} does not look like an OpenAPI/Swagger contract (no top-level 'openapi' or 'swagger' field)."
        )
    return document


def _first_server_url(document: dict[str, Any]) -> str | None:
    if str(document.get("swagger", "")) == "2.0":
        host = document.get("host")
        if not host:
            return None
        schemes = document.get("schemes") or ["https"]
        scheme = "https" if "https" in schemes else schemes[0]
        return f"{scheme}://{host}{document.get('basePath') or ''}".rstrip("/")
    servers = document.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict) and servers[0].get("url"):
        url = str(servers[0]["url"])
        for name, variable in (servers[0].get("variables") or {}).items():
            if isinstance(variable, dict) and "default" in variable:
                url = url.replace("{" + name + "}", str(variable["default"]))
        return url.rstrip("/")
    return None


def _validate_base_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise QuickstartError(f"'{url}' is not a usable base URL. Pass one like --url https://api.example.com")
    if parts.username or parts.password:
        raise QuickstartError("Do not put a user name or password in the URL; credentials belong in qa.yaml headers.")
    return url.rstrip("/")


def is_local_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")


def _declared_validation_status(document: dict[str, Any]) -> int:
    counts: Counter[int] = Counter()
    for item in (document.get("paths") or {}).values():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if isinstance(operation, dict) and method.lower() in {"post", "put", "patch"}:
                for status in (operation.get("responses") or {}):
                    if str(status) in {"400", "422"}:
                        counts[int(status)] += 1
    return counts.most_common(1)[0][0] if counts else 400


def _protected_operation_count(document: dict[str, Any]) -> int:
    global_security = bool(document.get("security"))
    total = 0
    for item in (document.get("paths") or {}).values():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if isinstance(operation, dict) and method.lower() in {"get", "post", "put", "patch", "delete", "head", "options"}:
                security = operation.get("security", None)
                if (security is None and global_security) or security:
                    total += 1
    return total


def _render_qa_yaml(
    qa_config: dict[str, Any], environment: str, protected_operations: int,
    header_hint_lines: list[str] | None = None,
) -> str:
    """Dump qa.yaml, adding a commented auth-header example when operations need one.

    PyYAML drops comments on a round trip, so the hint is spliced in as text
    after the dump rather than carried on the dict. It is commented out (and
    thus inert) because the engine does not know the real header VALUE --
    this is scaffolding for a human, never a functional change to auth.

    ``header_hint_lines`` lets a smarter caller (`qa draft-setup`) supply the
    actual resolved header name(s)/shape(s) for this contract instead of the
    generic `Authorization: Bearer ...` example; the default keeps `qa new`'s
    output byte-for-byte unchanged.
    """
    text = yaml.safe_dump(qa_config, sort_keys=False)
    if not protected_operations:
        return text
    hint_lines = header_hint_lines if header_hint_lines else ["Authorization: Bearer ${secret:API_TOKEN}"]
    lines = text.splitlines()
    out: list[str] = []
    in_target_env = False
    inserted = False
    for line in lines:
        out.append(line)
        if inserted:
            continue
        stripped = line.strip()
        if line.startswith("environments:"):
            continue
        key = stripped.rstrip(":").strip("'\"")
        if line.startswith("  ") and not line.startswith("   ") and stripped.endswith(":"):
            in_target_env = key == environment
            continue
        if in_target_env and stripped.startswith("url:"):
            out.append("    # headers:")
            for hint in hint_lines:
                out.append(f"    #   {hint}")
            inserted = True
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def project_from_spec(
    source: str, directory: Path, *, url: str | None = None, environment: str = "default",
    header_hint_lines: list[str] | None = None,
) -> GeneratedProject:
    """Build a runnable project folder from a contract; nothing is sent anywhere."""
    from .config import ConfigValidationError, load_qa_project
    from .contract import convert_swagger2_with_report, is_swagger2
    from .plan import CoverageGapError, build_plan

    text, origin = fetch_spec(source)
    document = _parse_document(text, origin)
    original = copy.deepcopy(document)
    notes: list[str] = []
    if is_swagger2(document):
        try:
            document, report = convert_swagger2_with_report(document)
        except Exception as exc:  # noqa: BLE001 - conversion errors are many shapes; all mean "cannot use this spec"
            raise QuickstartError(f"Could not convert the Swagger 2.0 contract: {exc}") from exc
        if report.has_blocking:
            notes.append(
                f"{len(report.blocked_operations)} operation(s) lost required details in the Swagger 2 -> OpenAPI 3 "
                "conversion and will stay Blocked (see the conversion report)."
            )
    base_url = _validate_base_url(url) if url else None
    if base_url is None:
        discovered = _first_server_url(original)
        if not discovered or not re.match(r"^https?://", discovered, re.IGNORECASE):
            raise QuickstartError(
                "The contract does not say where the API runs. Tell me with --url, for example: --url https://api.example.com"
            )
        base_url = _validate_base_url(discovered)

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    spec_path = directory / "openapi.json"
    spec_path.write_text(json.dumps(document, indent=2, default=str) + "\n", encoding="utf-8")

    status = _declared_validation_status(document)
    protected_operations = _protected_operation_count(document)
    qa_config: dict[str, Any] = {
        "spec": spec_path.name,
        "validation_error_status": status,
        "environments": {environment: {"url": base_url}},
        "coverage_exceptions": [],
    }
    qa_yaml = directory / "qa.yaml"
    qa_yaml.write_text(_render_qa_yaml(qa_config, environment, protected_operations, header_hint_lines), encoding="utf-8")

    try:
        project = load_qa_project(directory)
        build_plan(project, environment, enforce_coverage=True)
    except CoverageGapError as exc:
        # Operations with no 2xx response cannot be tested by happy path; the
        # coverage gate would refuse the run, which is not helpful on day one.
        qa_config["coverage_exceptions"] = sorted({gap.operation_id for gap in exc.gaps})
        qa_yaml.write_text(_render_qa_yaml(qa_config, environment, protected_operations, header_hint_lines), encoding="utf-8")
        notes.append(
            f"{len(qa_config['coverage_exceptions'])} operation(s) declare no success response, so they are listed under "
            "coverage_exceptions in qa.yaml."
        )
        project = load_qa_project(directory)
    except ConfigValidationError as exc:
        raise QuickstartError("The contract could not be loaded:\n  " + "\n  ".join(str(e) for e in exc.errors[:5])) from exc

    return GeneratedProject(
        directory=directory, spec_path=spec_path, base_url=base_url, environment=environment,
        validation_error_status=status, coverage_exceptions=list(qa_config["coverage_exceptions"]),
        protected_operations=protected_operations,
        operations=len(project.contract.operations), notes=notes,
    )


# -- finding and opening reports -------------------------------------------------


def latest_report(roots: Iterable[Path]) -> Path | None:
    """The newest Excel report under any ``<root>/runs/*/`` folder."""
    newest: tuple[float, Path] | None = None
    for root in roots:
        for report in Path(root).glob("runs/*/*_QA_Report.xlsx"):
            try:
                stamp = report.stat().st_mtime
            except OSError:
                continue
            if newest is None or stamp > newest[0]:
                newest = (stamp, report)
    return newest[1] if newest else None


def open_path(path: Path) -> bool:
    """Open a file in the user's default application; False if the OS cannot."""
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])  # noqa: S603, S607
        else:
            subprocess.Popen(["xdg-open", str(path)])  # noqa: S603, S607
        return True
    except (OSError, ValueError):
        return False


__all__ = [
    "GeneratedProject", "QuickstartError", "fetch_spec", "is_local_url", "latest_report",
    "open_path", "project_from_spec", "run_demo", "write_demo_project",
]
