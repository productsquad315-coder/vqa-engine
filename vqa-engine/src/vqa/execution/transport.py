"""Wraps Playwright's APIRequestContext behind a small, normalized interface.

A non-2xx HTTP response is a valid Response, never an exception. Only an
actual transport failure (connection refused, timeout, DNS failure, ...)
raises TransportError.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from playwright.sync_api import Playwright, sync_playwright


class TransportError(Exception):
    """A connection failure/timeout -- distinct from any HTTP response."""


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON if content-type is JSON, else decoded text, else None
    elapsed_ms: float

    @property
    def content_type(self) -> Optional[str]:
        for key, value in self.headers.items():
            if key.lower() == "content-type":
                return value
        return None

    @property
    def is_json(self) -> bool:
        ct = self.content_type
        return ct is not None and "json" in ct.lower()


class Transport:
    """One Playwright APIRequestContext per base URL, reused across requests.

    Deliberately takes no "default headers" -- there is no such thing as a
    per-context default header in this engine's transport. Playwright's own
    `extra_http_headers` context option merges into EVERY request regardless
    of what a per-call `headers` dict says, so a header set that way can
    never be OMITTED for one specific request (verified empirically -- it
    comes back even when the call's own headers dict is empty). That breaks
    a declared case's `remove_headers` (e.g. "missing API key is rejected"),
    which depends on being able to truly leave a header out. Every header
    this engine ever needs -- including the environment's own default
    headers -- is instead passed explicitly per call (see execution/runner.py
    and validation/workflow.py, which merge environment headers into each
    request themselves, honoring any `remove_headers` first).
    """

    def __init__(self, base_url: Optional[str]):
        # None/"" means a UI-only project with no API: there's simply nothing
        # for this transport to call, but it still owns the Playwright
        # instance the browser checks borrow.
        #
        # Kept with EXACTLY one trailing slash (never zero, never more) and
        # paired with send() stripping the request path's leading slash --
        # together they make Playwright's `new URL(path, base)` resolution
        # APPEND the path under base_url rather than replace it. Get either
        # half wrong and a base_url with its own sub-path (e.g. an AWS API
        # Gateway stage: "https://xyz.execute-api.../prod") silently loses
        # that sub-path on every request: "https://host/prod" + "/api/x" ->
        # "https://host/api/x", not "https://host/prod/api/x" -- a plain
        # WHATWG URL rule (a leading-slash reference replaces the whole path),
        # not a Playwright quirk. The target then 404s or (as API Gateway
        # does for an unmapped base path) returns a generic 403, which reads
        # exactly like a permissions problem and is not one.
        self.base_url = (base_url.rstrip("/") + "/") if base_url else ""
        self._playwright: Optional[Playwright] = None
        self._context = None

    @property
    def playwright(self) -> Playwright:
        """The running Playwright instance. A process can only start one sync
        Playwright, so the UI runtime borrows this one for its browser."""
        if self._playwright is None:
            raise RuntimeError("Transport used outside a `with` block")
        return self._playwright

    def __enter__(self) -> "Transport":
        self._playwright = sync_playwright().start()
        self._context = self._playwright.request.new_context(base_url=self.base_url or None)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        if self._context is not None:
            self._context.dispose()
            self._context = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    def send(
        self,
        method: str,
        path: str,
        *,
        headers: Optional[dict[str, str]] = None,
        query: Optional[dict[str, Any]] = None,
        json_body: Any = None,
        timeout_ms: float = 30_000,
    ) -> Response:
        if self._context is None:
            raise RuntimeError("Transport used outside a `with` block")

        kwargs: dict[str, Any] = {"headers": headers or {}, "timeout": timeout_ms}
        if query:
            kwargs["params"] = {k: _stringify(v) for k, v in query.items()}
        if json_body is not None:
            kwargs["data"] = json_body

        try:
            import time

            start = time.perf_counter()
            # Strip the leading slash so this joins UNDER base_url's own path
            # instead of replacing it -- see the comment on self.base_url.
            api_response = self._context.fetch(path.lstrip("/"), method=method.upper(), **kwargs)
            elapsed_ms = (time.perf_counter() - start) * 1000
        except Exception as exc:  # Playwright raises its own Error type on transport failure
            raise TransportError(f"{method} {path} failed: {exc}") from exc

        resp_headers = dict(api_response.headers)
        body: Any
        content_type = resp_headers.get("content-type", "")
        if "json" in content_type.lower() and api_response.status != 204:
            try:
                body = api_response.json()
            except Exception:
                body = _decode_body(api_response.body())
        elif api_response.status == 204 or not api_response.body():
            body = None
        else:
            body = _decode_body(api_response.body())

        return Response(
            status=api_response.status,
            headers=resp_headers,
            body=body,
            elapsed_ms=elapsed_ms,
        )


def _decode_body(raw: bytes) -> str:
    """A non-JSON (or JSON that failed to parse) response body as text --
    never raw bytes, which isn't JSON-serializable and would crash
    results.json at the end of the whole run (found testing against a real
    external API that returns a plain-text error body: a single such
    response used to take down every other test's results with it).
    Replaces bytes that aren't valid UTF-8 rather than raising -- this is
    for a human reading a report, not a byte-exact replay."""
    return raw.decode("utf-8", errors="replace")


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
