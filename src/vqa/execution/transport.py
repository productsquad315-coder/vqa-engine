"""Wraps Playwright's APIRequestContext behind a small, normalized interface.

A non-2xx HTTP response is a valid Response, never an exception. Only an
actual transport failure (connection refused, timeout, DNS failure, ...)
raises TransportError.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Union
from urllib.parse import quote, quote_plus, urlencode

from playwright.sync_api import Playwright, sync_playwright


class TransportError(Exception):
    """A connection failure/timeout -- distinct from any HTTP response."""


class RequestConstructionError(ValueError):
    """The engine could not build a legal wire request for the contract.

    Raised BEFORE anything is sent: an unsupported media type or parameter
    serialization, a missing required path value, a value that cannot be
    encoded safely. It is neither an API defect nor a transport failure, so a
    runner must report it as cause "request construction". (A ValueError so
    pre-existing `except ValueError` paths keep working.)
    """


class MissingPathValueError(RequestConstructionError, KeyError):
    """A path template names a parameter the request did not supply. Also a
    KeyError because callers predate RequestConstructionError."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON if content-type is JSON, else decoded text, else None
    elapsed_ms: float
    # Set when the content-type said JSON but the body did not parse (the
    # body then holds the decoded text). G4 reports it as a contract failure
    # rather than letting a quoted-string rendering of that text pass a
    # string-typed schema.
    json_error: Optional[str] = None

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


# A server that accepts connections but never answers costs a full per-request
# timeout on EVERY test. After this many timeouts in a row (no success in
# between) further sends fail fast for a cool-down instead of stalling the
# whole run for hours; the next send after the cool-down is a real probe.
_BREAKER_THRESHOLD = 8
_BREAKER_COOLDOWN_S = 30.0
_DEFAULT_TIMEOUT_MS = 30_000.0


def _default_timeout_ms() -> float:
    try:
        value = float(os.environ.get("GOVI_REQUEST_TIMEOUT_MS", ""))
    except ValueError:
        return _DEFAULT_TIMEOUT_MS
    return value if value > 0 else _DEFAULT_TIMEOUT_MS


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

    def __init__(self, base_url: Optional[str], follow_redirects: bool = False):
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
        # An API test must see the 301/302/307 the API actually returned: a
        # followed redirect would report the FINAL response's status, hiding
        # both a documented redirect and an undocumented one.
        self.follow_redirects = follow_redirects
        self._playwright: Optional[Playwright] = None
        self._context = None
        self._consecutive_timeouts = 0
        self._tripped_until = 0.0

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
        query: Optional[Union[dict[str, Any], str]] = None,
        json_body: Any = None,
        form_body: Optional[dict[str, Any]] = None,
        multipart_body: Optional[dict[str, Any]] = None,
        encoding: Optional[Mapping[str, Mapping[str, Any]]] = None,
        timeout_ms: Optional[float] = None,
    ) -> Response:
        if self._context is None:
            raise RuntimeError("Transport used outside a `with` block")
        if time.monotonic() < self._tripped_until:
            raise TransportError(
                f"{method} {path} not sent: the last {self._consecutive_timeouts} requests all timed out, "
                f"so the host is treated as unresponsive for {_BREAKER_COOLDOWN_S:.0f}s"
            )

        kwargs: dict[str, Any] = {
            "headers": headers or {},
            "timeout": _default_timeout_ms() if timeout_ms is None else timeout_ms,
        }
        if not self.follow_redirects:
            kwargs["max_redirects"] = 0
        if query:
            if isinstance(query, str):
                kwargs["params"] = query
            elif any(isinstance(v, (list, tuple, dict)) for v in query.values()):
                kwargs["params"] = encode_query(query)
            else:
                kwargs["params"] = {k: _stringify(v) for k, v in query.items()}
        body_modes = sum(value is not None for value in (json_body, form_body, multipart_body))
        if body_modes > 1:
            raise ValueError("only one of json_body, form_body, or multipart_body may be sent")
        has_content_type = any(key.lower() == "content-type" for key in kwargs["headers"])
        if form_body is not None:
            # Built here, not via Playwright's `form=`, which is a plain dict
            # and so cannot repeat a key (`tags=a&tags=b`).
            kwargs["data"] = encode_form(form_body, encoding).encode("ascii")
            if not has_content_type:
                kwargs["headers"] = {**kwargs["headers"], "Content-Type": "application/x-www-form-urlencoded"}
        elif multipart_body is not None:
            # Playwright's `multipart=` sends NO multipart Content-Type when
            # there are no fields (observed: HTTP 415 from Petstore), so the
            # envelope is built here and always carries its boundary.
            payload, multipart_type = encode_multipart(multipart_body, encoding)
            kwargs["data"] = payload
            if not has_content_type:
                kwargs["headers"] = {**kwargs["headers"], "Content-Type": multipart_type}
        elif json_body is not None:
            # A str is the caller's exact bytes (a deliberately malformed body):
            # Playwright would JSON-quote it under a JSON content type.
            kwargs["data"] = json_body.encode("utf-8") if isinstance(json_body, str) else json_body

        try:
            start = time.perf_counter()
            # Strip the leading slash so this joins UNDER base_url's own path
            # instead of replacing it -- see the comment on self.base_url.
            api_response = self._context.fetch(path.lstrip("/"), method=method.upper(), **kwargs)
            # Read inside the guard: a body that stalls or is cut off must be
            # a TransportError, not a raw Playwright exception.
            raw = api_response.body() if api_response.status != 204 else b""
            elapsed_ms = (time.perf_counter() - start) * 1000
        except Exception as exc:  # Playwright raises its own Error type on transport failure
            if "Timeout" in str(exc).split("Call log:", 1)[0]:
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= _BREAKER_THRESHOLD:
                    self._tripped_until = time.monotonic() + _BREAKER_COOLDOWN_S
            else:
                self._consecutive_timeouts = 0
            raise TransportError(f"{method} {path} failed: {_strip_call_log(exc)}") from exc
        self._consecutive_timeouts = 0

        resp_headers = dict(api_response.headers)
        body: Any
        json_error: Optional[str] = None
        content_type = resp_headers.get("content-type", "")
        if not raw:
            body = None
        elif "json" in content_type.lower():
            try:
                # utf-8-sig: a BOM-prefixed JSON document is still JSON.
                body = json.loads(raw.decode("utf-8-sig"))
            except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
                body = _decode_body(raw)
                json_error = str(exc)
        else:
            body = _decode_body(raw)

        return Response(
            status=api_response.status,
            headers=resp_headers,
            body=body,
            elapsed_ms=elapsed_ms,
            json_error=json_error,
        )


def _strip_call_log(exc: Exception) -> str:
    """Playwright appends a "Call log:" to its errors that echoes the full
    request URL (query string included) and every request header --
    Authorization and API keys in the clear. The first line is the cause;
    the log is dropped so the error text is safe to write into results."""
    return str(exc).split("Call log:", 1)[0].rstrip()


def _decode_body(raw: bytes) -> str:
    """A non-JSON (or JSON that failed to parse) response body as text --
    never raw bytes, which isn't JSON-serializable and would crash
    results.json at the end of the whole run (found testing against a real
    external API that returns a plain-text error body: a single such
    response used to take down every other test's results with it).
    Replaces bytes that aren't valid UTF-8 rather than raising -- this is
    for a human reading a report, not a byte-exact replay."""
    return raw.decode("utf-8", errors="replace")


_ARRAY_DELIMITERS = {"form": ",", "spaceDelimited": " ", "pipeDelimited": "|"}
_COLLECTION_DELIMITERS = {"csv": ",", "ssv": " ", "tsv": "\t", "pipes": "|"}

# A parameter's wire serialization: (style, explode[, collection_format[, delimiter]]).
Serialization = tuple


def _spec(serialization: Any) -> tuple[Optional[str], Optional[bool], Optional[str], Optional[str]]:
    padded = tuple(serialization) + (None, None, None, None)
    return padded[0], padded[1], padded[2], padded[3]


def _delimiter(name: str, style: Optional[str], collection_format: Optional[str], delimiter: Optional[str],
               default: str) -> str:
    """The exact array delimiter: an explicit vendor delimiter beats a Swagger
    collectionFormat, which beats the OpenAPI style's own."""
    if delimiter is not None:
        return delimiter
    if collection_format is not None:
        found = _COLLECTION_DELIMITERS.get(collection_format)
        if found is None:
            raise RequestConstructionError(
                f"unsupported collection format {collection_format!r} for {name!r}"
            )
        return found
    return _ARRAY_DELIMITERS.get(style or "", default)


def _scalar(name: str, value: Any) -> str:
    if isinstance(value, (list, tuple, dict)):
        raise RequestConstructionError(
            f"parameter {name!r} nests an array/object inside an array/object; no OpenAPI style serializes that"
        )
    return _stringify(value)


def _query_pairs(name: str, value: Any, serialization: Any) -> list[tuple[str, str]]:
    style, explode, collection_format, delimiter = _spec(serialization)
    if isinstance(value, dict):
        style = style or "form"
        if style == "deepObject":
            if explode is False:
                raise RequestConstructionError(f"deepObject needs explode=true for {name!r}")
            return [(f"{name}[{key}]", _scalar(name, item)) for key, item in value.items()]
        if style not in _ARRAY_DELIMITERS:
            raise RequestConstructionError(f"unsupported query object style {style!r} for {name!r}")
        if explode is None:
            explode = style == "form"
        if explode:
            if style != "form":
                raise RequestConstructionError(f"{style} objects need explode=false for {name!r}")
            return [(key, _scalar(name, item)) for key, item in value.items()]
        joiner = _delimiter(name, style, None, delimiter, ",")
        flat = [part for key, item in value.items() for part in (str(key), _scalar(name, item))]
        return [(name, joiner.join(flat))]
    if not isinstance(value, (list, tuple)):
        return [(name, _stringify(value))]
    items = [_scalar(name, item) for item in value]
    if collection_format == "multi" and delimiter is None:
        return [(name, item) for item in items]
    if delimiter is not None or collection_format is not None:
        return [(name, _delimiter(name, style, collection_format, delimiter, ",").join(items))]
    style = style or "form"
    if style not in _ARRAY_DELIMITERS:
        raise RequestConstructionError(f"unsupported query array style {style!r} for {name!r}")
    if explode is None:
        explode = style == "form"
    if style == "form" and explode:
        return [(name, item) for item in items]
    return [(name, _ARRAY_DELIMITERS[style].join(items))]


def encode_query(query: Mapping[str, Any], styles: Optional[Mapping[str, Serialization]] = None) -> str:
    """Encode a query string, serializing each array/object as its parameter declares.

    `styles` maps a parameter name to its declared (style, explode), optionally
    followed by Govi Testing Engine's preserved Swagger collectionFormat and an exact vendor
    delimiter. Unstated means OpenAPI 3's query default: `form` with explode
    on, i.e. `a=1&a=2`. Collapsing every array to `a=1,2` made multi-item
    arrays (boundary and authored cases) reach the API in a shape its spec
    never allows. Raises RequestConstructionError for a shape with no wire form.
    """
    pairs: list[tuple[str, str]] = []
    for name, value in query.items():
        pairs.extend(_query_pairs(name, value, (styles or {}).get(name, (None, None))))
    return urlencode(pairs, quote_via=quote)


def _encoding_serialization(entry: Optional[Mapping[str, Any]]) -> Serialization:
    entry = entry or {}
    return (entry.get("style"), entry.get("explode"), entry.get("collection_format"), entry.get("delimiter"))


def encode_form(body: Mapping[str, Any], encoding: Optional[Mapping[str, Mapping[str, Any]]] = None) -> str:
    """application/x-www-form-urlencoded body; arrays/objects follow the media
    type's per-field `encoding` (style/explode/delimiter), default form+explode."""
    pairs: list[tuple[str, str]] = []
    for name, value in body.items():
        pairs.extend(_query_pairs(name, value, _encoding_serialization((encoding or {}).get(name))))
    return urlencode(pairs, quote_via=quote_plus)


def _path_escape(text: str) -> str:
    return quote(text, safe="")


def serialize_path_value(name: str, value: Any, serialization: Any = (None, None)) -> str:
    """One path parameter's text per its OpenAPI style (simple/label/matrix).

    Scalars with the default `simple` style are returned exactly as before
    (str()); every array/object item is percent-encoded so a delimiter inside
    a value cannot be mistaken for the structure."""
    style, explode, collection_format, delimiter = _spec(serialization)
    style = style or "simple"
    if style not in {"simple", "label", "matrix"}:
        raise RequestConstructionError(f"unsupported path style {style!r} for {name!r}")
    explode = bool(explode)
    if collection_format == "multi" and delimiter is None:
        raise RequestConstructionError(
            f"path parameter {name!r}: Swagger collectionFormat 'multi' has no path wire form"
        )
    if not isinstance(value, (list, tuple, dict)):
        if style == "simple":
            return str(value)
        text = _path_escape(_stringify(value))
        return f".{text}" if style == "label" else f";{name}={text}"
    if isinstance(value, dict):
        flat = [(_path_escape(str(k)), _path_escape(_scalar(name, v))) for k, v in value.items()]
        if style == "simple":
            return ",".join(f"{k}={v}" if explode else f"{k},{v}" for k, v in flat)
        if style == "label":
            return "".join(f".{k}={v}" if explode else f".{k}.{v}" for k, v in flat)
        if explode:
            return "".join(f";{k}={v}" for k, v in flat)
        return f";{name}=" + ",".join(f"{k},{v}" for k, v in flat)
    items = [_path_escape(_scalar(name, item)) for item in value]
    custom = delimiter is not None or collection_format is not None
    joiner = _path_escape(_delimiter(name, style, collection_format, delimiter, ",")) if custom else ","
    if style == "simple":
        return joiner.join(items)
    if style == "label":
        return "." + ("." if explode else joiner).join(items)
    if explode:
        return "".join(f";{name}={item}" for item in items)
    return f";{name}=" + joiner.join(items)


def serialize_header_value(name: str, value: Any, serialization: Any = (None, None)) -> str:
    """A header parameter (always `simple` in OpenAPI 3) including Swagger
    csv/ssv/tsv/pipes via the exact delimiter. Scalars pass through."""
    style, explode, collection_format, delimiter = _spec(serialization)
    if style not in (None, "simple"):
        raise RequestConstructionError(f"unsupported header style {style!r} for {name!r}")
    if collection_format == "multi" and delimiter is None:
        raise RequestConstructionError(
            f"header {name!r}: Swagger collectionFormat 'multi' needs a repeated header, "
            "which this transport cannot send"
        )
    if isinstance(value, dict):
        flat = [(str(k), _scalar(name, v)) for k, v in value.items()]
        return ",".join(f"{k}={v}" if explode else f"{k},{v}" for k, v in flat)
    if isinstance(value, (list, tuple)):
        joiner = _delimiter(name, "simple", collection_format, delimiter, ",")
        return joiner.join(_scalar(name, item) for item in value)
    return value if isinstance(value, str) else _stringify(value)


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ",".join(_stringify(item) for item in value)
    return str(value)


def _is_file_payload(value: Any) -> bool:
    return isinstance(value, dict) and {"name", "mimeType", "buffer"}.issubset(value)


def _quote_header_param(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def encode_multipart(
    body: Mapping[str, Any], encoding: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body -> (bytes, Content-Type with boundary).

    Always a real envelope, even with zero fields. Arrays repeat the part
    (OpenAPI's default, form+explode) unless `encoding` gives a delimiter/style;
    a file payload ({name, mimeType, buffer}) becomes a file part; an
    `encoding[field].contentType` is stamped on that part (objects are then
    JSON-encoded). The boundary derives from the content, so identical
    requests are byte-identical.
    """
    parts: list[tuple[str, Optional[str], str, bytes]] = []  # name, filename, content-type, payload

    def add(name: str, value: Any, field_encoding: Mapping[str, Any]) -> None:
        declared = field_encoding.get("contentType")
        if _is_file_payload(value):
            buffer = value["buffer"]
            buffer = buffer if isinstance(buffer, bytes) else str(buffer).encode("utf-8")
            parts.append((name, str(value["name"]), str(value["mimeType"]), buffer))
        elif hasattr(value, "read"):
            raise RequestConstructionError(f"multipart field {name!r}: file-like objects are not supported")
        elif isinstance(value, (dict, list, tuple)) and declared and "json" in declared.lower():
            parts.append((name, None, declared, json.dumps(value).encode("utf-8")))
        elif isinstance(value, (list, tuple)) and not any(
            field_encoding.get(key) is not None for key in ("style", "explode", "collection_format", "delimiter")
        ):
            for item in value:
                add(name, item, field_encoding)
        elif isinstance(value, (list, tuple, dict)):
            pairs = _query_pairs(name, value, _encoding_serialization(field_encoding))
            if any(key != name for key, _ in pairs):
                raise RequestConstructionError(
                    f"multipart field {name!r}: this object style has no multipart part form"
                )
            for _, text in pairs:
                parts.append((name, None, declared or "", text.encode("utf-8")))
        else:
            parts.append((name, None, declared or "", _stringify(value).encode("utf-8")))

    for name, value in body.items():
        add(str(name), value, (encoding or {}).get(name) or {})

    digest = hashlib.sha1(
        b"\0".join(f"{n}|{f}|{c}|".encode() + p for n, f, c, p in parts)
    ).hexdigest()[:24]
    boundary = f"vqa-boundary-{digest}"
    chunks: list[bytes] = []
    for name, filename, content_type, payload in parts:
        disposition = f'form-data; name="{_quote_header_param(name)}"'
        if filename is not None:
            disposition += f'; filename="{_quote_header_param(filename)}"'
        head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\n"
        if content_type:
            head += f"Content-Type: {content_type}\r\n"
        chunks.append(head.encode("utf-8") + b"\r\n" + payload + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"
