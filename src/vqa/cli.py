"""The `qa` command-line entry point.

Subcommands land one per milestone:
  qa lint     -- M1  (validate config + spec, no requests sent)
  qa plan     -- M3  (compile and print the test list)
  qa run      -- M4/M7 (plan + execute + report)
  qa describe -- explore a spec's operations/fields/constraints in plain
                 text, without needing a fully-valid project yet
  qa cleanup  -- V2 stretch, see build doc §4/§12

Running bare `qa` (no subcommand) shows BANNER instead of argparse's
default "the following arguments are required" error -- a first-run user
typing just `qa` should land on "what is this and how do I start," not a
usage error.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

from .atomic_io import AtomicWriteError, LockTimeoutError, advisory_lock, write_json_atomic, write_text_atomic
from .baseline import QADataError
from .config import LOCAL_SECRETS_FILENAME, ConfigValidationError, is_gitignored, load_qa_project

VERSION = "0.1.0"
_ONBOARDED_PROJECT_MARKER = ".vqa-onboarded.json"

_BANNER_PLAIN = r"""
██╗   ██╗ ██████╗  █████╗
██║   ██║██╔═══██╗██╔══██╗
██║   ██║██║   ██║███████║
╚██╗ ██╔╝██║▄▄ ██║██╔══██║
 ╚████╔╝ ╚██████╔╝██║  ██║
  ╚═══╝   ╚══▀▀═╝ ╚═╝  ╚═╝
""".strip("\n")

_QUICKSTART = """\
FASTEST WAY IN

  qa demo                     See Govi Testing Engine find 4 planted bugs in a sample API (20 seconds, nothing leaves your machine).
  qa try openapi.json         Point Govi Testing Engine at YOUR contract (file or https link): safe, read-only, no setup.
  qa new openapi.json         Create a ready-to-edit project for your API in this folder.
  qa open                     Open the latest report.

PILOT QUICKSTART

  1. qa init .                Save your API details.
  2. qa check .               Safely check setup, config, and the test plan.
  3. qa run .                 Run approved checks and create evidence.
  4. qa verify-run runs/...   Verify retained evidence before sharing it.

Start with a staging or disposable environment. `qa run` can send real
requests; Govi Testing Engine only cleans up resources it created in the current run.

Need help with a specific command? Run `qa <command> --help`. Full
walkthrough: docs/QA_ENGINEER_GUIDE.md.
"""


def _colour(text: str, code: str) -> str:
    """Use colour only for an interactive terminal; logs stay clean and copyable."""
    if sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
        return f"\x1b[{code}m{text}\x1b[0m"
    return text


def _banner() -> str:
    title = _colour(_BANNER_PLAIN, "38;5;81")
    label = _colour("DETERMINISTIC QUALITY ENGINE", "1;38;5;45")
    status = _colour(f"Pilot · v{VERSION}", "38;5;245")
    return f"{title}\n\n  {label}  {status}\n\n{_QUICKSTART}"


BANNER = _banner()


def _yaml_file(path, *, spec: bool = False):
    """Read a YAML/JSON file under the engine's size, depth and alias limits.

    Errors keep the ``yaml.YAMLError`` type so every existing handler still
    catches them, but the text is one short sentence, never a traceback.
    """
    import yaml

    from .safe_input import CONFIG_LIMITS, SPEC_LIMITS, SafeInputError, load_document

    try:
        return load_document(Path(path), SPEC_LIMITS if spec else CONFIG_LIMITS, json_normalize=spec)
    except SafeInputError as exc:
        raise yaml.YAMLError(str(exc)) from exc


@contextlib.contextmanager
def _quiet_engine():
    """Hide pytest's own progress output; a beginner wants the story, not the dots."""
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        yield sink


def _print_findings_story(result) -> None:
    """A newcomer's summary: what was found, worst first, in plain words."""
    from .findings import consolidate_findings

    status_words = {"Pass": "passed", "Fail": "failed", "Blocked": "blocked", "EngineError": "engine errors", "Not Executed": "not run"}
    totals = ", ".join(f"{count} {status_words.get(name, name.lower())}" for name, count in sorted(result.counts.items(), key=lambda kv: kv[0] != "Pass"))
    try:
        payload = json.loads(Path(result.results_path).read_text(encoding="utf-8"))
        findings = consolidate_findings(payload)
    except (OSError, ValueError, TypeError):
        findings = []
    if not findings:
        print(f"No problems found. ({totals or 'no checks ran'})")
        return
    rank = {"confirmed": 0, "probable": 1, "needs review": 2, "test/config issue": 3}
    ordered = sorted(findings, key=lambda f: (rank.get(f.confidence, 9), -f.occurrence_count, f.title))
    print(f"Govi Testing Engine found {len(findings)} thing(s) worth a look:")
    for number, finding in enumerate(ordered[:10], 1):
        checks = f"{finding.occurrence_count} check" + ("" if finding.occurrence_count == 1 else "s")
        print(f"  {number}. [{finding.confidence}] {finding.title}  ({checks})")
    if len(ordered) > 10:
        print(f"  ... and {len(ordered) - 10} more in the report")
    print(f"Checks run: {totals}.")


def _cmd_demo(args: argparse.Namespace) -> int:
    """Run the engine against a built-in API with planted flaws."""
    import time

    from .demo.api import PLANTED_FLAWS
    from .quickstart import latest_report, open_path, run_demo

    directory = Path(args.dir)
    print("Govi Testing Engine demo: a small API with 4 planted bugs. It runs on this computer only; nothing is sent anywhere.")
    print("Planning and running the checks (about 10-20 seconds)...")
    started = time.monotonic()
    try:
        with _quiet_engine() as sink:
            result, _url = run_demo(directory)
    except Exception as exc:  # noqa: BLE001 - a demo must explain, not trace
        print(f"The demo could not run: {exc}")
        tail = sink.getvalue().strip().splitlines()[-5:]
        if tail:
            print("Last output: " + " | ".join(tail))
        return 1
    print(f"Done in {time.monotonic() - started:.0f}s.")
    print()
    _print_findings_story(result)
    print()
    print("The 4 planted bugs (did Govi Testing Engine find them?):")
    for number, flaw in enumerate(PLANTED_FLAWS, 1):
        print(f"  {number}. {flaw}")
    print()
    report = latest_report([directory])
    print(f"Full report: {report or result.report_path}")
    print("Next: `qa open` to view it, then `qa try <your openapi file or link>` to test your own API.")
    if args.open and report:
        open_path(report)
    return 0


def _confirm_remote(url: str, assume_yes: bool) -> bool:
    print(f"Govi Testing Engine will send READ-ONLY requests (GET/HEAD only; never POST, PUT, PATCH or DELETE) to: {url}")
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Not running interactively, so I need your explicit go-ahead: add --yes to continue.")
        return False
    return input("Continue? [y/N] ").strip().lower() in {"y", "yes"}


def _cmd_try(args: argparse.Namespace) -> int:
    """Zero-config, read-only first look at a real API from its contract."""
    from .orchestrate import NoResultsError, qa_run_full
    from .quickstart import QuickstartError, is_local_url, latest_report, open_path, project_from_spec

    directory = Path(args.dir)
    try:
        project = project_from_spec(args.spec, directory, url=args.url, environment="try")
    except QuickstartError as exc:
        print(str(exc))
        return 1
    print(f"Read the contract: {project.operations} operations. API address: {project.base_url}")
    if not is_local_url(project.base_url) and not _confirm_remote(project.base_url, args.yes):
        print("Stopped before sending anything. Your files are in " + str(directory))
        return 1
    for note in project.notes:
        print("Note: " + note)
    print("Running read-only checks...")
    try:
        with _quiet_engine() as sink:
            result = qa_run_full(directory, environment="try", read_only=True)
    except (NoResultsError, Exception) as exc:  # noqa: BLE001
        print(f"The run could not finish: {exc}")
        tail = sink.getvalue().strip().splitlines()[-5:]
        if tail:
            print("Last output: " + " | ".join(tail))
        return 1
    print()
    _print_findings_story(result)
    blocked = result.counts.get("Blocked", 0)
    if blocked:
        print()
        print(f"{blocked} check(s) were blocked, not failed (writes are off in a first look, or credentials/IDs are missing).")
        if project.protected_operations:
            print(
                f"{project.protected_operations} operation(s) need authentication. Add a header under "
                f"environments.try.headers in {directory / 'qa.yaml'} (use ${{secret:NAME}} for secrets), then `qa run -r`."
            )
    report = latest_report([directory])
    print()
    print(f"Full report: {report or result.report_path}")
    print(f"Next: `qa open` to view it. Keep going in {directory}: `qa run -r` re-runs read-only; `qa run` also tests writes.")
    print("Tip: exploring the spec yourself in a Swagger/OpenAPI UI? Use 'Schema', not 'Execute' -- Execute sends a real request.")
    if args.open and report:
        open_path(report)
    return 0


def _cmd_new(args: argparse.Namespace) -> int:
    """Create a ready-to-edit project folder from a contract; sends nothing."""
    from .quickstart import QuickstartError, project_from_spec

    directory = Path(args.dir)
    if (directory / "qa.yaml").exists() and not args.force:
        print(f"{directory / 'qa.yaml'} already exists. Use --force to replace the generated files, or pick another folder with --dir.")
        return 1
    try:
        project = project_from_spec(args.spec, directory, url=args.url, environment=args.environment)
    except QuickstartError as exc:
        print(str(exc))
        return 1
    print(f"Created a Govi Testing Engine project in {directory.resolve()}")
    print(f"  openapi.json   the contract ({project.operations} operations)")
    print(f"  qa.yaml        API address {project.base_url}, environment '{project.environment}'")
    for note in project.notes:
        print("Note: " + note)
    if project.protected_operations:
        print(
            f"{project.protected_operations} operation(s) need authentication: add a header under "
            f"environments.{project.environment}.headers in qa.yaml (use ${{secret:NAME}} for secrets)."
        )
    print("Next: `qa check` (safe preflight, sends nothing), then `qa run -r` (read-only), then `qa run`.")
    print("Tip: exploring the spec yourself in a Swagger/OpenAPI UI? Use 'Schema', not 'Execute' -- Execute sends a real request.")
    return 0


def _print_onboarding_assessment(assessment) -> None:
    print(f"\nWhat Govi Testing Engine understands: {assessment.source.label}")
    print(assessment.summary)
    print("\nCoverage gaps to resolve:")
    for gap in assessment.coverage_gaps:
        print(f"  - {gap}")
    print("\nNext safe step:")
    for step in assessment.next_steps:
        print(f"  - {step}")


def _mark_onboarded_project(directory: Path) -> None:
    """Persist that this project entered through the consent-first pilot flow."""
    write_json_atomic(directory / _ONBOARDED_PROJECT_MARKER, {"onboarding": "consent-first", "version": 1})


def _cmd_onboard(args: argparse.Namespace) -> int:
    """One customer-facing entry point: an OpenAPI/Swagger contract."""
    from .onboarding import OnboardingInputError, assess_onboarding_input
    from .quickstart import QuickstartError, fetch_spec

    source_value = args.source
    try:
        # A generic local filename such as api.json is only identifiable from
        # its validated content; extensions alone must not make us guess.
        content = None
        if Path(source_value).is_file():
            content, _ = fetch_spec(source_value)
        assessment = assess_onboarding_input(source_value, content=content)
    except (OnboardingInputError, QuickstartError) as exc:
        print(f"Could not onboard: {exc}")
        return 1
    _print_onboarding_assessment(assessment)
    directory = Path(args.dir)
    environment = args.environment
    code = _cmd_new(argparse.Namespace(
        spec=source_value, url=args.url, dir=str(directory), environment=environment, force=args.force,
    ))
    if code:
        return code
    _mark_onboarded_project(directory)
    print()
    print("--- Coverage confidence ---")
    return _cmd_coverage_confidence(argparse.Namespace(project_dir=str(directory), environment=environment, out=None))


def _preview_from_project(project, environment: str | None):
    """Build the exact side-effect preview shared by preview-run and run approval."""
    from .plan import build_plan
    from .preview_run import analyze_preview_run

    active_environment = environment or next(iter(project.qa_config.environments))
    plan = build_plan(project, active_environment, enforce_coverage=False)
    operations = {operation.operation_id: operation for operation in project.contract.operations}
    checks: list[dict] = []
    for test in plan.tests:
        operation = operations.get(test.operation_id)
        item = {
            "check_id": test.test_id,
            "operation_id": test.operation_id,
            "method": operation.method if operation else None,
            "path": operation.path if operation else None,
            "reason": test.blocked_reason,
            "rule": test.rule,
        }
        for resource_name, resource in project.resources.resources.items():
            if test.operation_id in resource.created_by:
                cleanup_op = operations.get(resource.cleanup.operation)
                item["created_resources"] = [resource_name]
                item["cleanup"] = {
                    "operation_id": resource.cleanup.operation,
                    "method": cleanup_op.method if cleanup_op else None,
                    "path": cleanup_op.path if cleanup_op else None,
                }
                break
        checks.append(item)
    return analyze_preview_run(checks), active_environment


def _cmd_preview_run(args: argparse.Namespace) -> int:
    """Show planned side effects before a run; never contacts the target."""
    try:
        project = load_qa_project(Path(args.project_dir), allow_unresolved_secrets=True)
        preview, environment = _preview_from_project(project, args.environment)
    except (ConfigValidationError, QADataError, ValueError) as exc:
        print(str(exc))
        return 1
    payload = preview.to_dict()
    out_path = Path(args.out) if args.out else Path(args.project_dir) / "preview-run.json"
    write_json_atomic(out_path, payload)
    print(f"Preview for environment {environment}: {payload['counts']['reads']} read(s), {payload['counts']['writes']} write(s), "
          f"{payload['counts']['created_resources']} created resource(s), {payload['counts']['cleanup_actions']} cleanup action(s).")
    if payload["counts"]["rate_limit_sensitive"]:
        print(f"Rate-limit-sensitive checks: {payload['counts']['rate_limit_sensitive']}.")
    print(f"Preview written to {out_path}")
    if preview.requires_write_approval:
        print("WRITES NEED EXPLICIT APPROVAL. Review the preview, then run: qa run " + str(args.project_dir) + " --approve-writes")
    else:
        print("No writes are planned. Safe next step: qa run " + str(args.project_dir) + " --read-only")
    return 0


def _latest_complete_run_results(project_dir: Path) -> Path | None:
    """The results.json of the most recently completed run bundle, if any.

    Mirrors `_cmd_report`'s own "latest run" search (same runs/* glob,
    same run-manifest.json completeness check) so both commands agree on
    what counts as real evidence. Returns None -- never raises -- when no
    project has run yet, or the latest run's results.json is missing: a
    user running `qa coverage-confidence` before `qa run` must still get a
    plan-only answer, not a crash.
    """
    from .run_bundle import is_run_incomplete

    runs_dir = project_dir / "runs"
    try:
        candidates = [path for path in runs_dir.glob("*") if (path / "run-manifest.json").is_file()]
    except OSError:
        return None
    candidates = [path for path in candidates if not is_run_incomplete(path)]
    if not candidates:
        return None
    run_dir = max(candidates, key=lambda path: path.stat().st_mtime)
    results_path = run_dir / "results.json"
    return results_path if results_path.is_file() else None


def _cmd_coverage_confidence(args: argparse.Namespace) -> int:
    from .coverage_confidence import summarize_coverage
    from .plan import build_operation_coverage, build_plan
    from .reporting.results_stream import iter_results_rows

    try:
        project = load_qa_project(Path(args.project_dir), allow_unresolved_secrets=True)
        environment = args.environment or next(iter(project.qa_config.environments))
        plan = build_plan(project, environment, enforce_coverage=False)
        results_path = _latest_complete_run_results(Path(args.project_dir))
        results = None
        if results_path is not None:
            try:
                results = list(iter_results_rows(results_path))
            except (OSError, ValueError) as exc:
                # Evidence is advisory here: an unreadable/corrupt results.json
                # from an old or hand-edited run must fall back to a plan-only
                # answer, not block the whole command.
                print(f"Note: could not read {results_path} ({exc}); showing plan-only coverage.")
                results = None
        rows = build_operation_coverage(plan, project.contract, project.qa_config.coverage_exceptions, results=results)
        summary = summarize_coverage(rows)
    except (ConfigValidationError, QADataError, ValueError) as exc:
        print(str(exc))
        return 1
    out_path = Path(args.out) if args.out else Path(args.project_dir) / "coverage-confidence.json"
    write_json_atomic(out_path, summary.to_dict())
    print("Coverage confidence: " + ", ".join(f"{state.replace('_', ' ')}={count}" for state, count in summary.counts.items()))
    for item in summary.operations:
        if item.confidence in {"blocked", "unknown", "excluded_with_reason"}:
            print(f"  - {item.operation_id}: {item.confidence.replace('_', ' ')} — {item.reason}")
    print(f"Coverage confidence written to {out_path}")
    return 0


def _cmd_open(args: argparse.Namespace) -> int:
    """Open the newest report (or findings file) from this folder or a previous demo/try."""
    from .quickstart import latest_report, open_path

    roots = [Path(args.dir)] if args.dir else [Path("."), Path("vqa-try"), Path("vqa-demo")]
    report = latest_report(roots)
    if report is None:
        print("No report found yet. Run `qa demo` to see one in 20 seconds, or `qa run` in your project.")
        return 1
    target = report.with_name("findings.md") if args.findings and report.with_name("findings.md").is_file() else report
    print(target)
    if not args.print_only and not open_path(target):
        print("Could not open it automatically; open the file above yourself.")
    return 0


def _cmd_quickstart(_args: argparse.Namespace) -> int:
    """Show the zero-risk pilot workflow without requiring a project."""
    print(BANNER)
    return 0


def _ask(prompt: str, default: str | None = None) -> str:
    """Ask a beginner-friendly question and make the default visible."""
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or (default or "")


def _relative_or_absolute(path: Path, project_dir: Path) -> str:
    """Prefer a portable qa.yaml path, retaining absolute paths when needed."""
    try:
        return str(path.relative_to(project_dir.resolve()))
    except ValueError:
        return str(path)


def _swagger2_draft_path(source: Path) -> Path:
    return source.with_name(f"{source.stem}.openapi3.generated.yaml")


def _conversion_report_path(output: Path) -> Path:
    return output.with_name(output.stem + ".conversion-report.json")


def _convert_swagger2_file(source: Path, output: Path, *, force: bool):
    """Write a separate, reviewable OpenAPI 3 draft plus its conversion-loss
    report, and return the report."""
    import yaml

    from .contract import (
        Swagger2ConversionError, convert_swagger2_with_report, is_swagger2, write_conversion_report,
    )

    try:
        document = _yaml_file(source, spec=True)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Swagger2ConversionError(f"Could not read {source}: {exc}") from exc
    if not is_swagger2(document):
        raise Swagger2ConversionError(f"{source} is not a Swagger 2.0 document (`swagger: '2.0'`).")
    if output.exists() and not force:
        raise FileExistsError(f"{output} already exists. Review it, or use --force to replace that generated draft.")
    converted, report = convert_swagger2_with_report(document)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(yaml.safe_dump(converted, sort_keys=False), encoding="utf-8")
    write_conversion_report(report, _conversion_report_path(output))
    return report


def _cmd_init(args: argparse.Namespace) -> int:
    """Create a small, reviewable qa.yaml without making any network calls."""
    import yaml

    project_dir = Path(args.project_dir)
    qa_yaml = project_dir / "qa.yaml"
    if qa_yaml.exists() and not args.force:
        print(f"{qa_yaml} already exists. Nothing changed. Use --force only after reviewing it.")
        return 1

    api_url = args.api_url or ""
    environment = args.environment
    spec = args.spec or ""
    validation_error_status = args.validation_error_status

    if not args.non_interactive:
        print("Govi Testing Engine setup creates qa.yaml only. It does not contact your application.\n")
        environment = environment or _ask("Environment name", "staging")
        api_url = api_url or _ask("API base URL (for example https://staging.example.com)")
        spec = spec or _ask("OpenAPI file path (leave blank to add later)")
        if spec:
            supplied_status = _ask("Status for an invalid request", str(validation_error_status or 400))
            try:
                validation_error_status = int(supplied_status)
            except ValueError:
                print("The validation status must be a number such as 400 or 422. Nothing was written.")
                return 1
    else:
        environment = environment or "staging"

    if not api_url:
        print("Provide --api-url, or run without --non-interactive. Nothing was written.")
        return 1
    if not (api_url.startswith("http://") or api_url.startswith("https://")):
        print("--api-url must start with http:// or https://. Nothing was written.")
        return 1
    if spec and validation_error_status is None:
        validation_error_status = 400

    # A local Swagger 2.0 document is a common starting point for established
    # services. Convert it before writing qa.yaml, but leave the source
    # untouched and make the generated contract plainly named for review.
    if spec:
        supplied_spec = Path(spec)
        source_spec = supplied_spec if supplied_spec.is_absolute() else project_dir / supplied_spec
        if source_spec.is_file():
            try:
                import yaml
                from .contract import Swagger2ConversionError, is_swagger2

                source_document = _yaml_file(source_spec, spec=True)
                if is_swagger2(source_document):
                    generated_spec = _swagger2_draft_path(source_spec)
                    _convert_swagger2_file(source_spec, generated_spec, force=args.force)
                    spec = _relative_or_absolute(generated_spec.resolve(), project_dir)
                    print(f"Swagger 2.0 detected. Wrote reviewable OpenAPI 3 draft: {generated_spec}")
                    print("The original Swagger file was not changed.")
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
                print(f"Could not inspect --spec {source_spec}: {exc}. Nothing was written.")
                return 1
            except (Swagger2ConversionError, FileExistsError) as exc:
                print(str(exc))
                return 1

    environment_config: dict[str, str] = {"url": api_url.rstrip("/")}
    config: dict[str, object] = {"environments": {environment: environment_config}}
    if spec:
        config["spec"] = spec
        config["validation_error_status"] = validation_error_status

    project_dir.mkdir(parents=True, exist_ok=True)
    qa_yaml.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    print(f"Created {qa_yaml}")
    print("Next safe steps:")
    print(f"  qa check {project_dir} --environment {environment}")
    print(f"  qa plan {project_dir} --environment {environment}  # inspect the exact checks")
    print(f"  qa run {project_dir} --environment {environment}  # only after reviewing the plan")
    if not spec:
        print("No OpenAPI spec was saved. Add one with --spec, or `qa import-spec` to convert a Swagger 2.0 file.")
    return 0


def _cmd_import_spec(args: argparse.Namespace) -> int:
    """Convert a Swagger 2.0 contract without modifying the source document."""
    import yaml

    from .contract import Swagger2ConversionError

    project_dir = Path(args.project_dir)
    source = Path(args.spec_file)
    if not source.is_absolute():
        source = project_dir / source
    if not source.is_file():
        print(f"Swagger spec not found: {source}")
        return 1
    output = Path(args.out) if args.out else _swagger2_draft_path(source)
    if not output.is_absolute():
        output = project_dir / output
    try:
        report = _convert_swagger2_file(source, output, force=args.force)
    except (Swagger2ConversionError, FileExistsError) as exc:
        print(str(exc))
        return 1

    from .contract import format_conversion_report

    print(f"Converted Swagger 2.0 draft written to {output}")
    print(f"Original left unchanged: {source}")
    print(format_conversion_report(report))
    print(f"Conversion report: {_conversion_report_path(output)}")
    if report.has_blocking:
        print(
            "Operations marked BLOCKING lost semantics the engine needs; their checks stay Blocked "
            "until the contract is fixed or the draft is reviewed and corrected."
        )
    if args.update_qa:
        qa_yaml = project_dir / "qa.yaml"
        if not qa_yaml.is_file():
            print(f"{qa_yaml} not found. Draft created, but qa.yaml was not updated.")
            return 1
        try:
            config = _yaml_file(qa_yaml) or {}
            if not isinstance(config, dict):
                raise yaml.YAMLError("qa.yaml must contain a mapping")
            config["spec"] = _relative_or_absolute(output.resolve(), project_dir)
            qa_yaml.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            print(f"Draft created, but could not update {qa_yaml}: {exc}")
            return 1
        print(f"Updated {qa_yaml} to use the generated OpenAPI 3 draft.")
    else:
        print("Review the generated draft, then add it to qa.yaml as `spec:` or rerun with --update-qa.")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    """Run the safe, beginner-friendly preflight sequence without sending requests."""
    project_dir = Path(args.project_dir)
    if not (project_dir / "qa.yaml").is_file():
        print(f"No qa.yaml found in {project_dir}. Start with: qa init {project_dir}")
        return 1

    print("Govi Testing Engine safe check — no requests will be sent.\n")
    doctor_code = _cmd_doctor(argparse.Namespace(project_dir=str(project_dir)))
    if doctor_code:
        print("\nSetup needs attention. Fix the BLOCKED items above, then run qa check again.")
        return doctor_code

    print("\n--- Configuration ---")
    lint_code = _cmd_lint(argparse.Namespace(project_dir=str(project_dir)))
    if lint_code:
        print("\nConfiguration needs attention. Nothing was sent to the target.")
        return lint_code

    print("\n--- Planned checks ---")
    plan_code = _cmd_plan(
        argparse.Namespace(
            project_dir=str(project_dir),
            environment=args.environment,
            out=args.out,
            lock=False,
            profile=getattr(args, "profile", "observe"),
        )
    )
    if plan_code:
        return plan_code
    print("\nReady to run. Review plan.json, then run: qa run " + str(project_dir))
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    """Check Govi Testing Engine runtime readiness."""
    missing: list[str] = []
    print("Govi Testing Engine setup — checking this installation.\n")
    for package in ("pydantic", "openapi-core", "playwright", "openpyxl", "pyyaml"):
        try:
            print(f"OK: {package} {importlib.metadata.version(package)}")
        except importlib.metadata.PackageNotFoundError:
            missing.append(package)
            print(f"BLOCKED: {package} is not installed")
    if missing:
        print("\nThis Govi Testing Engine installation is incomplete. Re-run the installer, then run `qa setup` again.")
        return 1
    print("\nGovi Testing Engine is ready. Next: `qa connect .` to configure a project, or `qa check .` to validate one.")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    """Locate and explain the latest completed Govi Testing Engine evidence bundle."""
    project_dir = Path(args.project_dir)
    if args.run_dir:
        run_dir = Path(args.run_dir)
    else:
        candidates = [path for path in (project_dir / "runs").glob("*") if (path / "run-manifest.json").is_file()]
        if not candidates:
            print(f"No completed Govi Testing Engine run found in {project_dir / 'runs'}. Run: qa run {project_dir}")
            return 1
        run_dir = max(candidates, key=lambda path: path.stat().st_mtime)
        newer_incomplete = [
            path.name for path in (project_dir / "runs").glob("*")
            if path.is_dir() and not (path / "run-manifest.json").is_file()
            and path.stat().st_mtime > run_dir.stat().st_mtime
        ]
        if newer_incomplete:
            print(f"Note: {len(newer_incomplete)} newer run folder(s) have no run-manifest.json (interrupted?): "
                  + ", ".join(sorted(newer_incomplete)[:3]))
    manifest_path, results_path = run_dir / "run-manifest.json", run_dir / "results.json"
    from .run_bundle import is_run_incomplete
    if is_run_incomplete(run_dir):
        print(f"{run_dir} did not finish (it was interrupted or crashed), so its results are not trustworthy. Re-run: qa run {project_dir}")
        return 1
    if not manifest_path.is_file() or not results_path.is_file():
        print(f"{run_dir} is not a complete Govi Testing Engine evidence bundle.")
        return 1
    from .run_bundle import verify_run_manifest
    verification = verify_run_manifest(run_dir)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        results = json.loads(results_path.read_text(encoding="utf-8")).get("results", [])
    except (OSError, ValueError, AttributeError) as exc:
        # A run killed mid-write (or a hand-edited file) leaves unparseable JSON.
        print(f"{run_dir} has unreadable evidence ({exc}); the run was probably interrupted. Re-run: qa run {project_dir}")
        return 1
    counts = manifest.get("counts") or {}
    reports = sorted(run_dir.glob("*_QA_Report.xlsx"))
    findings_path = run_dir / "findings.json"
    print("Govi Testing Engine report")
    print(f"Run: {run_dir}")
    print("Results: " + (", ".join(f"{status}: {count}" for status, count in sorted(counts.items())) or "no results"))
    if manifest.get("partial_run"):
        print(f"PARTIAL RUN: {manifest['partial_run']}. These results do not cover the full plan.")
    print("Evidence: " + ("verified" if verification.valid else "INVALID — " + "; ".join(verification.messages)))
    if reports:
        print(f"Excel report: {reports[0]}")
    if findings_path.is_file():
        findings_payload = json.loads(findings_path.read_text(encoding="utf-8"))
        print(
            f"Findings: {findings_payload.get('finding_count', 0)} consolidated from "
            f"{findings_payload.get('occurrence_count', 0)} failed occurrences — {findings_path}"
        )
    failures = [result for result in results if result.get("status") in {"Fail", "EngineError"}]
    if failures:
        print("\nNeeds attention:")
        for result in failures[:5]:
            cause = result.get("cause") or "needs review"
            expect = (result.get("metadata") or {}).get("expect") or {}
            if result.get("expected_status") is not None:
                expected = str(result["expected_status"])
            elif "status_range" in expect:
                expected = f"{expect['status_range'][0]}-{expect['status_range'][1]}"
            elif "status" in expect:
                expected = str(expect["status"])
            else:
                expected = "reviewed expectation"
            print(f"  - {result.get('test_id')} [{cause}]: expected {expected}, got {result.get('actual_status')} — {result.get('error') or 'unexpected result'}")
        return 1
    blocked = [result for result in results if result.get("status") == "Blocked"]
    if blocked:
        print(f"\n{len(blocked)} check(s) were blocked (missing test data, configuration, or the --read-only policy); they are not application failures, but they did not Pass.")
        return 1
    return 0 if verification.valid else 1


def _cmd_compare(args: argparse.Namespace) -> int:
    from collections import Counter

    from .compare import CompareError, compare_runs

    try:
        comparison = compare_runs(Path(args.older_run), Path(args.newer_run))
    except (CompareError, OSError) as exc:
        print(f"BLOCKED: {exc}")
        return 1
    print("Bundle comparison (verified evidence)")
    print("Drift: " + ", ".join(f"{key}={value}" for key, value in comparison.drift.items()))
    if not comparison.regression_confidence:
        print("Regression confidence: unverified; changed or unknown inputs need review.")
    counts = Counter(item.category for item in comparison.transitions)
    print("Transitions: " + (", ".join(f"{key}={counts[key]}" for key in sorted(counts)) or "none"))
    for item in comparison.transitions:
        if item.category != "stable_pass":
            print(f"  {item.test_id}: {item.older or 'absent'} -> {item.newer or 'absent'} ({item.category})")
    return 0


def _cmd_lint(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir)
    try:
        project = load_qa_project(project_dir, allow_unresolved_secrets=True)
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1

    ignored = is_gitignored(project_dir)
    if ignored is False:
        print(
            f"WARNING: {LOCAL_SECRETS_FILENAME} exists but isn't covered by .gitignore -- "
            f"it holds real credentials in plaintext. Add it to .gitignore before committing anything."
        )

    n_ops = len(project.contract.operations)
    n_cases = sum(len(v) for v in project.cases.by_file.values())
    print(f"OK: {n_ops} operations, {n_cases} cases declared")

    # G13 (auth enforcement) only generates tests for an operation whose spec
    # declares a security requirement -- an operation the spec is simply
    # silent about gets zero auth-enforcement tests, with nothing else in
    # this engine ever mentioning that gap (the Coverage Gate is satisfied by
    # G1's happy-path test alone). Informational only, like the plan-lock
    # drift line below -- not every operation needs auth, so this is never a
    # hard failure, only visibility into what G13 did and didn't cover.
    no_auth = [op.operation_id for op in project.contract.operations if not op.auth_headers]
    if no_auth and len(no_auth) < n_ops:
        names = ", ".join(sorted(no_auth)[:10]) + (", ..." if len(no_auth) > 10 else "")
        print(
            f"NOTE: {len(no_auth)}/{n_ops} operation(s) have no declared security requirement in the spec, "
            f"so G13 generated no auth-enforcement tests for them: {names}. "
            f"If any of these actually require auth, add a declared case or a securityScheme to the spec."
        )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Check local prerequisites before a project run."""
    project_dir = Path(args.project_dir)
    failures = 0
    qa_yaml = project_dir / "qa.yaml"

    def report(label: str, ok: bool, detail: str) -> None:
        nonlocal failures
        print(f"{'OK' if ok else 'BLOCKED'}: {label} -- {detail}")
        if not ok:
            failures += 1

    report("Python", sys.version_info >= (3, 11), f"{sys.version.split()[0]} (requires >=3.11)")
    for package in ("pydantic", "openapi-core", "playwright", "openpyxl"):
        try:
            report(package, True, importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            report(package, False, "not installed")

    if qa_yaml.is_file():
        try:
            # Doctor validates install/configuration readiness. Runtime
            # credentials are deliberately not a prerequisite here, just as
            # they are not for qa lint or qa plan.
            project = load_qa_project(project_dir, allow_unresolved_secrets=True)
            report("Project configuration", True, str(qa_yaml))
            from .integrations import command_available

            for integration in project.qa_config.integrations:
                executable = integration.command[0]
                available = command_available(executable, project.project_dir)
                required = "required" if integration.required else "optional"
                report(
                    f"Integration {integration.name}",
                    available or not integration.required,
                    f"{executable} ({required}; {'available' if available else 'not installed'})",
                )
        except ConfigValidationError as exc:
            report("Project configuration", False, "; ".join(str(e) for e in exc.errors[:3]))
    else:
        report("Project configuration", False, f"missing {qa_yaml}")

    if failures:
        print(f"Doctor found {failures} blocking issue(s).")
        return 1
    print("Doctor found no blocking issues.")
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    from .plan import (
        CoverageGapError,
        build_operation_coverage,
        build_plan,
        diff_plan,
        find_coverage_guidance,
        LockfileError,
        load_lock,
        lock_path,
        write_lock,
        write_operation_coverage,
        write_plan_json,
    )

    project_dir = Path(args.project_dir)
    try:
        project = load_qa_project(project_dir, allow_unresolved_secrets=True)
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1

    profile = getattr(args, "profile", "observe")
    if profile != "observe" and getattr(args, "lock", False):
        print(f"--lock accepts only the default observe profile; a {profile} plan blocks checks by design and must not become the baseline.")
        return 1
    try:
        plan = build_plan(project, args.environment, profile=profile)
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1
    except QADataError as exc:
        print(str(exc))
        return 1
    except CoverageGapError as exc:
        print(str(exc))
        return 1
    out_path = Path(args.out) if args.out else project_dir / "plan.json"
    write_plan_json(plan, out_path, project.secret_values)
    coverage_path = out_path.with_name("coverage.json")
    operation_coverage = build_operation_coverage(
        plan, project.contract, project.qa_config.coverage_exceptions,
    )
    write_operation_coverage(operation_coverage, coverage_path)

    counts = plan.counts()
    print(
        f"{len(plan.tests)} tests planned: "
        f"{counts.get('happy', 0)} happy, "
        f"{counts.get('boundary', 0)} boundary, "
        f"{counts.get('required_missing', 0)} required-missing, "
        f"{counts.get('invalid_value', 0)} invalid-value, "
        f"{counts.get('cross_tenant', 0)} cross-tenant, "
        f"{counts.get('idempotency', 0)} idempotency, "
        f"{counts.get('partial_failure', 0)} partial-failure, "
        f"{counts.get('doc_example', 0)} doc-example, "
        f"{counts.get('malformed_body', 0)} malformed-body, "
        f"{counts.get('auth_enforcement', 0)} auth-enforcement, "
        f"{counts.get('lifecycle', 0)} lifecycle, "
        f"{counts.get('pagination', 0)} pagination, "
        f"{counts.get('async_job', 0)} async-job, "
        f"{counts.get('rate_limit', 0)} rate-limit, "
        f"{counts.get('collection_invariant', 0)} collection-invariant, "
        f"{counts.get('transition', 0)} transition, "
        f"{counts.get('method_enforcement', 0)} method-enforcement, "
        f"{counts.get('openapi_link', 0)} openapi-link, "
        f"{counts.get('declared_case', 0)} declared-case, "
        f"{counts.get('blocked', 0)} blocked"
    )
    guidance = find_coverage_guidance(project, plan)
    if guidance:
        print(f"Coverage guidance: {len(guidance)} non-blocking suggestion(s)")
        for item in guidance[:10]:
            print(f"  - {item.operation_id} [{item.category}]: {item.reason}")
        if len(guidance) > 10:
            print(f"  - ... and {len(guidance) - 10} more (included in the full-run Excel report)")
    covered_operations = sum(row.executable > 0 for row in operation_coverage)
    blocked_operations = sum(row.blocked > 0 for row in operation_coverage)
    auth_operations = sum(row.auth > 0 for row in operation_coverage)
    negative_operations = sum(row.negative > 0 for row in operation_coverage)
    journey_operations = sum(row.journeys > 0 for row in operation_coverage)
    excluded_operations = sum(row.excluded for row in operation_coverage)
    print(
        "Operation coverage: "
        f"{covered_operations}/{len(operation_coverage)} executable, "
        f"{blocked_operations} with blocked checks, "
        f"{auth_operations} auth, {negative_operations} negative, "
        f"{journey_operations} journey, {excluded_operations} intentionally excluded"
    )
    print(f"coverage details written to {coverage_path}")
    print(f"plan written to {out_path}")

    quick_fix_ops: dict[str, str] = {}
    needs_decision_ops: dict[str, str] = {}
    for test in plan.tests:
        if not test.blocked:
            continue
        category = test.metadata.get("blocked_category")
        if category == "quick_fix" and test.operation_id not in quick_fix_ops:
            quick_fix_ops[test.operation_id] = "add a literal value in cases/*.yaml"
        elif category == "needs_decision" and test.operation_id not in needs_decision_ops:
            needs_decision_ops[test.operation_id] = test.blocked_reason or "needs a reviewed decision"
    if quick_fix_ops:
        print(f"\nQuick wins available ({len(quick_fix_ops)}):")
        for operation_id, hint in quick_fix_ops.items():
            print(f"  - {operation_id}: {hint}")
    if needs_decision_ops:
        print(f"\nNeeds a decision ({len(needs_decision_ops)}):")
        for operation_id, reason in needs_decision_ops.items():
            print(f"  - {operation_id}: {reason}")

    lock_file = lock_path(project_dir)
    try:
        locked = load_lock(lock_file)
    except LockfileError as exc:
        if not args.lock:
            print(str(exc))
            return 1
        print(f"Warning: {exc} It will be replaced.")
        locked = None
    diff = diff_plan(plan, locked, project.secret_values) if profile == "observe" else None
    if profile != "observe":
        print(f"profile: {profile} -- plan.lock.json is not compared; it describes the observe plan")
    elif diff is None:
        print(f"no {lock_file.name} yet -- run `qa plan --lock` to set the current plan as the accepted baseline")
    else:
        print(diff.summary_line())
        if diff.has_drift:
            for line in diff.detail_lines():
                print(line)

    if args.lock:
        write_lock(plan, lock_file, project.secret_values)
        print(f"{lock_file.name} updated -- this plan is now the accepted baseline")

    return 0


def _findings_summary_text(results_path: Path, counts: dict[str, int]) -> str:
    """The findings-first console block, or "" when there is nothing to cluster."""
    from .findings import consolidate_findings, format_findings_summary

    try:
        payload = json.loads(Path(results_path).read_text(encoding="utf-8"))
        findings = consolidate_findings(payload)
    except (OSError, ValueError, TypeError):
        return ""
    if not findings:
        return ""
    return format_findings_summary(findings, counts)


def _write_exposure_banner(plan_path: Path) -> str | None:
    """One-line banner for the absence (or partial exercise) of write coverage.

    The earlier petstore3 live run showed 0% of write operations exercised,
    but that was only visible to someone who went and read `preview-run`'s
    output or plan.json directly -- the final `qa run` summary said nothing
    about it. This makes the gap loud instead of merely inferable.

    Reuses the mutation-safety gate's own verdict rather than re-deriving
    read/write classification: `_enforce_mutation_safety` (plan/assembler.py)
    stamps `metadata["mutation_policy"]` onto every test whose underlying
    request is a write (POST/PUT/PATCH/DELETE or a mutating probe), whether
    or not it ended up allowed. `test["blocked"]` then says whether that
    particular write actually ran.
    """
    try:
        tests = json.loads(Path(plan_path).read_text(encoding="utf-8")).get("tests", [])
    except (OSError, ValueError, TypeError):
        return None
    write_ops: set[str] = set()
    exercised_ops: set[str] = set()
    for test in tests:
        if not isinstance(test, dict):
            continue
        if "mutation_policy" not in (test.get("metadata") or {}):
            continue
        operation_id = test.get("operation_id")
        if not operation_id:
            continue
        write_ops.add(operation_id)
        if not test.get("blocked"):
            exercised_ops.add(operation_id)
    total = len(write_ops)
    if total == 0:
        # A read-only API has nothing to flag -- this is not a gap.
        return None
    exercised = len(exercised_ops)
    if exercised == 0:
        return (
            f"0% of write operations exercised -- {total} operation(s) require --approve-writes "
            "and a reviewed cleanup policy. Run `qa preview-run` to review them."
        )
    if exercised < total:
        remaining = total - exercised
        return (
            f"{exercised} of {total} write operations exercised -- {remaining} still require "
            "--approve-writes and a reviewed cleanup policy. Run `qa preview-run` to review them."
        )
    # Every write operation ran: no gap to report.
    return None


def _cmd_run(args: argparse.Namespace) -> int:
    from .orchestrate import NoResultsError, qa_run_full
    from .plan import CoverageGapError, LockfileError

    project_dir = Path(args.project_dir)
    if getattr(args, "workers", None) is not None and args.workers < 1:
        print("--workers must be 1 or more")
        return 1
    pytest_args: list[str] = []
    if getattr(args, "k", None):
        pytest_args += ["-k", args.k]
    if getattr(args, "junit_xml", None):
        pytest_args += [f"--junitxml={args.junit_xml}"]
    if not getattr(args, "verbose", False):
        pytest_args += ["--tb=no"]
    pytest_args = pytest_args or None
    consent_first_project = (project_dir / _ONBOARDED_PROJECT_MARKER).is_file()
    if consent_first_project and not getattr(args, "read_only", False) and not getattr(args, "approve_writes", False):
        try:
            approval_project = load_qa_project(project_dir, allow_unresolved_secrets=True)
            preview, _ = _preview_from_project(approval_project, getattr(args, "environment", None))
        except (ConfigValidationError, QADataError, ValueError) as exc:
            print(str(exc))
            return 1
        if preview.requires_write_approval:
            print("This plan includes writes. Run `qa preview-run` to review reads, writes, resources and cleanup, then rerun with --approve-writes.")
            return 1
    try:
        result = qa_run_full(
            project_dir,
            environment=getattr(args, "environment", None),
            pytest_args=pytest_args,
            workers=getattr(args, "workers", None),
            read_only=getattr(args, "read_only", False),
            profile=getattr(args, "profile", "observe"),
        )
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1
    except QADataError as exc:
        print(str(exc))
        return 1
    except (CoverageGapError, NoResultsError, LockfileError) as exc:
        print(str(exc))
        return 1

    summary = ", ".join(f"{k}: {v}" for k, v in sorted(result.counts.items()))
    if getattr(args, "k", None):
        print("Filtered run: the full-contract coverage gate was not applied; this report contains only selected checks.")
    findings_text = _findings_summary_text(result.results_path, result.counts)
    if findings_text:
        # Findings first: a person should not have to read pytest rows to
        # learn what is wrong. Raw counts follow inside the same block.
        print(findings_text)
        print(f"Report: {result.report_path}")
    else:
        print(f"{summary or 'no tests executed'} -- report: {result.report_path}")
    print(f"Run bundle manifest: {result.manifest_path}")
    if result.release_decision_path and result.release_decision_path.is_file():
        try:
            decision = json.loads(result.release_decision_path.read_text(encoding="utf-8"))
            print(f"Release decision: {decision.get('headline', 'see release-decision.json')} ({result.release_decision_path})")
        except (OSError, ValueError):
            print(f"Release decision: {result.release_decision_path}")
    write_banner = _write_exposure_banner(result.plan_path)
    if write_banner:
        print(write_banner)
    print("Next: `qa open` to view the report, `qa report` to explain this run.")
    integrity = getattr(result, "integrity", None)
    if integrity is not None and not integrity.passed:
        print()
        print("RESOURCE INTEGRITY FAILED -- this run may have left records behind:")
        for problem in integrity.problems[:10]:
            print(f"  - {problem}")
        if len(integrity.problems) > 10:
            print(f"  - ... and {len(integrity.problems) - 10} more (see resource-integrity.json)")
        if result.cleanup_manifest_path:
            print(f"Still to remove: {result.cleanup_manifest_path}")
            print(f"Preview the removal with: qa cleanup {result.run_dir}")
    # A read-only plan blocks every write by design, so comparing it with the
    # lock of the normal plan would report drift that is not a contract change.
    default_plan = not getattr(args, "read_only", False) and getattr(args, "profile", "observe") == "observe"
    if result.plan_diff is not None and result.plan_diff.has_drift and default_plan:
        print(f"NOTE: {result.plan_diff.summary_line()} -- run `qa plan` for details")
    not_passed = sum(n for status, n in result.counts.items() if status != "Pass")
    if result.pytest_exit_code == 0 and not_passed:
        # Documented contract: exit 0 only when every check Passed. Blocked /
        # not-executed checks are unverified, so CI must not read them as green.
        print(f"{not_passed} check(s) did not Pass (see the summary above) -- exit code 1.")
        return 1
    return result.pytest_exit_code


def _cmd_verify_run(args: argparse.Namespace) -> int:
    """Verify the evidence files declared by a completed run manifest."""
    from .run_bundle import verify_run_manifest

    result = verify_run_manifest(Path(args.run_dir))
    if result.valid:
        print(f"OK: {result.messages[0]}")
        return 0
    for message in result.messages:
        print(f"BLOCKED: {message}")
    return 1


def _cmd_export_allure(args: argparse.Namespace) -> int:
    from .allure_export import export_allure
    try:
        count = export_allure(Path(args.run_dir), Path(args.out))
    except (ValueError, OSError, KeyError) as exc:
        print(f"BLOCKED: {exc}")
        return 1
    print(f"Exported {count} result(s) to {args.out}")
    return 0


def _cmd_describe(args: argparse.Namespace) -> int:
    import yaml

    from .contract import SpecLoadError, load_contract
    from .describe import format_operation_detail, format_operation_list

    target = Path(args.project_dir_or_spec)
    if target.is_dir():
        qa_yaml_path = target / "qa.yaml"
        if not qa_yaml_path.is_file():
            print(
                f"{target} has no qa.yaml, and isn't a spec file itself. Pass either a "
                f"QA project directory (with a qa.yaml) or a path straight to an openapi.json."
            )
            return 1
        try:
            raw = _yaml_file(qa_yaml_path) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            print(f"Could not read {qa_yaml_path}: {exc}")
            return 1
        spec_rel = raw.get("spec") if isinstance(raw, dict) else None
        if not spec_rel:
            print(f"{qa_yaml_path} has no `spec:` entry.")
            return 1
        spec_path = target / spec_rel
    else:
        spec_path = target

    try:
        contract = load_contract(spec_path)
    except SpecLoadError as exc:
        print(str(exc))
        return 1

    if args.operation_id:
        try:
            print(format_operation_detail(contract, args.operation_id))
        except KeyError as exc:
            # str(KeyError) is the repr, i.e. the sentence wrapped in quotes.
            print(exc.args[0] if exc.args else exc)
            return 1
    else:
        print(format_operation_list(contract))
    return 0


def _cmd_review_fixtures(args: argparse.Namespace) -> int:
    """Preview proposed create/read/cleanup/lifecycle resources; write one only on explicit acceptance."""
    from .config import ConfigValidationError
    from .fixture_review import accept_proposals, review_fixtures

    project_dir = Path(args.project_dir)
    try:
        if args.accept:
            with advisory_lock(project_dir / ".vqa.lock", purpose="accepting fixture proposals"):
                result = accept_proposals(project_dir, args.accept, dry_run=not args.yes)
            for name, reason in result.refused.items():
                print(f"REFUSED {name}: {reason}")
            if result.error:
                print(result.error)
            if result.diff:
                print(result.diff)
            if not result.ok:
                print("Nothing was written.")
                return 1
            if result.wrote:
                if result.backup:
                    print(f"Previous resources.yaml saved as {result.backup}")
                print(f"resources.yaml updated with: {', '.join(result.accepted)}")
                print("Run `qa lint` and `qa plan`, then review the mutating requests before `qa run`.")
            else:
                print("Dry run -- nothing was written. Re-run with --yes to activate the reviewed entries above.")
            return 0
        review = review_fixtures(project_dir, environment=args.environment)
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1
    except (OSError, ValueError) as exc:
        print(f"Could not review fixtures: {exc}")
        return 1
    print(json.dumps(review.to_json_dict(), indent=2, sort_keys=True) if args.json else review.render())
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    """Remove ONLY the records a failed run listed in cleanup-required.json."""
    from .cleanup import retry_cleanup
    from .config import ConfigValidationError

    run_dir = Path(args.run_dir)
    project_dir = Path(args.project_dir) if args.project_dir else run_dir.resolve().parent.parent
    try:
        with advisory_lock(project_dir / ".vqa.lock", purpose="cleanup"):
            report = retry_cleanup(
                run_dir, project_dir, environment=args.environment, dry_run=not args.yes,
                allow_environment_mismatch=args.allow_environment_mismatch,
            )
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1
    except (OSError, ValueError) as exc:
        print(f"Could not clean up: {exc}")
        return 1
    print(report.render())
    if report.dry_run and report.ok and report.actions:
        print("Dry run -- nothing was deleted. Re-run with --yes to delete exactly the records listed above.")
    return 0 if report.ok else 1


def _fixture_tier_summary(proposals) -> str:
    by_tier: dict[str, int] = {}
    for proposal in proposals:
        by_tier[proposal.tier] = by_tier.get(proposal.tier, 0) + 1
    return ", ".join(
        f"{count} {label}"
        for label, count in (
            ("standard (server-confirmed)", by_tier.get("standard", 0)),
            ("GOVI-generated-id", by_tier.get("vqa_generated_id", 0)),
            ("UNREVIEWED/low-confidence", by_tier.get("unreviewed_low_confidence", 0)),
        )
        if count
    )


def _cmd_suggest_fixtures(args: argparse.Namespace) -> int:
    """Write an offline review draft; never touch active resources.yaml."""
    import yaml

    from .contract import SpecLoadError, load_contract
    from .plan.fixture_proposals import render_fixture_draft, suggest_fixtures_report

    target = Path(args.project_dir_or_spec)
    if target.is_dir():
        qa_path = target / "qa.yaml"
        try:
            qa_data = _yaml_file(qa_path) or {}
            spec_name = qa_data.get("spec")
            if not isinstance(spec_name, str) or not spec_name:
                raise ValueError("qa.yaml needs a `spec:` file path")
            spec_path = target / spec_name
        except (OSError, yaml.YAMLError, ValueError) as exc:
            print(f"Could not read {qa_path}: {exc}")
            return 1
        out_path = Path(args.out) if args.out else target / "resources.proposed.yaml"
    else:
        spec_path = target
        out_path = Path(args.out) if args.out else target.parent / "resources.proposed.yaml"

    try:
        report = suggest_fixtures_report(load_contract(spec_path))
    except (SpecLoadError, OSError, ValueError) as exc:
        print(f"Could not inspect contract: {exc}")
        return 1
    proposals = report.proposals
    if not proposals:
        print("No high-confidence create-to-read links found; no draft written.")
        if report.rejections:
            print(f"{len(report.rejections)} candidate create-to-read link(s) were considered and rejected:")
            for rejection in report.rejections:
                where = rejection.read_operation
                if rejection.create_operation:
                    where = f"{rejection.create_operation} -> {where}"
                print(f"  - {where}: {rejection.reason}")
        else:
            print("No GET operation with a single required path id matched exactly one POST on its collection path.")
        return 0
    try:
        # Exclusive creation prevents accidental replacement of existing proposals.
        with out_path.open("x", encoding="utf-8") as draft:
            draft.write(render_fixture_draft(proposals))
    except OSError as exc:
        print(f"Could not create {out_path}: {exc}")
        return 1
    tier_summary = _fixture_tier_summary(proposals)
    print(f"Wrote {len(proposals)} offline fixture proposal(s) to {out_path} ({tier_summary})")
    if report.rejections:
        print(f"{len(report.rejections)} candidate create-to-read link(s) could not be drafted at all:")
        for rejection in report.rejections:
            where = rejection.read_operation
            if rejection.create_operation:
                where = f"{rejection.create_operation} -> {where}"
            print(f"  - {where}: {rejection.reason}")
    print(
        "Review create inputs and cleanup, then copy approved entries into resources.yaml. "
        "GOVI-generated-id entries go through the same review gate as any other proposal (see the "
        "warning in the file). UNREVIEWED/low-confidence entries are additionally REFUSED by "
        "`qa review-fixtures --accept` until a human edits/confirms them."
    )
    return 0


def _cmd_suggest_async_jobs(args: argparse.Namespace) -> int:
    """Write an offline review draft; never touch active qa.yaml."""
    import yaml

    from .contract import SpecLoadError, load_contract
    from .plan.async_job_proposals import render_async_jobs_draft, suggest_async_jobs_report

    target = Path(args.project_dir_or_spec)
    if target.is_dir():
        qa_path = target / "qa.yaml"
        try:
            qa_data = _yaml_file(qa_path) or {}
            spec_name = qa_data.get("spec")
            if not isinstance(spec_name, str) or not spec_name:
                raise ValueError("qa.yaml needs a `spec:` file path")
            spec_path = target / spec_name
        except (OSError, yaml.YAMLError, ValueError) as exc:
            print(f"Could not read {qa_path}: {exc}")
            return 1
        out_path = Path(args.out) if args.out else target / "async_jobs.proposed.yaml"
    else:
        spec_path = target
        out_path = Path(args.out) if args.out else target.parent / "async_jobs.proposed.yaml"

    try:
        report = suggest_async_jobs_report(load_contract(spec_path))
    except (SpecLoadError, OSError, ValueError) as exc:
        print(f"Could not inspect contract: {exc}")
        return 1
    proposals = report.proposals
    if not proposals:
        print("No submit+poll operation pairs found with enough evidence to propose; no draft written.")
        if report.rejections:
            print(f"{len(report.rejections)} candidate start operation(s) were considered and rejected:")
            for rejection in report.rejections:
                print(f"  - {rejection.start_operation}: {rejection.reason}")
        else:
            print("No POST/PUT operation declares a 201/202 success response.")
        return 0
    try:
        # Exclusive creation prevents accidental replacement of existing proposals.
        with out_path.open("x", encoding="utf-8") as draft:
            draft.write(render_async_jobs_draft(proposals))
    except OSError as exc:
        print(f"Could not create {out_path}: {exc}")
        return 1
    print(f"Wrote {len(proposals)} offline async-job proposal(s) to {out_path}")
    if report.rejections:
        print(f"{len(report.rejections)} candidate start operation(s) could not be drafted at all:")
        for rejection in report.rejections:
            print(f"  - {rejection.start_operation}: {rejection.reason}")
    print(
        "Review job_id_path/status_path against a real response, fill in the real "
        "success_statuses/failure_statuses (never guessed -- see the TODO placeholder), "
        "then copy approved entries into qa.yaml's `async_jobs:` list."
    )
    return 0


def _draft_setup_fallback_note() -> None:
    print(
        "The deterministic equivalent is still available without AI: "
        "`qa new <spec>` then `qa suggest-fixtures <dir>`."
    )


def _write_draft_setup_resources(directory: Path, draft, *, force: bool) -> "Path | None":
    """Write resources.proposed.yaml: the same offline draft `qa
    suggest-fixtures` would write, plus (when present) an AI-DRAFTED section
    and a still-unresolved record. Never touches resources.yaml. Returns
    None (and writes nothing) when there is truly nothing to show."""
    from .plan.fixture_proposals import render_fixture_draft

    from .draft.resources import render_ai_fixture_section, render_still_unresolved

    if not draft.deterministic_proposals and not draft.ai_resolved:
        return None
    text = render_fixture_draft(draft.deterministic_proposals) if draft.deterministic_proposals else (
        "# Govi Testing Engine offline fixture proposal. This file is never loaded automatically.\n"
        "# The deterministic pass found no proposal at all for this contract; see the AI-DRAFTED\n"
        "# section below for what a model could still attempt from the rejected candidates.\n"
    )
    text += render_ai_fixture_section(draft)
    text += render_still_unresolved(draft)
    out_path = directory / "resources.proposed.yaml"
    mode = "w" if force else "x"
    try:
        with out_path.open(mode, encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        print(f"{out_path} already exists. Use --force to replace it.")
        return None
    return out_path


def _cmd_draft_setup(args: argparse.Namespace) -> int:
    """One-shot AI-assisted project setup: a spec in, a ready-for-human-review
    qa.yaml + resources.proposed.yaml out.

    Reuses, never rebuilds: `quickstart.project_from_spec` for spec loading
    and qa.yaml (exactly `qa new`'s own code path); `plan.fixture_proposals`
    for the deterministic fixture pass (exactly `qa suggest-fixtures`'s own
    code path); `draft.client` for the one model call, including its
    existing cost-estimate-then-consent prompt and secret scrubbing.

    Nothing this command writes is ever active or executable without a
    human explicitly reviewing and promoting it: qa.yaml's auth header is
    always a comment, never a real header, and every AI-resolved fixture is
    additionally tagged `unreviewed_low_confidence`, so `qa review-fixtures
    --accept` refuses it exactly like any other low-confidence proposal --
    the only way one reaches a real resources.yaml is a human copying it
    there by hand, after reading the reasoning.
    """
    from .contract import load_contract
    from .draft import client as draft_client
    from .draft import resources as setup
    from .draft import resources_prompt as setup_prompt
    from .draft.resources_schema import ResourcesDraftResponse
    from .plan.fixture_proposals import suggest_fixtures_report
    from .quickstart import QuickstartError, project_from_spec

    directory = Path(args.dir)
    if (directory / "qa.yaml").exists() and not args.force:
        print(f"{directory / 'qa.yaml'} already exists. Use --force to replace the generated files, or pick another folder with --dir.")
        return 1

    try:
        project = project_from_spec(args.spec, directory, url=args.url, environment=args.environment)
    except QuickstartError as exc:
        print(str(exc))
        return 1

    contract = load_contract(project.spec_path)
    document = json.loads(project.spec_path.read_text(encoding="utf-8"))
    report = suggest_fixtures_report(contract)
    fixture_candidates = setup.collect_fixture_candidates(contract, report)
    auth_requirements = setup.collect_unresolved_auth(contract, document)
    deterministic_header_hints = setup.deterministic_header_hints(contract, document)

    draft = setup.ResourcesDraft(
        deterministic_proposals=report.proposals, deterministic_rejections=report.rejections,
        ai_resolved=[], ai_declined_fixtures=[], ai_resolved_auth=[], ai_declined_auth=[], model=None,
    )
    ai_ran = False

    print(f"Created a Govi Testing Engine project in {directory.resolve()}")
    print(f"  openapi.json   the contract ({project.operations} operations)")
    for note in project.notes:
        print("Note: " + note)

    if fixture_candidates or auth_requirements:
        capped_fixtures, capped_auth, n_fixtures_dropped, n_auth_dropped = setup_prompt.cap_for_one_call(
            fixture_candidates, auth_requirements,
        )
        system = setup_prompt.build_system_prompt()
        user_content = setup_prompt.build_user_content(capped_fixtures, capped_auth, contract)
        print(
            f"\n{len(fixture_candidates)} fixture ambiguity(ies) and {len(auth_requirements)} unresolved "
            "auth requirement(s) the deterministic pass could not settle on its own."
        )
        if n_fixtures_dropped or n_auth_dropped:
            print(
                f"Note: {n_fixtures_dropped} fixture ambiguity(ies) and {n_auth_dropped} auth requirement(s) "
                f"exceed this command's per-call cap ({setup_prompt.MAX_FIXTURE_CANDIDATES_PER_CALL} fixtures / "
                f"{setup_prompt.MAX_AUTH_REQUIREMENTS_PER_CALL} auth) and are not sent to the model this run -- "
                "they will show up under 'still unresolved' below."
            )
        try:
            cost = draft_client.estimate_cost(args.model, system, user_content)
        except draft_client.DraftModelError as exc:
            print(str(exc))
            _draft_setup_fallback_note()
            _finish_draft_setup(directory, project, draft, deterministic_header_hints, force=args.force)
            return 1
        print(f"1 model call ({args.model}): {cost.describe()}")
        if not args.yes:
            answer = input("Proceed? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                print("Not sent. Writing the deterministic-only equivalent instead.")
                _finish_draft_setup(directory, project, draft, deterministic_header_hints, force=args.force)
                return 0
        try:
            response = draft_client.draft(
                args.model, system, user_content, max_tokens=args.max_tokens, output_format=ResourcesDraftResponse,
            )
        except draft_client.DraftModelError as exc:
            print(str(exc))
            _finish_draft_setup(directory, project, draft, deterministic_header_hints, force=args.force)
            return 1
        ai_ran = True
        # A pure audit trail of exactly what the model said, scrubbed the same
        # way everything else is before touching disk -- written before
        # validation so a reviewer can always see the verbatim answer, even
        # one validation declined entirely. Never read back by any qa command.
        ai_response_path = directory / "resources.proposed.ai-response.json"
        write_text_atomic(ai_response_path, setup.dump_raw_response_scrubbed(response))
        print(f"  {ai_response_path.name}   raw model answer, for human audit only (never loaded by any qa command)")
        ai_resolved, ai_declined = setup.validate_fixture_resolutions(contract, fixture_candidates, response)
        ai_resolved_auth, ai_declined_auth = setup.validate_auth_suggestions(auth_requirements, response)
        draft = setup.ResourcesDraft(
            deterministic_proposals=report.proposals, deterministic_rejections=report.rejections,
            ai_resolved=ai_resolved, ai_declined_fixtures=ai_declined,
            ai_resolved_auth=ai_resolved_auth, ai_declined_auth=ai_declined_auth, model=args.model,
        )
    else:
        print("\nNothing needed an AI second opinion: the deterministic pass resolved everything it safely could.")

    _finish_draft_setup(directory, project, draft, deterministic_header_hints, force=args.force)

    if ai_ran:
        print(f"\nAI resolved {len(draft.ai_resolved)} fixture link(s) and {len(draft.ai_resolved_auth)} auth header(s);")
        print(f"{len(draft.ai_declined_fixtures)} fixture ambiguity(ies) and {len(draft.ai_declined_auth)} auth requirement(s) are still unresolved -- see resources.proposed.yaml.")
    return 0


def _finish_draft_setup(directory: Path, project, draft, deterministic_header_hints: list[str], *, force: bool) -> None:
    """Shared tail of `_cmd_draft_setup`: rewrite qa.yaml's auth-header
    comment with whatever is known (deterministic first, then any AI
    suggestion), and write resources.proposed.yaml. Called from every exit
    path so a partial/failed AI step never leaves the project without the
    deterministic equivalent `qa new` + `qa suggest-fixtures` would have
    produced on their own."""
    from . import quickstart

    header_lines = list(deterministic_header_hints)
    seen_headers = {line.split(":", 1)[0].strip().lower() for line in header_lines}
    for item in draft.ai_resolved_auth:
        if item.header_name.lower() in seen_headers:
            continue
        seen_headers.add(item.header_name.lower())
        shape = item.shape_hint.strip()
        header_lines.append(shape if shape.lower().startswith(item.header_name.lower() + ":") else f"{item.header_name}: {shape}")

    if header_lines:
        qa_config = {
            "spec": project.spec_path.name,
            "validation_error_status": project.validation_error_status,
            "environments": {project.environment: {"url": project.base_url}},
            "coverage_exceptions": project.coverage_exceptions,
        }
        qa_yaml_text = quickstart._render_qa_yaml(qa_config, project.environment, project.protected_operations, header_lines)
        write_text_atomic(project.directory / "qa.yaml", qa_yaml_text)

    print(f"  qa.yaml        API address {project.base_url}, environment '{project.environment}'")
    if project.protected_operations:
        print(f"{project.protected_operations} operation(s) need authentication; see the commented header hint(s) in qa.yaml.")

    resources_path = _write_draft_setup_resources(directory, draft, force=force)
    if resources_path is not None:
        tier_summary = _fixture_tier_summary(draft.deterministic_proposals)
        ai_summary = f", {len(draft.ai_resolved)} AI-DRAFTED" if draft.ai_resolved else ""
        print(f"  resources.proposed.yaml   {len(draft.deterministic_proposals)} deterministic proposal(s) ({tier_summary}){ai_summary}")
    else:
        print("  resources.proposed.yaml   not written (nothing to propose yet)")

    print(
        "\nNext: review resources.proposed.yaml by hand -- deterministic proposals can be activated with\n"
        "  qa review-fixtures " + str(directory) + "            (see everything, sends nothing)\n"
        "  qa review-fixtures " + str(directory) + " --accept <names> --yes   (activate only the ones you approve)\n"
        "AI-DRAFTED entries are never --accept-able; copy only what you have verified into resources.yaml by hand.\n"
        "Then: `qa lint` and `qa plan --lock` before any real `qa run`."
    )


def build_parser() -> argparse.ArgumentParser:
    from .plan import PROFILES

    parser = argparse.ArgumentParser(
        prog="qa",
        description="Govi Testing Engine — deterministic API and browser quality checks.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Pilot flow:
  qa init .  →  qa check .  →  qa run .  →  qa verify-run runs/...

Exit codes:
  0    success (for `qa run`: every check Passed)
  1    a check failed or did not Pass (Fail, Blocked, not executed), or the
       command could not do its job (bad config, missing or unverifiable
       files, unreadable input)
  2    usage error (unknown option); for `qa run` also: pytest was interrupted
  3-4  `qa run` only: pytest internal error / pytest usage error
  130  stopped with Ctrl-C

Run `qa quickstart` for the safe first-run sequence, or
`qa <command> --help` for command-specific options.""",
    )
    parser.add_argument("--version", action="version", version=f"Govi Testing Engine {VERSION} (pilot)")
    sub = parser.add_subparsers(dest="command")

    quickstart_p = sub.add_parser("quickstart", help="show the safe pilot first-run sequence")
    quickstart_p.set_defaults(func=_cmd_quickstart)

    init_p = sub.add_parser(
        "init",
        help="ask for your API details and save a starter qa.yaml (no requests sent)",
    )
    init_p.add_argument("project_dir", nargs="?", default=".", help="folder where qa.yaml will be saved")
    init_p.add_argument("--api-url", help="API base URL, for example https://staging.example.com")
    init_p.add_argument("--spec", help="relative or absolute OpenAPI file path")
    init_p.add_argument("--environment", help="environment name to save (default: staging)")
    init_p.add_argument(
        "--validation-error-status",
        type=int,
        help="status returned for an invalid API request (default: 400 when --spec is supplied)",
    )
    init_p.add_argument("--non-interactive", action="store_true", help="require flags instead of asking questions")
    init_p.add_argument("--force", action="store_true", help="replace an existing qa.yaml after review")
    init_p.set_defaults(func=_cmd_init)

    connect_p = sub.add_parser("connect", help="guided project setup; saves details without sending requests")
    connect_p.add_argument("project_dir", nargs="?", default=".", help="folder where qa.yaml will be saved")
    connect_p.add_argument("--api-url", help="API base URL")
    connect_p.add_argument("--spec", help="OpenAPI or Swagger 2.0 file path")
    connect_p.add_argument("--environment", help="environment name to save")
    connect_p.add_argument("--validation-error-status", type=int, help="status for invalid API input")
    connect_p.add_argument("--non-interactive", action="store_true", help="require flags instead of asking questions")
    connect_p.add_argument("--force", action="store_true", help="replace an existing qa.yaml after review")
    connect_p.set_defaults(func=_cmd_init)

    onboard_p = sub.add_parser(
        "onboard",
        help="start from an OpenAPI/Swagger contract (file or URL); creates one guided project",
    )
    onboard_p.add_argument("source", help="OpenAPI/Swagger file or link")
    onboard_p.add_argument("--url", help="the API's address if the contract does not say")
    onboard_p.add_argument("--dir", default="vqa-project", help="project folder to create (default: vqa-project)")
    onboard_p.add_argument("--environment", default="staging", help="environment name to save (default: staging)")
    onboard_p.add_argument("--force", action="store_true", help="replace an existing generated qa.yaml")
    onboard_p.set_defaults(func=_cmd_onboard)

    setup_p = sub.add_parser("setup", help="check this Govi Testing Engine installation's dependencies")
    setup_p.set_defaults(func=_cmd_setup)

    import_spec_p = sub.add_parser(
        "import-spec",
        help="convert a Swagger 2.0 contract into a separate OpenAPI 3 review draft",
    )
    import_spec_p.add_argument("spec_file", help="path to the Swagger 2.0 JSON or YAML file")
    import_spec_p.add_argument("--project-dir", default=".", help="QA project directory (default: current folder)")
    import_spec_p.add_argument("--out", help="generated OpenAPI 3 file (default: alongside the source)")
    import_spec_p.add_argument("--update-qa", action="store_true", help="after conversion, point qa.yaml at the generated draft")
    import_spec_p.add_argument("--force", action="store_true", help="replace an existing generated draft after review")
    import_spec_p.set_defaults(func=_cmd_import_spec)

    check_p = sub.add_parser(
        "check",
        help="safe preflight: doctor + lint + plan (no requests sent)",
    )
    check_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    check_p.add_argument("--environment", help="environment name from qa.yaml (default: first declared)")
    check_p.add_argument("--out", help="where to write plan.json (default: <project_dir>/plan.json)")
    check_p.add_argument("--profile", choices=PROFILES, default="observe", help="observe (default): run every safe check; an expectation that was inferred rather than declared is reported as needs-review, never as a confirmed defect. strict: block checks whose expectation is inferred or unresolved, so only trusted checks run")
    check_p.set_defaults(func=_cmd_check)

    report_p = sub.add_parser("report", help="show the latest verified report and explain its outcome")
    report_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    report_p.add_argument("--run-dir", help="specific completed run folder (default: newest run)")
    report_p.set_defaults(func=_cmd_report)

    compare_p = sub.add_parser("compare", help="compare two verified run bundles by stable test ID")
    compare_p.add_argument("older_run", help="older run directory containing run-manifest.json")
    compare_p.add_argument("newer_run", help="newer run directory containing run-manifest.json")
    compare_p.set_defaults(func=_cmd_compare)

    lint_p = sub.add_parser("lint", help="validate config + spec, no requests sent")
    lint_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    lint_p.set_defaults(func=_cmd_lint)

    doctor_p = sub.add_parser("doctor", help="check local dependencies, browsers, and project readiness")
    doctor_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    doctor_p.set_defaults(func=_cmd_doctor)

    plan_p = sub.add_parser("plan", help="compile and print the test list")
    plan_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    plan_p.add_argument("--environment", help="Environment name from qa.yaml (default: first declared)")
    plan_p.add_argument("--out", help="where to write plan.json (default: <project_dir>/plan.json)")
    plan_p.add_argument(
        "--lock",
        action="store_true",
        help="accept the current plan as the new baseline, writing/updating plan.lock.json",
    )
    plan_p.add_argument("--profile", choices=PROFILES, default="observe", help="observe (default): run every safe check; an expectation that was inferred rather than declared is reported as needs-review, never as a confirmed defect. strict: block checks whose expectation is inferred or unresolved, so only trusted checks run")
    plan_p.set_defaults(func=_cmd_plan)

    run_p = sub.add_parser("run", help="plan + execute + report (the daily command)")
    run_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    run_p.add_argument("--environment", help="Environment name from qa.yaml (default: first declared)")
    run_p.add_argument("-k", help="pytest -k expression to filter which tests run")
    run_p.add_argument(
        "--read-only", "-r", action="store_true",
        help="block every POST, PUT, PATCH, and DELETE request regardless of project configuration",
    )
    run_p.add_argument(
        "--approve-writes", action="store_true",
        help="confirm the writes shown by `qa preview-run`; required before a mutating CLI run",
    )
    run_p.add_argument(
        "--verbose", action="store_true",
        help="show internal pytest tracebacks (default: concise failure summaries)",
    )
    run_p.add_argument(
        "--workers",
        type=int,
        default=None,
        help="run tests across N parallel processes instead of one at a time (default: sequential). "
        "Tests are independent of each other, so this is safe; it multiplies load on the target API, "
        "so start small (e.g. --workers 4) against a real environment.",
    )
    run_p.add_argument(
        "--junit-xml",
        metavar="PATH",
        help="also write a JUnit XML report to PATH -- pytest's own --junitxml, not a new format. "
        "For CI systems that show test results natively (GitHub Actions, GitLab, Jenkins, ...); "
        "the exit code alone (0 = every test Passed) is already enough to just fail the build.",
    )
    run_p.add_argument("--profile", choices=PROFILES, default="observe", help="observe (default): run every safe check; an expectation that was inferred rather than declared is reported as needs-review, never as a confirmed defect. strict: block checks whose expectation is inferred or unresolved, so only trusted checks run")
    run_p.set_defaults(func=_cmd_run)

    preview_p = sub.add_parser("preview-run", help="show planned reads, writes, resources, cleanup and rate risks; sends no requests")
    preview_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    preview_p.add_argument("--environment", help="environment name from qa.yaml (default: first declared)")
    preview_p.add_argument("--out", help="where to write preview-run.json")
    preview_p.set_defaults(func=_cmd_preview_run)

    confidence_p = sub.add_parser("coverage-confidence", help="explain covered, safely testable, blocked, unknown and excluded API operations")
    confidence_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    confidence_p.add_argument("--environment", help="environment name from qa.yaml (default: first declared)")
    confidence_p.add_argument("--out", help="where to write coverage-confidence.json")
    confidence_p.set_defaults(func=_cmd_coverage_confidence)

    verify_run_p = sub.add_parser("verify-run", help="verify a completed run bundle's evidence hashes")
    verify_run_p.add_argument("run_dir", help="run directory containing run-manifest.json")
    verify_run_p.set_defaults(func=_cmd_verify_run)

    allure_p = sub.add_parser("export-allure", help="export a verified run to Allure result files")
    allure_p.add_argument("run_dir")
    allure_p.add_argument("--out", default="allure-results")
    allure_p.set_defaults(func=_cmd_export_allure)

    describe_p = sub.add_parser(
        "describe", help="show an operation's fields, constraints and responses in plain text"
    )
    describe_p.add_argument(
        "project_dir_or_spec",
        nargs="?",
        default=".",
        help="QA project directory (reads qa.yaml's spec) or a direct path to an openapi.json file",
    )
    describe_p.add_argument(
        "operation_id", nargs="?", help="which operation to describe in detail; omit to list all operations"
    )
    describe_p.set_defaults(func=_cmd_describe)

    demo_p = sub.add_parser("demo", help="see Govi Testing Engine find planted bugs in a sample API (no setup, nothing leaves your machine)")
    demo_p.add_argument("--dir", default="vqa-demo", help="where to keep the demo project and report (default: vqa-demo)")
    demo_p.add_argument("--open", action="store_true", help="open the report when done")
    demo_p.set_defaults(func=_cmd_demo)

    try_p = sub.add_parser("try", help="first look at YOUR API from its OpenAPI/Swagger file or link: read-only, no setup")
    try_p.add_argument("spec", help="path or https:// link to an OpenAPI or Swagger file")
    try_p.add_argument("--url", help="the API's address if the contract does not say (e.g. https://api.example.com)")
    try_p.add_argument("--dir", default="vqa-try", help="where to keep the generated project and report (default: vqa-try)")
    try_p.add_argument("--yes", "-y", action="store_true", help="skip the confirmation before contacting a remote API")
    try_p.add_argument("--open", action="store_true", help="open the report when done")
    try_p.set_defaults(func=_cmd_try)

    new_p = sub.add_parser("new", help="create a ready-to-edit project from an OpenAPI/Swagger file or link")
    new_p.add_argument("spec", help="path or https:// link to an OpenAPI or Swagger file")
    new_p.add_argument("--url", help="the API's address if the contract does not say")
    new_p.add_argument("--dir", default=".", help="project folder (default: this folder)")
    new_p.add_argument("--environment", default="default", help="name for the environment in qa.yaml (default: default)")
    new_p.add_argument("--force", action="store_true", help="replace an existing qa.yaml and generated spec")
    new_p.set_defaults(func=_cmd_new)

    open_p = sub.add_parser("open", help="open the latest report")
    open_p.add_argument("--dir", help="project folder to look in (default: here, then vqa-try, then vqa-demo)")
    open_p.add_argument("--findings", action="store_true", help="open the findings summary instead of the Excel report")
    open_p.add_argument("--print", dest="print_only", action="store_true", help="only print the path")
    open_p.set_defaults(func=_cmd_open)

    suggest_p = sub.add_parser(
        "suggest-fixtures", help="propose create-to-read fixtures from a local contract (offline, no writes to API)"
    )
    suggest_p.add_argument("project_dir_or_spec", nargs="?", default=".", help="QA project directory or OpenAPI file")
    suggest_p.add_argument("--out", help="review draft path (default: resources.proposed.yaml beside project/spec)")
    suggest_p.set_defaults(func=_cmd_suggest_fixtures)

    suggest_async_p = sub.add_parser(
        "suggest-async-jobs",
        help="propose submit+poll async_jobs config from a local contract (offline, no writes to API)",
    )
    suggest_async_p.add_argument("project_dir_or_spec", nargs="?", default=".", help="QA project directory or OpenAPI file")
    suggest_async_p.add_argument("--out", help="review draft path (default: async_jobs.proposed.yaml beside project/spec)")
    suggest_async_p.set_defaults(func=_cmd_suggest_async_jobs)

    draft_setup_p = sub.add_parser(
        "draft-setup",
        help="AI-assisted one-shot: qa.yaml + resources.proposed.yaml from a spec, ready for human review",
    )
    draft_setup_p.add_argument("spec", help="path or https:// link to an OpenAPI or Swagger file")
    draft_setup_p.add_argument("--url", help="the API's address if the contract does not say")
    draft_setup_p.add_argument("--dir", default=".", help="project folder (default: this folder)")
    draft_setup_p.add_argument("--environment", default="default", help="name for the environment in qa.yaml (default: default)")
    draft_setup_p.add_argument("--force", action="store_true", help="replace an existing qa.yaml/resources.proposed.yaml")
    draft_setup_p.add_argument("--model", default="claude-opus-5-5", help="model id (default: claude-opus-5-5)")
    draft_setup_p.add_argument("--max-tokens", dest="max_tokens", type=int, default=16000)
    draft_setup_p.add_argument("--yes", action="store_true", help="skip the cost and approval prompt (for scripted/CI use)")
    draft_setup_p.set_defaults(func=_cmd_draft_setup)

    review_p = sub.add_parser(
        "review-fixtures",
        help="preview proposed create/read/cleanup/lifecycle resources; activate only the ones you name",
    )
    review_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    review_p.add_argument("--environment", help="environment name from qa.yaml (default: first declared)")
    review_p.add_argument("--json", action="store_true", help="print the review as JSON")
    review_p.add_argument(
        "--accept", nargs="+", metavar="NAME",
        help="resource name(s) or proposal id(s) to add to resources.yaml (a dry run unless --yes)",
    )
    review_p.add_argument("--yes", action="store_true", help="actually write resources.yaml for --accept")
    review_p.set_defaults(func=_cmd_review_fixtures)

    cleanup_p = sub.add_parser(
        "cleanup",
        help="remove the records a failed run left behind (only those listed in its cleanup-required.json)",
    )
    cleanup_p.add_argument("run_dir", help="the run folder that reported RESOURCE INTEGRITY FAILED")
    cleanup_p.add_argument("--project-dir", help="QA project directory (default: the run folder's project)")
    cleanup_p.add_argument("--environment", help="environment name from qa.yaml (default: the run's environment)")
    cleanup_p.add_argument(
        "--allow-environment-mismatch", action="store_true",
        help="allow cleanup against an environment other than the one the run used",
    )
    cleanup_p.add_argument("--yes", action="store_true", help="actually delete (the default is a dry run)")
    cleanup_p.set_defaults(func=_cmd_cleanup)

    return parser


def _use_utf8_console() -> None:
    """Windows' default console codepage (often cp1252) can't represent
    characters a real spec's tags/descriptions may contain (an em-dash, a
    non-ASCII name, ...) -- printing one raises or silently mangles into a
    replacement glyph. Reconfigure to UTF-8 where possible; harmless no-op
    if the stream doesn't support it (e.g. captured by a test runner)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _use_utf8_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        print(BANNER)
        if Path("qa.yaml").is_file():
            print("This folder is a Govi Testing Engine project. Next: `qa run -r` (read-only) or `qa run`, then `qa open`.")
        return 0
    try:
        return args.func(args)
    except KeyboardInterrupt:
        # 130 = 128 + SIGINT (shell convention). A run folder left behind is
        # reported as incomplete by `qa report` / `qa verify-run`.
        print("\nInterrupted -- stopped before finishing.", file=sys.stderr)
        return 130
    except (AtomicWriteError, LockTimeoutError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except EOFError:
        print(
            f"\nqa {args.command} asked a question but no input was available "
            "(piped or closed stdin). Nothing was written. Run it in a terminal, "
            "or pass the answers as options (see `qa " + args.command + " --help`).",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - last resort: never show a QA engineer a raw traceback
        if os.environ.get("QA_DEBUG"):
            raise
        detail = str(exc).strip() or "no further detail"
        print(
            f"qa {args.command}: unexpected {type(exc).__name__}: {detail}\n"
            "This is probably a Govi Testing Engine bug or an unreadable input file. "
            "Re-run with QA_DEBUG=1 for the full traceback.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
