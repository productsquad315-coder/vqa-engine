"""`qa recon` -- a deterministic, no-AI crawl of a live app, producing a
report `qa draft` can read as context. See docs/RECON_MODE_DESIGN.md.

Not a second AI feature: nothing here calls a model. It's built on the same
Playwright/Chromium machinery `execution/ui.py` already uses for the browser
checks -- a fresh context, headless, no state leaking between pages.

Safety rules enforced here, not configurable:
  - Follows `<a href>` links only. Never clicks a button, never fills or
    submits a form, never types into an input. A crawler that can only
    navigate via real hrefs cannot mutate anything on a live app -- safe by
    what it's structurally unable to do.
  - Same-origin only -- never follows a link to a different domain.
  - Hard page-count and depth caps (configurable, but always present).
  - No interpretation of what a page or form is FOR -- only what's
    observably there (a form with these fields, a button with this label).
    Deciding what that means is qa draft's job downstream, with full
    context; a crawl-time guess that's wrong would be baked into the report
    before a human ever sees it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urldefrag, urljoin, urlsplit

DEFAULT_MAX_PAGES = 15
DEFAULT_MAX_DEPTH = 2
_PAGE_LOAD_TIMEOUT_MS = 15_000


@dataclass
class FormInfo:
    action: Optional[str]
    method: str
    submit_label: Optional[str]
    fields: list[dict[str, str]]  # [{"name": ..., "type": ..., "required": "true"|"false"}, ...]


@dataclass
class PageInfo:
    url: str  # the URL this page was crawled AS -- the real content observed, never silently wrong
    depth: int
    title: str = ""
    status: Optional[int] = None
    # Set only when the server redirected: `url` above is the FINAL url
    # (what was actually rendered/screenshotted), `requested_url` is what
    # was navigated to. Without this, a protected page that bounces to
    # /login would be recorded under its own URL showing the LOGIN page's
    # content -- and several different protected links all redirecting to
    # the same place would misleadingly look like several distinct pages.
    requested_url: Optional[str] = None
    forms: list[FormInfo] = field(default_factory=list)
    links_found: list[str] = field(default_factory=list)  # same-origin, followed or queued
    links_skipped: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)
    console_errors: list[str] = field(default_factory=list)
    screenshot_path: Optional[str] = None
    error: Optional[str] = None  # the page itself failed to load


@dataclass
class ReconResult:
    start_url: str
    max_pages: int
    max_depth: int
    pages: list[PageInfo] = field(default_factory=list)


def _same_origin(a: str, b: str) -> bool:
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme, pa.netloc) == (pb.scheme, pb.netloc)


def _normalize(url: str) -> str:
    # Drop the fragment (#section) -- it's the same page/resource on the
    # server, not a distinct one worth crawling separately.
    return urldefrag(url)[0]


def _extract_links(page, base_url: str) -> list[str]:
    hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.getAttribute('href'))")
    out = []
    for href in hrefs:
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        out.append(_normalize(urljoin(base_url, href)))
    return out


def _extract_forms(page) -> list[FormInfo]:
    raw = page.eval_on_selector_all(
        "form",
        """els => els.map(f => ({
            action: f.getAttribute('action'),
            method: (f.getAttribute('method') || 'get'),
            submit_label: (f.querySelector('button[type=submit], input[type=submit], button:not([type])') || {}).innerText
                || (f.querySelector('input[type=submit]') || {}).value || null,
            fields: Array.from(f.querySelectorAll('input, textarea, select')).map(el => ({
                name: el.getAttribute('name') || el.getAttribute('id') || '',
                type: el.tagName.toLowerCase() === 'input' ? (el.getAttribute('type') || 'text') : el.tagName.toLowerCase(),
                required: el.hasAttribute('required') ? 'true' : 'false',
            })),
        }))""",
    )
    return [FormInfo(action=f.get("action"), method=(f.get("method") or "get").upper(), submit_label=f.get("submit_label"), fields=f.get("fields") or []) for f in raw]


def _slug_for(url: str, index: int) -> str:
    path = urlsplit(url).path.strip("/") or "root"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", path)[:60]
    return f"{index:02d}_{slug}"


def crawl(
    start_url: str,
    out_dir: Path,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> ReconResult:
    from playwright.sync_api import sync_playwright

    start_url = _normalize(start_url)
    result = ReconResult(start_url=start_url, max_pages=max_pages, max_depth=max_depth)
    screenshots_dir = out_dir / "screenshots"

    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            while queue and len(result.pages) < max_pages:
                url, depth = queue.pop(0)
                if url in seen:
                    continue
                seen.add(url)

                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                console_errors: list[str] = []
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                info = PageInfo(url=url, depth=depth)
                try:
                    response = page.goto(url, wait_until="load", timeout=_PAGE_LOAD_TIMEOUT_MS)
                    info.status = response.status if response else None
                    # response.url (and page.url) is the FINAL url after any
                    # redirect -- what the screenshot/title/forms below
                    # actually describe. Recording it under the url we asked
                    # for, unlabelled, would misattribute a login page's
                    # content to whatever protected page redirected there.
                    final_url = _normalize(page.url)
                    if final_url != url:
                        info.requested_url = url
                        info.url = final_url
                    try:
                        page.wait_for_load_state("networkidle", timeout=_PAGE_LOAD_TIMEOUT_MS)
                    except Exception:
                        pass  # a page that never idles (an open stream) isn't itself a recon failure
                    info.title = page.title()
                    info.forms = _extract_forms(page)
                    info.console_errors = console_errors

                    screenshots_dir.mkdir(parents=True, exist_ok=True)
                    shot_name = _slug_for(url, len(result.pages)) + ".png"
                    page.screenshot(path=str(screenshots_dir / shot_name), full_page=True)
                    info.screenshot_path = f"screenshots/{shot_name}"

                    for link in _extract_links(page, info.url):  # resolve relative hrefs against the page actually loaded, not the pre-redirect request
                        if not _same_origin(start_url, link):
                            info.links_skipped.append((link, "different origin"))
                            continue
                        info.links_found.append(link)
                        if link in seen:
                            continue
                        if depth + 1 > max_depth:
                            info.links_skipped.append((link, f"over max depth ({max_depth})"))
                            continue
                        if len(result.pages) + len(queue) >= max_pages:
                            info.links_skipped.append((link, f"over max pages ({max_pages})"))
                            continue
                        queue.append((link, depth + 1))
                except Exception as exc:  # noqa: BLE001 -- one unreachable page must not abort the whole crawl
                    info.error = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
                finally:
                    context.close()

                result.pages.append(info)
        finally:
            browser.close()

    return result


def render_report(result: ReconResult) -> str:
    lines: list[str] = []
    lines.append(f"# Recon report -- {result.start_url}")
    lines.append("")
    lines.append(
        f"Deterministic crawl, no AI: {len(result.pages)} page(s) visited "
        f"(max_pages={result.max_pages}, max_depth={result.max_depth}). Follows "
        f"`<a href>` links only, same-origin -- never clicks a button, never fills "
        f"or submits a form."
    )
    lines.append("")
    lines.append(
        "Everything below is what was OBSERVED, not what it means. No guess is made "
        "about what a form or page is FOR -- that judgment belongs to whoever (or "
        "whatever) reads this report next."
    )

    for page in result.pages:
        lines.append(f"\n## {page.url}")
        if page.requested_url:
            lines.append(
                f"**Redirected: requested `{page.requested_url}`, landed here.** "
                f"Everything below describes THIS page, not the one requested."
            )
        lines.append(f"Depth: {page.depth}")
        if page.error:
            lines.append(f"**Could not load:** {page.error}")
            continue
        lines.append(f"Status: {page.status}")
        lines.append(f"Title: {page.title!r}")
        if page.screenshot_path:
            lines.append(f"Screenshot: {page.screenshot_path}")
        if page.console_errors:
            lines.append(f"\n**{len(page.console_errors)} console error(s) while loading:**")
            for err in page.console_errors[:5]:
                lines.append(f"- {err}")

        if page.forms:
            lines.append(f"\n**{len(page.forms)} form(s):**")
            for i, form in enumerate(page.forms, start=1):
                lines.append(f"- Form {i}: {form.method} {form.action or '(no action attribute)'}, submit: {form.submit_label!r}")
                for f in form.fields:
                    req = " (required)" if f.get("required") == "true" else ""
                    lines.append(f"    - {f.get('type', '?')} `{f.get('name', '(no name)')}`{req}")
        else:
            lines.append("\nNo forms.")

        if page.links_found:
            lines.append(f"\n{len(page.links_found)} same-origin link(s) found.")
        if page.links_skipped:
            lines.append(f"{len(page.links_skipped)} link(s) not followed:")
            for link, reason in page.links_skipped[:10]:
                lines.append(f"- {link} -- {reason}")

    return "\n".join(lines) + "\n"
