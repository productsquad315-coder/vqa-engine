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
import sys
from pathlib import Path

from . import recon as recon_module
from .baseline import QADataError
from .config import LOCAL_SECRETS_FILENAME, ConfigValidationError, is_gitignored, load_qa_project

BANNER = """\
VQA -- API QA Engine
Created by Yogalakshmi

Reads a service's OpenAPI spec and a small set of QA-authored YAML files,
and produces a deterministic suite of API tests: auto-generated structural
checks (happy paths, boundaries, missing/invalid fields, idempotency,
cross-tenant isolation, transactional integrity, documented-example
replay) plus your own hand-written business cases. Every response is
validated against the spec, results are written to a standard Excel
report, and the exact same input always produces the exact same test
list -- no randomness anywhere.

Quick start:
  qa lint .        validate your project's config (no requests sent)
  qa plan .        see the full test list before anything runs for real
  qa run .         plan + execute + report -- the daily command
  qa describe .    explore a spec's fields/constraints in plain text

Optional, and the one exception to "no AI, ever": `qa draft` turns a ticket
plus any attached files into a draft UI case for you to review and approve.
Needs `pip install "vqa-engine[draft]"` and an API key; always discloses
cost and asks before spending it. See docs/QA_DRAFT_DESIGN.md.

Run `qa <command> --help` for details on any command, or see
docs/QA_ENGINEER_GUIDE.md for the full walkthrough.\
"""


def _cmd_lint(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir)
    try:
        project = load_qa_project(project_dir)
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
    summary = f"OK: {n_ops} operations, {n_cases} cases declared"
    n_ui_cases = sum(len(v) for v in project.ui_cases.by_file.values())
    n_ui_pages = len(project.qa_config.ui.pages) if project.qa_config.ui else 0
    if n_ui_cases or n_ui_pages:
        summary += f", {n_ui_pages} UI pages, {n_ui_cases} UI cases declared"
    print(summary)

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


def _cmd_plan(args: argparse.Namespace) -> int:
    from .plan import CoverageGapError, build_plan, diff_plan, load_lock, lock_path, write_lock, write_plan_json

    project_dir = Path(args.project_dir)
    try:
        project = load_qa_project(project_dir)
    except ConfigValidationError as exc:
        for error in exc.errors:
            print(str(error))
        return 1

    try:
        plan = build_plan(project, args.environment)
    except QADataError as exc:
        print(str(exc))
        return 1
    except CoverageGapError as exc:
        print(str(exc))
        return 1
    out_path = Path(args.out) if args.out else project_dir / "plan.json"
    write_plan_json(plan, out_path)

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
        f"{counts.get('ui_page', 0)} ui-page, "
        f"{counts.get('ui_case', 0)} ui-case, "
        f"{counts.get('declared_case', 0)} declared-case, "
        f"{counts.get('blocked', 0)} blocked"
    )
    print(f"plan written to {out_path}")

    lock_file = lock_path(project_dir)
    locked = load_lock(lock_file)
    diff = diff_plan(plan, locked)
    if diff is None:
        print(f"no {lock_file.name} yet -- run `qa plan --lock` to set the current plan as the accepted baseline")
    else:
        print(diff.summary_line())
        if diff.has_drift:
            for line in diff.detail_lines():
                print(line)

    if args.lock:
        write_lock(plan, lock_file)
        print(f"{lock_file.name} updated -- this plan is now the accepted baseline")

    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from .orchestrate import qa_run_full
    from .plan import CoverageGapError

    project_dir = Path(args.project_dir)
    pytest_args: list[str] = []
    if args.k:
        pytest_args += ["-k", args.k]
    if args.junit_xml:
        pytest_args += [f"--junitxml={args.junit_xml}"]
    pytest_args = pytest_args or None
    try:
        result = qa_run_full(
            project_dir, environment=args.environment, pytest_args=pytest_args, workers=args.workers
        )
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

    summary = ", ".join(f"{k}: {v}" for k, v in sorted(result.counts.items()))
    print(f"{summary or 'no tests executed'} -- report: {result.report_path}")
    if result.plan_diff is not None and result.plan_diff.has_drift:
        print(f"NOTE: {result.plan_diff.summary_line()} -- run `qa plan` for details")
    return result.pytest_exit_code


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
        raw = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8")) or {}
        spec_rel = raw.get("spec")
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
            print(str(exc))
            return 1
    else:
        print(format_operation_list(contract))
    return 0


def _cmd_import_har(args: argparse.Namespace) -> int:
    from datetime import datetime
    from pathlib import Path as _Path

    import yaml

    from . import har_import
    from .contract import SpecLoadError, load_contract

    har_path = _Path(args.har_file)
    project_dir = _Path(args.project_dir)
    qa_yaml_path = project_dir / "qa.yaml"
    if not qa_yaml_path.is_file():
        print(f"{qa_yaml_path} not found -- qa import-har needs a project with a spec already declared.")
        return 1
    raw = yaml.safe_load(qa_yaml_path.read_text(encoding="utf-8")) or {}
    spec_rel = raw.get("spec")
    if not spec_rel:
        print(f"{qa_yaml_path} has no `spec:` entry -- qa import-har needs an existing OpenAPI spec to match traffic against.")
        return 1
    try:
        contract = load_contract(project_dir / spec_rel)
    except SpecLoadError as exc:
        print(str(exc))
        return 1

    try:
        entries = har_import.load_har_entries(har_path)
    except har_import.HarImportError as exc:
        print(str(exc))
        return 1

    extra_sensitive = raw.get("sensitive_fields") or []
    results = har_import.import_entries(entries, contract, extra_sensitive)

    imported = [r for r in results if r.status == "imported"]
    skipped = [r for r in results if r.status != "imported"]
    print(f"{len(entries)} HAR entries: {len(imported)} imported, {len(skipped)} skipped")
    for r in skipped:
        print(f"  skip  {r.method} {r.path} -- {r.detail}")
    redacted_names = sorted({h for r in imported for h in r.redacted_headers})
    if redacted_names:
        print(f"Redacted header(s), never written to disk: {', '.join(redacted_names)}")
    redacted_fields = sorted({f for r in imported for f in r.redacted_fields})
    if redacted_fields:
        print(f"Redacted query/body field(s), never written to disk: {', '.join(redacted_fields)}")

    if not imported:
        print("Nothing to write.")
        return 0

    out_dir = project_dir / args.out / har_import_folder_name(datetime.now())
    out_dir.mkdir(parents=True, exist_ok=True)
    cases_path = out_dir / "imported.yaml"
    cases_path.write_text(yaml.safe_dump([r.case for r in imported], sort_keys=False), encoding="utf-8")
    print(f"\n{len(imported)} draft case(s) written to {cases_path}")
    print("Review it -- query/path values, whether each case's auth actually works via the environment's own "
          "headers -- then move or copy it into cases/ when it's ready. Nothing here runs until you do.")
    return 0


def har_import_folder_name(when) -> str:
    import getpass

    return f"{when:%Y-%m-%d_%H%M%S}_{getpass.getuser()}"


def _cmd_recon(args: argparse.Namespace) -> int:
    from datetime import datetime
    from pathlib import Path as _Path

    out_dir = _Path(args.project_dir) / args.out / har_import_folder_name(datetime.now())
    print(f"Crawling {args.url} (max_pages={args.max_pages}, max_depth={args.max_depth}, same-origin links only, never clicking/submitting anything)...")
    result = recon_module.crawl(args.url, out_dir, max_pages=args.max_pages, max_depth=args.max_depth)

    for page in result.pages:
        if page.error:
            print(f"  FAILED  {page.url} -- {page.error}")
        else:
            print(f"  ok      {page.url}  ({len(page.forms)} form(s), {len(page.links_found)} link(s), status {page.status})")

    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "REPORT.md"
    report_path.write_text(recon_module.render_report(result), encoding="utf-8")

    print(f"\n{len(result.pages)} page(s) crawled. Report: {report_path}")
    print(f"Review it, then: qa draft \"<what to test>\" --context {out_dir}")
    return 0


def _existing_coverage(project_dir: Path) -> tuple[list[str], list[str]]:
    """Pages and declared-case names already in this project, so `qa draft`
    doesn't propose a duplicate. Lenient on purpose: a missing or invalid
    qa.yaml just means no existing coverage to report, not a draft failure --
    `qa draft` works on a brand-new project with no qa.yaml at all."""
    try:
        project = load_qa_project(project_dir)
    except Exception:
        return [], []
    pages = list(project.qa_config.ui.pages) if project.qa_config.ui else []
    names = [c.name for cases in project.ui_cases.by_file.values() for c in cases]
    return pages, names


def _cmd_draft(args: argparse.Namespace) -> int:
    from datetime import datetime
    from pathlib import Path as _Path

    from .draft import cases as draft_cases
    from .draft import client as draft_client
    from .draft import context as draft_context
    from .draft import output as draft_output
    from .draft import prompt as draft_prompt

    project_dir = _Path(args.project_dir)
    ticket_arg = _Path(args.ticket)
    ticket_text = ticket_arg.read_text(encoding="utf-8") if ticket_arg.is_file() else args.ticket

    context_paths = [_Path(p) for p in (args.context or [])]
    try:
        files = draft_context.collect(context_paths)
    except FileNotFoundError as exc:
        print(str(exc))
        return 1
    for f in files:
        draft_context.read(f)

    print(f"Reading: ticket/description" + (f" ({ticket_arg})" if ticket_arg.is_file() else " (inline text)"))
    for f in files:
        status = f"{f.kind}, {f.size_bytes:,} bytes" if f.readable else f"NOT READ -- {f.error}"
        print(f"  {f.path}  [{status}]")

    pages, case_names = _existing_coverage(project_dir)
    system = draft_prompt.build_system_prompt(draft_prompt.describe_existing_coverage(pages, case_names))
    user_content = draft_prompt.build_user_content(ticket_text, files)

    try:
        cost = draft_client.estimate_cost(args.model, system, user_content)
    except draft_client.DraftModelError as exc:
        print(str(exc))
        return 1
    print(f"\n1 model call ({args.model}): {cost.describe()}")

    if not args.yes:
        answer = input("Proceed? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Not sent.")
            return 0

    try:
        response = draft_client.draft(args.model, system, user_content, max_tokens=args.max_tokens)
    except draft_client.DraftModelError as exc:
        print(str(exc))
        return 1

    valid_cases, rejected_cases = draft_cases.validate_cases(response)
    draft_dir = project_dir / args.out / draft_output.draft_folder_name(datetime.now())
    run = draft_output.DraftRun(
        draft_dir=draft_dir,
        response=response,
        valid_cases=valid_cases,
        rejected_cases=rejected_cases,
        files_read=files,
        model=args.model,
    )
    plan_path = draft_output.write_plan(run)

    print(f"\nInput tier: {response.tier} -- {response.tier_reason}")
    print(f"{len(response.scenarios)} scenario(s), {len(valid_cases)} case(s) valid, {len(rejected_cases)} rejected")
    print(f"plan written to {plan_path}")

    if response.blocking_questions:
        print("\nBLOCKING -- nothing drafted until these are answered:")
        for q in response.blocking_questions:
            print(f"  - {q}")
        return 0

    if not valid_cases:
        print("\nNo valid cases to draft (see PLAN.md for what was rejected and why).")
        return 0

    if not args.yes:
        answer = input(f"\nApprove and write {len(valid_cases)} case(s) to {draft_dir / 'ui_cases'}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Not written. Plan is still at " + str(plan_path))
            return 0

    cases_path = draft_output.write_cases(run)
    print(f"cases written to {cases_path}")
    print(f"Review it, then: qa draft promote {draft_dir}")
    return 0


def _cmd_draft_promote(args: argparse.Namespace) -> int:
    from pathlib import Path as _Path

    from .draft import output as draft_output

    draft_dir = _Path(args.draft_dir)
    into = _Path(args.into) if args.into else _Path(args.project_dir) / "ui_cases"
    try:
        written = draft_output.promote(draft_dir, into, force=args.force)
    except (FileNotFoundError, FileExistsError) as exc:
        print(str(exc))
        return 1
    for path in written:
        print(f"promoted to {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qa", description="VQA -- API QA engine")
    sub = parser.add_subparsers(dest="command")

    lint_p = sub.add_parser("lint", help="validate config + spec, no requests sent")
    lint_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    lint_p.set_defaults(func=_cmd_lint)

    plan_p = sub.add_parser("plan", help="compile and print the test list")
    plan_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    plan_p.add_argument("--environment", help="Environment name from qa.yaml (default: first declared)")
    plan_p.add_argument("--out", help="where to write plan.json (default: <project_dir>/plan.json)")
    plan_p.add_argument(
        "--lock",
        action="store_true",
        help="accept the current plan as the new baseline, writing/updating plan.lock.json",
    )
    plan_p.set_defaults(func=_cmd_plan)

    run_p = sub.add_parser("run", help="plan + execute + report (the daily command)")
    run_p.add_argument("project_dir", nargs="?", default=".", help="QA project directory")
    run_p.add_argument("--environment", help="Environment name from qa.yaml (default: first declared)")
    run_p.add_argument("-k", help="pytest -k expression to filter which tests run")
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
    run_p.set_defaults(func=_cmd_run)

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

    draft_p = sub.add_parser(
        "draft",
        help="AI-assisted: draft a UI case from a ticket + any attached context (calls a model; asks before it does)",
    )
    draft_p.add_argument("ticket", help="inline text, or a path to a ticket/PRD/description file")
    draft_p.add_argument(
        "--context",
        action="append",
        default=[],
        help="a file or directory to read as context (PRD, screenshot, sample data, ...). Repeatable.",
    )
    draft_p.add_argument("--project-dir", dest="project_dir", default=".", help="QA project directory")
    draft_p.add_argument("--model", default="claude-opus-5-5", help="model id (default: claude-opus-5-5)")
    draft_p.add_argument("--max-tokens", dest="max_tokens", type=int, default=16000)
    draft_p.add_argument("--out", default="drafts", help="where draft runs are written, relative to project_dir (default: drafts)")
    draft_p.add_argument(
        "--yes", action="store_true", help="skip the cost and approval prompts (for scripted/CI use)"
    )
    draft_p.set_defaults(func=_cmd_draft)

    draft_promote_p = sub.add_parser(
        "draft-promote", help="copy a reviewed draft's case file into the project's real ui_cases/"
    )
    draft_promote_p.add_argument("draft_dir", help="the draft folder (e.g. drafts/2026-10-05_091500_alex)")
    draft_promote_p.add_argument("--project-dir", dest="project_dir", default=".", help="QA project directory")
    draft_promote_p.add_argument("--into", help="destination directory (default: <project_dir>/ui_cases)")
    draft_promote_p.add_argument("--force", action="store_true", help="overwrite if the destination file already exists")
    draft_promote_p.set_defaults(func=_cmd_draft_promote)

    import_har_p = sub.add_parser(
        "import-har",
        help="deterministic: turn a recorded HAR file into draft cases/*.yaml (no AI, no network call)",
    )
    import_har_p.add_argument("har_file", help="path to a .har file (exported from browser DevTools, Postman, a proxy, ...)")
    import_har_p.add_argument("--project-dir", dest="project_dir", default=".", help="QA project directory")
    import_har_p.add_argument("--out", default="imports", help="where imported runs are written, relative to project_dir (default: imports)")
    import_har_p.set_defaults(func=_cmd_import_har)

    recon_p = sub.add_parser(
        "recon",
        help="deterministic: crawl a live app (links only, same-origin) and write a report qa draft can read as context",
    )
    recon_p.add_argument("url", help="the page to start from")
    recon_p.add_argument("--project-dir", dest="project_dir", default=".", help="where to write the recon/ folder")
    recon_p.add_argument("--out", default="recon", help="where recon runs are written, relative to project_dir (default: recon)")
    recon_p.add_argument("--max-pages", dest="max_pages", type=int, default=recon_module.DEFAULT_MAX_PAGES)
    recon_p.add_argument("--max-depth", dest="max_depth", type=int, default=recon_module.DEFAULT_MAX_DEPTH)
    recon_p.set_defaults(func=_cmd_recon)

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
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
