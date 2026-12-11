"""Runs browser checks (U1-U4) and declared UI cases with Playwright.

One UIRuntime per test session: it borrows the Playwright instance the API
transport already started (a process can only run one sync Playwright), and
launches a single headless Chromium lazily -- an API-only run never starts a
browser. Every check / case run gets its own fresh browser context, so no
cookies, storage or half-finished state leak between tests.

Design rules that keep results trustworthy:

* A text assertion first waits for the element's text to be non-empty AND
  unchanged for ui.settle_ms (300ms default, "settled"), then checks it.
  Without that, "must not contain X" would pass instantly -- before a
  slowly-arriving or streaming answer had rendered a single word. A slower
  real production LLM response can need more than 300ms; that's what
  ui.settle_ms is for.
* Console errors of the form "Failed to load resource..." are left to the
  failed-requests check (U3); reporting them twice would double-count one
  defect.
* `${secret:NAME}` / `${env:NAME}` tokens in step values are resolved only at
  the instant they're typed. Plans, results and reports only ever contain the
  token, never the secret.
* Opening a page has its own (longer) timeout and ONE retry on a timeout, so
  a single slow first connection isn't reported as a broken page. A retry is
  never silent: the result carries a note saying the page needed a second try,
  and anything the page logged during the abandoned attempt is discarded.
* Accessibility failures name the failing elements (and, for colour contrast,
  the measured ratio), so a report is actionable without re-running axe by hand.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import date
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ..config import UIAccessibilityAccept, UIConfig
from ..results import TestResult
from ..ui.steps import describe_step

_IMPACT_ORDER = ("minor", "moderate", "serious", "critical")
_TOKEN_RE = re.compile(r"\$\{(secret|env):([A-Za-z0-9_]+)\}")
_ELEMENTS_SHOWN_PER_RULE = 3
_SHARED_LOGIN_WAIT_TIMEOUT_S = 60  # ui.login + --workers: max wait for another worker's login
_SHARED_LOGIN_POLL_INTERVAL_S = 0.2


class UIBlocked(Exception):
    """The test can't run for a reason that isn't a defect (e.g. a secret isn't set)."""


class StepFailed(Exception):
    pass


def resolve_tokens(text: str, local_secrets: dict[str, str]) -> str:
    def _sub(match: re.Match) -> str:
        kind, name = match.group(1), match.group(2)
        value = os.environ.get(name)
        if value is None and kind == "secret":
            value = local_secrets.get(name)
        if value is None:
            raise UIBlocked(f"${{{kind}:{name}}} is not set (environment variable or .secrets.yaml)")
        return value

    return _TOKEN_RE.sub(_sub, text)


class UIRuntime:
    def __init__(
        self,
        transport,
        base_url: str,
        config: Optional[UIConfig],
        local_secrets: Optional[dict[str, str]] = None,
        screenshot_dir=None,
        session_cache_dir: Optional[Path] = None,
        video_dir=None,
        trace_dir=None,
    ):
        self._transport = transport
        self.base_url = base_url.rstrip("/")
        self.config = config or UIConfig()
        self.local_secrets = local_secrets or {}
        self._browser_instances: dict[str, Any] = {}  # browser engine name -> launched Browser
        # Filled by goto() when a page needed more than one attempt; surfaced
        # on the test's result so a retry is visible, never silent.
        self.navigation_notes: list[str] = []
        # Where failure screenshots/videos/traces go (None = don't take any),
        # and the test currently running -- all set by the plugin / run_ui_test.
        self.screenshot_dir = Path(screenshot_dir) if screenshot_dir else None
        self.video_dir = Path(video_dir) if video_dir else None
        self.trace_dir = Path(trace_dir) if trace_dir else None
        self.current_test_id = "ui"
        self.screenshot_path: Optional[str] = None  # relative path of this test's screenshot
        self.video_path: Optional[str] = None  # relative path of this test's kept video, if any
        self.trace_path: Optional[str] = None  # relative path of this test's kept trace, if any
        # Session reuse (ui.login): set once the login flow has run (success
        # or failure), so it's attempted exactly once per run, not once per
        # test. _session_temp_dir holds the saved storage_state (cookies +
        # localStorage) for this run ONLY -- a temp directory, cleaned up in
        # close(), never written into the project or any run artifact (it's
        # effectively a live credential, same discipline as every other
        # secret in this engine).
        self._login_attempted = False
        self._login_error: Optional[str] = None
        self._session_temp_dir: Optional[str] = None
        self._storage_state_path: Optional[str] = None
        # `qa run --workers N`: each worker gets its own UIRuntime in its own
        # process. Without coordination, each would run ui.login
        # independently -- against a real app that only allows one active
        # session per account, concurrent logins with the same credential
        # can invalidate each other's session mid-run. When set (always, for
        # `--workers N > 1`; see orchestrate.py), only the first worker to
        # reach the login actually runs it; every other worker reuses that
        # exact same saved session via files in this shared directory,
        # coordinated by a simple create-the-lock-file-or-wait protocol. None
        # (the default, and always true for a non-parallel run) keeps
        # today's per-process login, unchanged.
        self._session_cache_dir = Path(session_cache_dir) if session_cache_dir else None

    def capture(self, page) -> None:
        """Save a full-page PNG of `page` as it is right now (a failure moment).
        One per test: with `repeat`, the first failing run is the one kept. A
        screenshot problem never changes the test's outcome."""
        if self.screenshot_dir is None or not self.config.screenshots or self.screenshot_path is not None:
            return
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", self.current_test_id) + ".png"
        try:
            self.screenshot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(self.screenshot_dir / name), full_page=True)
        except Exception:
            return
        self.screenshot_path = f"{self.screenshot_dir.name}/{name}"

    def finish_trace(self, context, passed: bool) -> None:
        """Stops tracing for this page's context, started in _new_raw_page
        when ui.trace is on. Like capture(), only a failing test's trace is
        actually written to disk (a passing test's is discarded via
        tracing.stop() with no path); with `repeat`, the first failing run
        is the one kept. Uses Playwright's own tracing viewer, not a format
        this engine invents."""
        if not self.config.trace:
            return
        if passed or self.trace_dir is None or self.trace_path is not None:
            try:
                context.tracing.stop()  # no path -- discard
            except Exception:
                pass
            return
        try:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", self.current_test_id) + ".zip"
            context.tracing.stop(path=str(self.trace_dir / name))
        except Exception:
            return
        self.trace_path = f"{self.trace_dir.name}/{name}"

    def finish_video(self, page, passed: bool) -> None:
        """Keeps or discards the video Playwright recorded for this page's
        context (ui.video), started via record_video_dir in _new_raw_page.
        Same "only a failing test, first one with `repeat`" discipline as
        capture()/finish_trace() -- a passing test's video is deleted, never
        written into the report."""
        if not self.config.video:
            return
        try:
            video = page.video
            src = video.path() if video else None
        except Exception:
            return
        if src is None:
            return
        if passed or self.video_dir is None or self.video_path is not None:
            try:
                Path(src).unlink(missing_ok=True)
            except Exception:
                pass
            return
        try:
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", self.current_test_id) + ".webm"
            Path(src).replace(self.video_dir / name)
        except Exception:
            return
        self.video_path = f"{self.video_dir.name}/{name}"

    def _browser(self, browser_type_name: str = "chromium"):
        """One launched browser per engine, reused across every page/device
        that needs it -- a project with several ui.devices that all map to
        the same engine (e.g. two Chromium-based devices) still launches
        that engine only once."""
        if browser_type_name not in self._browser_instances:
            browser_type = getattr(self._transport.playwright, browser_type_name)
            self._browser_instances[browser_type_name] = browser_type.launch(headless=True)
        return self._browser_instances[browser_type_name]

    def _device_descriptor(self, device: str) -> dict[str, Any]:
        """Playwright's own built-in device registry (viewport, user agent,
        touch/scale, and which engine it implies) -- not validated at
        qa.yaml load time (see UIConfig.devices), only here, the first time
        it's actually needed, since that's the first point a live Playwright
        instance exists to check it against."""
        devices = self._transport.playwright.devices
        if device not in devices:
            raise UIBlocked(
                f"ui.devices: {device!r} is not a device Playwright knows about "
                "(see playwright.sync_api's own device list for valid names)"
            )
        return devices[device]

    def _new_raw_page(self, storage_state: Optional[str] = None, device: Optional[str] = None, capture: bool = False):
        """The actual context/page creation, with no login involved -- used
        both by new_page() (after login, if any, has already run) and by the
        login flow itself (which obviously can't wait on its own result).
        `device` is one of ui.devices (None -- the default -- is today's
        single implicit Chromium Desktop profile, unchanged). `capture=True`
        (only for an actual check/case, never the login flow) turns on
        ui.video/ui.trace recording for this context, if configured."""
        if device is not None:
            descriptor = dict(self._device_descriptor(device))
            browser_type_name = descriptor.pop("default_browser_type", "chromium")
            kwargs: dict[str, Any] = descriptor
        else:
            browser_type_name = "chromium"
            kwargs = {"viewport": {"width": 1280, "height": 800}}
        if storage_state is not None:
            kwargs["storage_state"] = storage_state
        if capture and self.config.video and self.video_dir is not None:
            self.video_dir.mkdir(parents=True, exist_ok=True)
            kwargs["record_video_dir"] = str(self.video_dir)
        context = self._browser(browser_type_name).new_context(**kwargs)
        if capture and self.config.trace:
            try:
                context.tracing.start(screenshots=True, snapshots=True)
            except Exception:
                pass
        page = context.new_page()
        page.set_default_timeout(self.config.timeout_ms)
        return context, page

    def new_page(self, anonymous: bool = False, device: Optional[str] = None, capture: bool = False):
        """`anonymous=True` skips the saved session entirely, and does not
        even trigger the login flow -- for a page/case that must be checked
        as a logged-out visitor sees it, in the same run as every other,
        authenticated one. A failed login elsewhere in the run has no effect
        on an anonymous page; it never needed the session in the first
        place. `device` picks one of ui.devices (None = today's single
        Chromium Desktop profile); the login flow itself always runs on that
        default profile regardless, and the resulting session is reused
        across every device -- a cookie jar isn't tied to any one engine.
        `capture=True` enables ui.video/ui.trace for this page -- only
        passed by an actual check/case, never the login flow."""
        if anonymous:
            return self._new_raw_page(None, device, capture)
        login_error = self._ensure_logged_in()
        if login_error is not None:
            raise UIBlocked(login_error)
        return self._new_raw_page(self._storage_state_path, device, capture)

    def _ensure_logged_in(self) -> Optional[str]:
        """Runs ui.login exactly once per UIRuntime (one `qa run` in one
        process), the first time any page is needed. Returns None on success
        (or when no login is configured), else the error every subsequent
        check/case in THIS process will be Blocked with -- cached, not
        retried, so one broken login doesn't retry itself into a slow,
        repetitive failure on every test."""
        if self._login_attempted:
            return self._login_error
        self._login_attempted = True
        if self.config.login is None:
            return None
        if self._session_cache_dir is not None:
            self._login_error = self._ensure_logged_in_via_shared_cache()
        else:
            self._login_error = self._run_login()
        return self._login_error

    def _run_login(self, state_path: Optional[str] = None) -> Optional[str]:
        """Actually runs ui.login's steps in THIS process, saving the
        resulting storage_state to `state_path` -- or, if not given, to a
        private temp directory cleaned up in close(). Sets
        self._storage_state_path on success; returns the error, if any."""
        import tempfile

        context, page = self._new_raw_page()
        try:
            try:
                for index, step in enumerate(self.config.login.steps, start=1):
                    try:
                        _execute_step(self, page, step)
                    except (StepFailed, PlaywrightError) as exc:
                        detail = str(exc) if isinstance(exc, StepFailed) else str(exc).splitlines()[0]
                        return f"ui.login step {index} ({describe_step(step)}) failed: {detail}"
                if state_path is None:
                    self._session_temp_dir = tempfile.mkdtemp(prefix="vqa-session-")
                    state_path = str(Path(self._session_temp_dir) / "state.json")
                context.storage_state(path=state_path)
                self._storage_state_path = state_path
                return None
            except Exception as exc:
                # Anything past the step loop (saving storage_state) failing
                # must land here too, not escape uncaught -- otherwise
                # _login_attempted is already True with _login_error still
                # None, and every test AFTER this one would silently treat
                # that as "no login configured" and proceed with no session
                # at all, with no error anywhere explaining why. One clearly
                # reported failure beats N silently-wrong passes/fails.
                return f"could not save the login session: {type(exc).__name__}: {exc}"
        finally:
            context.close()

    def _ensure_logged_in_via_shared_cache(self) -> Optional[str]:
        """Coordinates ui.login across every `qa run --workers N` process via
        plain files in a shared directory (created fresh per run, deleted
        when it ends -- see orchestrate.py): whichever worker gets there
        first actually logs in and saves the session; every other worker
        reuses that exact same session rather than racing it with a second,
        independent login against the same account."""
        import time

        cache_dir = self._session_cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        state_path = cache_dir / "state.json"
        error_path = cache_dir / "error.txt"
        lock_path = cache_dir / "lock"

        if state_path.is_file():
            self._storage_state_path = str(state_path)
            return None
        if error_path.is_file():
            return error_path.read_text(encoding="utf-8")

        try:
            lock_path.touch(exist_ok=False)
        except FileExistsError:
            # Another worker is already running the login -- wait for its
            # result instead of starting a second, concurrent one.
            deadline = time.monotonic() + _SHARED_LOGIN_WAIT_TIMEOUT_S
            while time.monotonic() < deadline:
                if state_path.is_file():
                    self._storage_state_path = str(state_path)
                    return None
                if error_path.is_file():
                    return error_path.read_text(encoding="utf-8")
                time.sleep(_SHARED_LOGIN_POLL_INTERVAL_S)
            return (
                f"timed out after {_SHARED_LOGIN_WAIT_TIMEOUT_S}s waiting for another "
                "worker's ui.login to finish"
            )

        tmp_state_path = cache_dir / "state.json.tmp"
        error = self._run_login(state_path=str(tmp_state_path))
        if error is not None:
            error_path.write_text(error, encoding="utf-8")
            return error
        tmp_state_path.replace(state_path)
        self._storage_state_path = str(state_path)
        return None

    def url_for(self, path: str) -> str:
        return path if re.match(r"^https?://", path) else f"{self.base_url}{path}"

    def current_path(self, page) -> str:
        """`page.url` relative to `base_url`, for matching against
        `ui.a11y_accepted[].page` -- a mid-case accessibility check runs
        wherever the case has navigated to by that point, not necessarily the
        case's own declared starting page."""
        url = page.url
        if url.startswith(self.base_url):
            return url[len(self.base_url) :] or "/"
        return url

    def goto(self, page, path: str, watch: Optional["_PageWatch"] = None):
        """Open a page with the navigation timeout; retry only on a TIMEOUT
        (a refused connection or a DNS failure is deterministic -- retrying it
        would just waste time)."""
        url = self.url_for(path)
        attempts = 1 + self.config.navigation_retries
        for attempt in range(1, attempts + 1):
            try:
                response = page.goto(url, wait_until="load", timeout=self.config.navigation_timeout_ms)
            except PlaywrightTimeout as exc:
                if attempt == attempts:
                    raise PlaywrightTimeout(f"{str(exc).splitlines()[0]} (tried {attempts} time(s))") from exc
                try:
                    # The timed-out navigation is still pending in the page; a
                    # second goto to the same URL would abort itself (ERR_ABORTED).
                    page.goto("about:blank", timeout=self.config.timeout_ms)
                except PlaywrightError:
                    pass
                if watch is not None:
                    watch.reset()  # whatever the abandoned attempt logged is not this page's fault
                continue
            if attempt > 1:
                self.navigation_notes.append(
                    f"{path} needed {attempt} attempts (an earlier attempt timed out after "
                    f"{self.config.navigation_timeout_ms} ms)"
                )
            return response

    def close(self) -> None:
        for browser_type_name in list(self._browser_instances):
            try:
                self._browser_instances[browser_type_name].close()
            finally:
                del self._browser_instances[browser_type_name]
        if self._session_temp_dir is not None:
            import shutil

            shutil.rmtree(self._session_temp_dir, ignore_errors=True)
            self._session_temp_dir = None


# -- page-level checks (U1-U4) ----------------------------------------------


class _PageWatch:
    """Collects what a page does while loading: console errors, uncaught
    exceptions, failed requests, 4xx/5xx responses."""

    def __init__(self, page, config: UIConfig):
        self._ignore_console = [re.compile(p) for p in config.ignore_console]
        self._ignore_requests = [re.compile(p) for p in config.ignore_requests]
        self.console_errors: list[str] = []
        self.failed_requests: list[str] = []
        page.on("console", self._on_console)
        page.on("pageerror", self._on_pageerror)
        page.on("requestfailed", self._on_requestfailed)
        page.on("response", self._on_response)

    def reset(self) -> None:
        self.console_errors.clear()
        self.failed_requests.clear()

    def _on_console(self, msg) -> None:
        if msg.type != "error":
            return
        text = msg.text
        if text.startswith("Failed to load resource"):
            return  # reported by the failed-requests check instead
        if not any(p.search(text) for p in self._ignore_console):
            self.console_errors.append(text)

    def _on_pageerror(self, error) -> None:
        text = f"uncaught exception: {error}"
        if not any(p.search(text) for p in self._ignore_console):
            self.console_errors.append(text)

    def _on_requestfailed(self, request) -> None:
        reason = request.failure or "failed"
        if "ERR_ABORTED" in reason:
            return
        if not any(p.search(request.url) for p in self._ignore_requests):
            self.failed_requests.append(f"{request.method} {request.url} -> {reason}")

    def _on_response(self, response) -> None:
        if response.status >= 400 and not any(p.search(response.url) for p in self._ignore_requests):
            self.failed_requests.append(f"{response.request.method} {response.url} -> HTTP {response.status}")


def _truncate(items: list[str], limit: int = 5) -> str:
    shown = "; ".join(items[:limit])
    return shown + (f"; ... and {len(items) - limit} more" if len(items) > limit else "")


def _node_target(node: dict[str, Any]) -> str:
    """The element's plain target selector, e.g. 'footer' or '.msg >> img' --
    used both for display and for matching against an accepted-finding's
    `target` substring."""
    parts = []
    for target in node.get("target") or []:
        parts.append(target if isinstance(target, str) else " ".join(str(t) for t in target))  # shadow DOM nests lists
    return " >> ".join(parts) or "<unknown element>"


def _node_label(rule_id: str, node: dict[str, Any]) -> str:
    """A failing element as 'selector', plus the measured ratio for colour
    contrast ('h1 (ratio 1.26, needs 4.5:1)')."""
    label = _node_target(node)
    if rule_id == "color-contrast":
        for check in node.get("any") or []:
            data = check.get("data") or {}
            if "contrastRatio" in data:
                return f"{label} (ratio {data['contrastRatio']}, needs {data.get('expectedContrastRatio', '?')})"
    return label


def _is_accepted(entry: UIAccessibilityAccept, page_path: str, rule_id: str, target: str, today: date) -> bool:
    if entry.rule != rule_id:
        return False
    if entry.page is not None and entry.page != page_path:
        return False
    if entry.expires is not None and today > entry.expires:
        return False
    if entry.target is not None and entry.target not in target:
        return False
    return True


def _describe_violation(violation: dict[str, Any]) -> str:
    nodes = violation.get("nodes") or []
    labels = [_node_label(violation["id"], n) for n in nodes[:_ELEMENTS_SHOWN_PER_RULE]]
    more = f", and {len(nodes) - len(labels)} more" if len(nodes) > len(labels) else ""
    return (
        f"{violation['id']} ({violation.get('impact')}, {len(nodes)} element(s)): "
        f"{violation.get('help', '')} -- {', '.join(labels)}{more}"
    )


def _run_accessibility(
    page,
    min_impact: str,
    accepted: list[UIAccessibilityAccept] = (),
    page_path: str = "",
    today: Optional[date] = None,
) -> tuple[bool, str]:
    from axe_playwright_python.sync_playwright import Axe

    today = today or date.today()
    violations = Axe().run(page).response.get("violations", [])
    floor = _IMPACT_ORDER.index(min_impact)
    at_or_above = [v for v in violations if _IMPACT_ORDER.index(v.get("impact") or "minor") >= floor]

    remaining: list[dict[str, Any]] = []
    accepted_count = 0
    for violation in at_or_above:
        kept, matched = [], []
        for node in violation.get("nodes") or []:
            target = _node_target(node)
            if any(_is_accepted(entry, page_path, violation["id"], target, today) for entry in accepted):
                matched.append(node)
            else:
                kept.append(node)
        accepted_count += len(matched)
        if kept:
            remaining.append({**violation, "nodes": kept})

    lesser = len(violations) - len(at_or_above)
    if not remaining:
        note = f", {accepted_count} accepted (pre-approved)" if accepted_count else ""
        return True, f"0 accessibility violations at or above '{min_impact}' ({lesser} lesser{note})"
    accepted_note = f"; {accepted_count} more accepted (pre-approved, see ui.a11y_accepted)" if accepted_count else ""
    return False, (
        f"{len(remaining)} accessibility violation(s): "
        + "; ".join(_describe_violation(v) for v in remaining)
        + accepted_note
    )


def _run_page_check(runtime: UIRuntime, page_path: str, check: str, anonymous: bool = False, device: Optional[str] = None) -> tuple[bool, str]:
    context, page = runtime.new_page(anonymous, device, capture=True)
    ok = False
    try:
        watch = _PageWatch(page, runtime.config)
        try:
            response = runtime.goto(page, page_path, watch)
        except PlaywrightError as exc:
            return ok, f"page did not load: {str(exc).splitlines()[0]}"
        try:
            page.wait_for_load_state("networkidle", timeout=runtime.config.timeout_ms)
        except PlaywrightError:
            pass  # a page that never goes idle (open stream) is not itself a defect

        ok, message = _judge_page(runtime, page, watch, response, check, page_path)
        if not ok:
            runtime.capture(page)
        return ok, message
    finally:
        runtime.finish_trace(context, ok)
        context.close()
        runtime.finish_video(page, ok)


def _judge_page(runtime: UIRuntime, page, watch: "_PageWatch", response, check: str, page_path: str) -> tuple[bool, str]:
    if check == "loads":
        if response is None:
            return False, "navigation produced no response"
        return response.status < 400, f"document returned HTTP {response.status}"
    if check == "console_errors":
        if watch.console_errors:
            return False, f"{len(watch.console_errors)} console error(s): " + _truncate(watch.console_errors)
        return True, "0 console errors"
    if check == "failed_requests":
        if watch.failed_requests:
            return False, f"{len(watch.failed_requests)} failed request(s): " + _truncate(watch.failed_requests)
        return True, "0 failed requests"
    if check == "accessibility":
        return _run_accessibility(page, runtime.config.a11y_min_impact, runtime.config.a11y_accepted, page_path)
    raise ValueError(f"unknown page check {check!r}")


# -- declared cases ------------------------------------------------------------


def _root(page, step: dict[str, Any]):
    """Where a selector-bearing step's `selector` is resolved against:
    `page` itself, or -- when the step names `frame` -- that iframe's own
    document via Playwright's own frame_locator(), so every selector-based
    action below reaches inside an iframe the exact same way it reaches the
    main page."""
    frame = step.get("frame")
    return page.frame_locator(frame) if frame else page


def _locator(root, step: dict[str, Any]):
    loc = root.locator(step["selector"])
    nth = step.get("nth", 0)
    return loc.last if nth == "last" else loc.nth(nth)


def _settled_text(page, locator, timeout_ms: int, settle_ms: int) -> tuple[Optional[str], bool]:
    """Polls every 100ms, and only returns once the text has stopped
    changing for `settle_ms` (wall-clock, not a fixed poll count) -- a
    negative assertion ("must not contain X") must not be allowed to pass
    just because a streaming AI answer hadn't typed X yet. `settle_ms` is
    ui.settle_ms: the ~300ms default fits a typical demo app, but a slower
    real production LLM response can need more; see QA_ENGINEER_GUIDE.md."""
    deadline = time.monotonic() + timeout_ms / 1000
    last: Optional[str] = None
    stable_since: Optional[float] = None
    while time.monotonic() < deadline:
        try:
            text = locator.inner_text(timeout=300) if locator.count() else None
        except PlaywrightError:
            text = None
        now = time.monotonic()
        if text:
            if text != last:
                last = text
                stable_since = now
            if stable_since is not None and (now - stable_since) * 1000 >= settle_ms:
                return text, True
        else:
            last, stable_since = None, None
        page.wait_for_timeout(100)
    return last, False


def _check_text(text: str, step: dict[str, Any]) -> list[str]:
    problems = []
    if "equals" in step and text.strip() != step["equals"].strip():
        problems.append(f"expected exactly {step['equals']!r}")
    if "contains" in step and step["contains"] not in text:
        problems.append(f"expected it to contain {step['contains']!r}")
    if "not_contains" in step and step["not_contains"] in text:
        problems.append(f"expected it NOT to contain {step['not_contains']!r}")
    if "matches" in step and not re.search(step["matches"], text):
        problems.append(f"expected it to match /{step['matches']}/")
    if "not_matches" in step and re.search(step["not_matches"], text):
        problems.append(f"expected it NOT to match /{step['not_matches']}/")
    if step.get("is_json"):
        try:
            json.loads(text)
        except ValueError:
            problems.append("expected it to be valid JSON")
    return problems


def _short(text: Optional[str], limit: int = 160) -> str:
    if text is None:
        return "<no text appeared>"
    text = " ".join(text.split())
    return repr(text if len(text) <= limit else text[:limit] + "...")


def _execute_step(runtime: UIRuntime, page, step: dict[str, Any]) -> None:
    action = step["action"]
    timeout = step.get("timeout_ms", runtime.config.timeout_ms)
    root = _root(page, step)

    if action == "goto":
        runtime.goto(page, step["path"])
    elif action == "fill":
        root.locator(step["selector"]).fill(resolve_tokens(step["value"], runtime.local_secrets), timeout=timeout)
    elif action == "click":
        root.locator(step["selector"]).click(timeout=timeout)
    elif action == "dblclick":
        root.locator(step["selector"]).dblclick(timeout=timeout)
    elif action == "hover":
        root.locator(step["selector"]).hover(timeout=timeout)
    elif action == "check":
        root.locator(step["selector"]).check(timeout=timeout)
    elif action == "uncheck":
        root.locator(step["selector"]).uncheck(timeout=timeout)
    elif action == "select_option":
        root.locator(step["selector"]).select_option(step["value"], timeout=timeout)
    elif action == "press":
        root.locator(step["selector"]).press(step["key"], timeout=timeout)
    elif action == "wait_for":
        root.locator(step["selector"]).first.wait_for(state="visible", timeout=timeout)
    elif action == "expect_visible":
        root.locator(step["selector"]).first.wait_for(state="visible", timeout=timeout)
    elif action == "expect_hidden":
        root.locator(step["selector"]).first.wait_for(state="hidden", timeout=timeout)
    elif action == "expect_count":
        deadline = time.monotonic() + timeout / 1000
        count = root.locator(step["selector"]).count()
        while count != step["count"] and time.monotonic() < deadline:
            page.wait_for_timeout(100)
            count = root.locator(step["selector"]).count()
        if count != step["count"]:
            raise StepFailed(f"found {count} element(s), expected {step['count']}")
    elif action == "expect_url":
        deadline = time.monotonic() + timeout / 1000

        def _url_ok() -> bool:
            url = page.url
            if "equals" in step:
                return url == step["equals"]
            if "contains" in step:
                return step["contains"] in url
            return re.search(step["matches"], url) is not None

        while not _url_ok() and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        if not _url_ok():
            raise StepFailed(f"url was {page.url!r}")
    elif action == "expect_text":
        text, settled = _settled_text(page, _locator(root, step), timeout, runtime.config.settle_ms)
        if text is None:
            raise StepFailed("no text appeared in time")
        problems = _check_text(text, step)
        if problems:
            note = "" if settled else " (text was still changing when the time ran out)"
            raise StepFailed(f"text was {_short(text)}{note}; " + "; ".join(problems))
    elif action == "check_accessibility":
        min_impact = step.get("min_impact", runtime.config.a11y_min_impact)
        page_path = runtime.current_path(page)
        ok, message = _run_accessibility(page, min_impact, runtime.config.a11y_accepted, page_path)
        if not ok:
            raise StepFailed(message)
    else:  # pragma: no cover -- normalize_step already rejects unknown actions
        raise ValueError(f"unknown action {action!r}")


def _run_case_once(runtime: UIRuntime, page_path: str, steps: list[dict[str, Any]], anonymous: bool = False, device: Optional[str] = None) -> Optional[str]:
    """None on success, otherwise a message naming the failing step."""
    context, page = runtime.new_page(anonymous, device, capture=True)
    passed = False
    try:
        try:
            runtime.goto(page, page_path)
        except PlaywrightError as exc:
            runtime.capture(page)
            return f"page {page_path} did not load: {str(exc).splitlines()[0]}"
        for index, step in enumerate(steps, start=1):
            try:
                _execute_step(runtime, page, step)
            except (StepFailed, PlaywrightError) as exc:
                runtime.capture(page)  # the screen exactly as the failing step saw it
                detail = str(exc) if isinstance(exc, StepFailed) else str(exc).splitlines()[0]
                return f"step {index} ({describe_step(step)}): {detail}"
        passed = True
        return None
    finally:
        runtime.finish_trace(context, passed)
        context.close()
        runtime.finish_video(page, passed)


# -- entry point used by execution/runner.py -------------------------------------


def run_ui_test(test_def: dict[str, Any], runtime: Optional[UIRuntime]) -> TestResult:
    metadata = dict(test_def.get("metadata", {}))
    page_path = metadata.get("page", "/")
    metadata["module"] = "UI"
    metadata["endpoint"] = f"UI {page_path}"
    if runtime is not None:
        runtime.navigation_notes.clear()
        runtime.screenshot_path = None
        runtime.video_path = None
        runtime.trace_path = None
        runtime.current_test_id = test_def["test_id"]

    def _result(status: str, error: Optional[str], observed: str, started: float) -> TestResult:
        notes = list(runtime.navigation_notes) if runtime is not None else []
        if notes:
            note_text = "note: " + "; ".join(notes)
            observed = f"{observed} | {note_text}" if observed else note_text
            if error:
                error = f"{error} | {note_text}"
            metadata["navigation_notes"] = notes
        metadata["observed"] = observed
        if runtime is not None and status == "Fail" and runtime.screenshot_path:
            metadata["screenshot"] = runtime.screenshot_path
        if runtime is not None and status == "Fail" and runtime.video_path:
            metadata["video"] = runtime.video_path
        if runtime is not None and status == "Fail" and runtime.trace_path:
            metadata["trace"] = runtime.trace_path
        return TestResult(
            test_id=test_def["test_id"],
            operation_id=test_def["operation_id"],
            rule=test_def["rule"],
            status=status,
            expected_status=None,
            actual_status=None,
            elapsed_ms=(time.monotonic() - started) * 1000,
            request=test_def.get("request") or {"page": page_path, "check": metadata.get("check")},
            response=None,
            error=error,
            metadata=metadata,
        )

    started = time.monotonic()
    if runtime is None:
        return _result("Blocked", "no ui_url configured for this environment", "", started)

    try:
        anonymous = metadata.get("anonymous", False)
        device = metadata.get("device")
        if metadata["kind"] == "ui_page":
            ok, observed = _run_page_check(runtime, page_path, metadata["check"], anonymous, device)
            return _result("Pass" if ok else "Fail", None if ok else observed, observed, started)

        steps = test_def["request"]["steps"]
        repeat = metadata.get("repeat", 1)
        needed = metadata.get("required_passes", repeat)
        failures: list[str] = []
        for _ in range(repeat):
            failure = _run_case_once(runtime, page_path, steps, anonymous, device)
            if failure is not None:
                failures.append(failure)
        passes = repeat - len(failures)
        observed = f"passed {passes}/{repeat} run(s)" + (f" (needed {needed})" if repeat > 1 else "")
        if passes >= needed:
            return _result("Pass", None, observed, started)
        return _result("Fail", f"{observed}: first failure: {failures[0]}", observed, started)
    except UIBlocked as exc:
        return _result("Blocked", str(exc), "", started)
    except Exception as exc:  # a bug in the engine, not a defect in the product
        return _result("EngineError", f"{type(exc).__name__}: {exc}", "", started)
