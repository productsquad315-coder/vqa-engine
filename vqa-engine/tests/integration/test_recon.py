"""`qa recon` against a real Chromium browser and a tiny multi-page static
site -- same-origin link following, depth/page caps, and the core safety
claim: the crawl never submits anything, proven by a counter that would
move if it did.
"""

from __future__ import annotations

import http.server
import socket
import threading

import pytest

from vqa.recon import crawl, render_report

_SUBMIT_COUNT = {"n": 0}

_PAGES = {
    "/": """<html><head><title>Home</title></head><body>
        <h1>Home</h1>
        <a href="/about">About</a>
        <a href="https://example.com/">External</a>
        <form method="post" action="/submit">
            <input type="text" name="q" required>
            <button type="submit">Search</button>
        </form>
    </body></html>""",
    "/about": """<html><head><title>About</title></head><body>
        <h1>About</h1>
        <a href="/">Home</a>
        <a href="/deep">Deep</a>
    </body></html>""",
    "/deep": """<html><head><title>Deep</title></head><body>
        <h1>Deep</h1>
        <a href="/deeper">Deeper</a>
    </body></html>""",
    "/deeper": """<html><head><title>Deeper</title></head><body><h1>Deeper</h1></body></html>""",
    "/broken": """<html><head><title>Broken</title></head><body>
        <script>console.error("boom");</script>
        <a href="/nope-404">Missing</a>
    </body></html>""",
}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        body = _PAGES.get(path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>not found</body></html>")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def do_POST(self):
        _SUBMIT_COUNT["n"] += 1
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture()
def site():
    _SUBMIT_COUNT["n"] = 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_crawl_visits_the_start_page_and_follows_a_same_origin_link(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=5, max_depth=1)
    urls = {p.url for p in result.pages}
    assert site + "/" in urls
    assert site + "/about" in urls


def test_crawl_never_follows_a_different_origin_link(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=10, max_depth=5)
    urls = {p.url for p in result.pages}
    assert "https://example.com/" not in urls
    root = next(p for p in result.pages if p.url == site + "/")
    assert any(link == "https://example.com/" and reason == "different origin" for link, reason in root.links_skipped)


def test_crawl_respects_max_depth(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=10, max_depth=1)
    urls = {p.url for p in result.pages}
    assert site + "/deep" not in urls  # depth 2, over the max_depth=1 cap
    about = next(p for p in result.pages if p.url == site + "/about")
    assert any(link == site + "/deep" for link, reason in about.links_skipped if "depth" in reason)


def test_crawl_respects_max_pages(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=2, max_depth=5)
    assert len(result.pages) == 2


def test_crawl_never_submits_a_form(tmp_path, site):
    crawl(site + "/", tmp_path / "out", max_pages=10, max_depth=5)
    assert _SUBMIT_COUNT["n"] == 0


def test_crawl_extracts_form_fields(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=1, max_depth=0)
    [root] = result.pages
    assert len(root.forms) == 1
    form = root.forms[0]
    assert form.method == "POST" and form.action == "/submit"
    assert form.submit_label == "Search"
    assert form.fields == [{"name": "q", "type": "text", "required": "true"}]


def test_crawl_captures_a_screenshot_per_page(tmp_path, site):
    out = tmp_path / "out"
    result = crawl(site + "/", out, max_pages=1, max_depth=0)
    [root] = result.pages
    assert root.screenshot_path is not None
    assert (out / root.screenshot_path).is_file()
    assert (out / root.screenshot_path).read_bytes().startswith(b"\x89PNG")


def test_crawl_captures_console_errors(tmp_path, site):
    result = crawl(site + "/broken", tmp_path / "out", max_pages=1, max_depth=0)
    [page] = result.pages
    assert any("boom" in e for e in page.console_errors)


def test_crawl_reports_a_404_without_crashing(tmp_path, site):
    result = crawl(site + "/broken", tmp_path / "out", max_pages=2, max_depth=2)
    nope = next(p for p in result.pages if p.url == site + "/nope-404")
    assert nope.error is None  # a 404 still loads as a page, just with that status
    assert nope.status == 404


def test_crawl_reports_a_connection_failure_without_crashing(tmp_path):
    result = crawl("http://127.0.0.1:1/", tmp_path / "out", max_pages=1, max_depth=0)
    [page] = result.pages
    assert page.error is not None
    assert page.status is None


def test_render_report_mentions_the_safety_rules_and_page_facts(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=1, max_depth=0)
    report = render_report(result)
    assert "never clicks a button" in report
    assert "never fills or submits a form" in report
    assert "Title: 'Home'" in report
    assert "1 form(s)" in report


# -- redirects are reported honestly, not silently mislabeled -----------------------------


_REDIRECT_PAGES = dict(_PAGES)
_REDIRECT_PAGES["/protected-a"] = None  # handled specially below via do_GET override


class _RedirectHandler(_Handler):
    def do_GET(self):
        if self.path == "/protected-a" or self.path == "/protected-b":
            self.send_response(302)
            self.send_header("Location", "/login-page")
            self.end_headers()
            return
        if self.path == "/login-page":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><head><title>Please sign in</title></head><body><h1>Login</h1></body></html>")
            return
        super().do_GET()


@pytest.fixture()
def redirect_site():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_a_redirected_page_is_recorded_under_the_url_it_actually_landed_on(tmp_path, redirect_site):
    result = crawl(redirect_site + "/protected-a", tmp_path / "out", max_pages=1, max_depth=0)
    [page] = result.pages
    assert page.url == redirect_site + "/login-page"
    assert page.requested_url == redirect_site + "/protected-a"
    assert page.title == "Please sign in"


def test_a_non_redirected_page_has_no_requested_url_set(tmp_path, site):
    result = crawl(site + "/", tmp_path / "out", max_pages=1, max_depth=0)
    [page] = result.pages
    assert page.requested_url is None


def test_report_labels_a_redirect_explicitly(tmp_path, redirect_site):
    result = crawl(redirect_site + "/protected-a", tmp_path / "out", max_pages=1, max_depth=0)
    report = render_report(result)
    assert "Redirected: requested" in report
    assert "/protected-a" in report and "/login-page" in report
